"""Read the scanner's size-level market cache for the separate listing pilot."""
from __future__ import annotations

import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from math import floor
from pathlib import Path
from types import SimpleNamespace

from arb.config import load_config
from arb.goat.client import validate_alias_prices
from arb.goat.market import FX_KV_KEY, packet_snapshot_key, quote_for_retail_size, quote_for_variant
from arb.matching import normalize_style_code, style_ids_match
from arb.product_codes import brand_consistent, code_for, market_code, stockx_codes, stockx_matches
from arb.models import GoatProduct, MarketData, RetailSize, StockXProduct, StockXVariant
from arb.profit import alias_breakdown, breakdown
from arb.retail import apply_policy, valid_price
from arb.scanner import _match_retail_size, _product_from_row
from arb.inventory_store import digest


PICKUP = ("ballzy", "sportland", "outlet_ee", "rademar")
WEB = ("teamsport", "reede")


def alias_market(db, goat, now):
    row = db.execute("SELECT fetched_at,raw_json FROM goat_snapshots WHERE goat_product_id=?",
                     (packet_snapshot_key(goat.product_id),)).fetchone()
    if row is None or not row[1]:
        return goat, [], None
    try:
        observed = datetime.fromisoformat(row[0])
        if not timedelta(0) <= now - observed <= timedelta(hours=6):
            return goat, [], None
        rows = validate_alias_prices(json.loads(row[1]), goat.slug)["availability"]
    except (TypeError, ValueError, RuntimeError):
        return goat, [], None
    return goat, [SimpleNamespace(size=str(r["variant"]["size"]), raw=r) for r in rows], row[0]


def alias_matches(db, cutoff):
    fresh = {r[0] for r in db.execute(
        "SELECT goat_product_id FROM goat_snapshots WHERE fetched_at>=? AND raw_json IS NOT NULL",
        (cutoff,))}
    by_style, by_product = {}, {}
    for key, payload in db.execute("SELECT stockx_product_id,product_json FROM goat_products "
                                   "WHERE found=1 AND product_json IS NOT NULL"):
        goat = GoatProduct.model_validate_json(payload)
        if goat.slug and goat.sku and packet_snapshot_key(goat.product_id) in fresh:
            by_style.setdefault(normalize_style_code(goat.sku), {})[goat.product_id] = goat
            by_product[key] = goat
    return by_style, by_product


def positive_cents(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        return None
    return int(value) / 100 if int(value) > 0 else None


def anchored_ask(lowest, bid, last=None):
    """Cap a competitive ask against comparable same-size market activity."""
    anchors = [price for price in (bid * 1.15 if bid else None,
                                   last * 1.1 if last else None) if price and price > 0]
    if not lowest or not anchors:
        return None
    price = floor(min(lowest, max(anchors)) + 1e-8)
    return price if price > (bid or 0) else None


def snapshot(path, tracked_keys=()):
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=6)).isoformat()
    cfg = load_config()
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    candidates = {}
    try:
        fx = db.execute("SELECT v FROM kv WHERE k=?", (FX_KV_KEY,)).fetchone()
        net_fx = None
        if fx:
            rate, at = fx[0].split("|", 1)
            if (timedelta(0) <= now - datetime.fromisoformat(at) <= timedelta(hours=24)
                    and math.isfinite(float(rate)) and float(rate) > 0):
                net_fx = float(rate) * (1 - cfg.goat.fx_spread_pct)
        market = {}
        for row in db.execute("""
            SELECT variant_id,product_id,data_json FROM market_snapshots
            WHERE fetched_at>=? AND json_valid(data_json)
              AND (json_extract(data_json,'$.lowest_ask')>0 OR json_extract(data_json,'$.highest_bid')>0)
        """, (cutoff,)):
            try:
                md = MarketData.model_validate_json(row["data_json"])
                if (md.variant_id == row["variant_id"] and md.currency == "EUR"
                        and "fetched_at" in md.model_fields_set
                        and timedelta() <= now - md.fetched_at <= timedelta(hours=6)
                        and all(x is None or math.isfinite(x) and x >= 0
                                for x in (md.lowest_ask, md.highest_bid, md.last_sale))):
                    market.setdefault(row["product_id"], {})[row["variant_id"]] = md
            except (TypeError, ValueError):
                continue
        products, by_style = {}, {}
        for row in db.execute("""
            SELECT product_json, confidence FROM stockx_products
            WHERE found=1 AND confidence>=0.95 AND product_json IS NOT NULL
        """):
            p = StockXProduct.model_validate_json(row["product_json"])
            products[p.product_id] = p
            if p.style_id:
                for sku in stockx_codes(p):
                    by_style.setdefault(normalize_style_code(sku), set()).add(p.product_id)
        shops = json.dumps(PICKUP + WEB)
        watch_ids = {}
        for row in db.execute("""
            SELECT retailer,url,product_id FROM retail_watch
            WHERE retailer IN (SELECT value FROM json_each(?))
        """, (shops,)):
            watch_ids.setdefault((row["retailer"], row["url"]), set()).add(row["product_id"])
        variants = {}
        alias_cache = {}
        alias_by_style, alias_by_product = alias_matches(db, cutoff)
        coverage = {retailer: Counter() for retailer in PICKUP + WEB}
        verified = {}
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_state'").fetchone():
            verified = {(r[0], r[1]): (r[2], r[3]) for r in db.execute("""
                SELECT retailer,url,stock_checked_at,stock_hash FROM inventory_state
                WHERE retailer IN ('teamsport','reede') AND NOT coalesce(length(stock_error),0)
                  AND stock_checked_at>=?""", (cutoff,))}
        latest_rademar = dict(db.execute("""
            SELECT style_code, MAX(last_seen) FROM retail_products
            WHERE retailer='rademar' AND style_code IS NOT NULL GROUP BY style_code
        """))
        for row in db.execute("""
            SELECT *, CASE WHEN json_valid(product_json) THEN json_extract(product_json,'$.retailer_sku') END AS shop_sku
            FROM retail_products WHERE retailer IN (SELECT value FROM json_each(?))
        """, (shops,)):
            stats = coverage[row["retailer"]]
            stats["catalog_products"] += 1
            if not row["style_code"] or not row["price"]:
                continue
            if (row["retailer"] == "rademar" and row["last_seen"]
                    and row["last_seen"] < (latest_rademar.get(row["style_code"]) or "")):
                # Retired URLs can remain cheaper than a replacement listing
                # of the same style for months. Do not let them win forever.
                if row["last_seen"] < (now - timedelta(days=7)).isoformat():
                    stats["retired_urls"] += 1
                    continue
            sku = market_code(row["retailer"], row["style_code"], row["brand"], row["name"], row["shop_sku"])
            style = normalize_style_code(sku)
            ids = by_style.get(style, set())
            if len(ids) != 1:
                # A prior verified mapping can disambiguate duplicates.
                ids = {pid for pid in watch_ids.get((row["retailer"], row["url"]), ())
                       if pid in products and stockx_matches(sku, products[pid])}
            pid = next(iter(ids)) if len(ids) == 1 else None
            product = products.get(pid)
            if product and not stockx_matches(sku, product):
                pid = product = None
            goat = alias_by_product.get(pid)
            if goat is None or not style_ids_match(sku, goat.sku, goat.name):
                hits = alias_by_style.get(style, {})
                goat = next(iter(hits.values())) if len(hits) == 1 else None
                if goat and not style_ids_match(sku, goat.sku, goat.name):
                    goat = None
            if not product and not goat:
                continue
            stats["matched_products"] += 1
            alias_rows, alias_at = [], None
            if goat is not None:
                if goat.product_id not in alias_cache:
                    alias_cache[goat.product_id] = alias_market(db, goat, now)
                goat, alias_rows, alias_at = alias_cache[goat.product_id]
            stockx_quotes = market.get(pid, {})
            if not stockx_quotes and not alias_rows:
                continue
            stats["products_with_market_data"] += 1
            if pid not in variants:
                variants[pid] = [
                    StockXVariant.model_validate_json(result[0]) for result in db.execute(
                        "SELECT variant_json FROM stockx_variants WHERE product_id=?", (pid,))
                    if result[0]
                ]
            pair = apply_policy(_product_from_row(dict(row)), cfg)
            if (pair.retailer != row["retailer"] or pair.url != row["url"]
                    or normalize_style_code(code_for(pair) or "") != style
                    or (product and not brand_consistent(pair, product))
                    or (goat and not brand_consistent(pair, goat))):
                continue
            web = pair.retailer in WEB
            web_at, stock_hash = verified.get((pair.retailer, pair.url), (None, None))
            if web and (not web_at or digest(pair) != stock_hash):
                stats["unverified_web"] += 1
                continue
            sizes = {(s.system, s.label): s for s in pair.sizes
                     if (s.system in ("EU", "US") and s.in_stock is True and pair.in_stock
                         if web else s.system == "EU")}
            # The online catalog can omit sizes that are still on a store shelf.
            # A candidate inferred from a size chart still needs the retailer's
            # exact EU label in its physical pickup feed before publication.
            for variant in ([] if web or pair.retailer == "rademar" else variants[pid]):
                eu = (variant.conversions.get("eu") or variant.conversions.get("eu w")
                      or variant.conversions.get("eu m"))
                if eu:
                    label = eu.removeprefix("EU ").strip()
                    sizes.setdefault(("EU", label), RetailSize(label=label, system="EU"))
            seen_variants = set()
            for size in sizes.values():
                variant, confidence = _match_retail_size(size, variants[pid])
                if variant is not None and confidence != 1:
                    variant = None
                alias_quote = None
                if goat and alias_rows:
                    if variant is not None:
                        alias_quote = quote_for_variant(variant, alias_rows, goat.gender)
                    else:
                        alias_quote = quote_for_retail_size(size, alias_rows, goat)
                if variant is None and alias_quote is None:
                    continue
                alias_id = ("alias-" + goat.product_id + "-" + alias_quote.size.replace(".", "-")
                            if alias_quote is not None else None)
                variant_id = variant.variant_id if variant is not None else alias_id
                if alias_id and pair.retailer + ":" + alias_id in tracked_keys:
                    variant_id = alias_id
                if variant_id in seen_variants:
                    continue
                seen_variants.add(variant_id)
                stats["exact_sizes_screened"] += 1
                quote = stockx_quotes.get(variant.variant_id) if variant else None
                exact = pair.for_size(size)
                if not valid_price(exact, cfg, product.retail_price if product else None):
                    continue
                alias_raw = alias_quote.raw if alias_quote is not None else {}
                alias_low = positive_cents(alias_raw.get("lowest_price_cents"))
                alias_bid = positive_cents(alias_raw.get("highest_offer_cents"))
                alias_last = alias_last_at = None
                try:
                    sold_at = datetime.fromisoformat(alias_raw.get("last_sold_at", ""))
                    if (timedelta(0) <= now - sold_at <= timedelta(days=30)
                            and sold_at <= datetime.fromisoformat(alias_at)):
                        alias_last = positive_cents(alias_raw.get("last_sold_price_cents"))
                        alias_last_at = sold_at.isoformat() if alias_last else None
                except (ValueError, TypeError):
                    pass
                stockx_ask = (anchored_ask(quote.lowest_ask, quote.highest_bid, quote.last_sale)
                              if quote is not None and quote.currency == "EUR" else None)
                alias_ask = anchored_ask(alias_low, alias_bid, alias_last) if net_fx else None
                pnl = breakdown("list_ask", stockx_ask, exact.landed_cost, cfg.profit, cfg.vat) if stockx_ask else None
                alias_pnl = alias_breakdown(alias_ask * net_fx, exact.landed_cost,
                                            cfg.alias, cfg.vat, net_fx) if alias_ask else None
                viable = [p for p in (pnl, alias_pnl) if p is not None
                          and round(p.profit, 2) > 0]
                key = pair.retailer + ":" + variant_id
                if not viable and key not in tracked_keys:
                    continue
                entry = dict(key=key, retailer=pair.retailer, sku=pair.style_code,
                             system=size.system, web_at=web_at, web_price=exact.price,
                             stockx_id=variant.variant_id if variant else None,
                             alias_id=goat.product_id + ":" + alias_quote.size if alias_quote else None,
                             pair=pair.name, size=size.label,
                             url=pair.url, slug=pair.url.split("?")[0].rstrip("/").split("/")[-1],
                             cost=exact.landed_cost, product_id=pid, variant_id=variant_id,
                             us_size=variant.size if variant else size.us_size,
                             stockx_url=product.url if product else None,
                             market=quote.model_dump(mode="json") if quote else {"fetched_at": None},
                             stockx_ask=stockx_ask,
                             alias_ask=alias_ask, alias_at=alias_at,
                             alias_url=goat.url if goat else None, alias_bid=alias_bid,
                             alias_low=alias_low, alias_last=alias_last, alias_last_at=alias_last_at,
                             roi=max((p.roic for p in viable), default=0),
                             profit=max((p.profit for p in viable), default=0))
                if key not in candidates or candidates[key]["cost"] > entry["cost"]:
                    candidates[key] = entry
        alias_fields = Counter()
        for row in db.execute("SELECT raw_json FROM goat_snapshots WHERE raw_json IS NOT NULL "
                              "ORDER BY fetched_at DESC LIMIT 250"):
            raw = json.loads(row["raw_json"])
            for item in raw.get("availability", []):
                alias_fields.update(item.keys())
        values = sorted(candidates.values(), key=lambda x: x["roi"], reverse=True)
        return {"at": now.isoformat(), "candidates": values, "coverage": coverage,
            "ghost": cfg.ghost.model_dump(), "fx_at": at if net_fx else None,
            "alias_fields": alias_fields,
            "pricing": {"profit": cfg.profit.model_dump(), "vat": cfg.vat.model_dump(), "net_fx": net_fx,
                        "alias": cfg.alias.model_dump(), "minimum_profit": 0}}
    finally:
        db.close()


if __name__ == "__main__":
    print(json.dumps(snapshot("/data/state.db", set(sys.argv[1:])), ensure_ascii=True))
