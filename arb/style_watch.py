"""Cross-retailer bid coverage for a bounded set of exact footwear styles.

The main scanner retains its normal queue. Only named secondary product pages
may add supply here, and all venues still use their shared product caches.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import logging
import re

from .goat.market import GoatMarket, packet_snapshot_key
from .goat.operations import packet_job
from .matching import normalize_style_code as norm, style_ids_match
from .models import utcnow
from .product_codes import brand_consistent, code_for, market_code, stockx_matches
from .regions import can_price, live_bid_retailers
from .retail import apply_policy, valid_price
from .retailers import create_scraper
from .reverse_search import FreshFetcher, trusted
from .scanner import (_evaluate_product, _match_retail_size, _maybe_alert,
                      _product_from_row, ScanStats)
from .sourcing_market import eu_label, recent

log = logging.getLogger(__name__)
STATE = "inventory:style_watch:v1"
SOURCES = {"weekend", "sns", "rademar"}


def enabled(cfg):
    return bool(cfg.inventory.style_watch and cfg.execution_country == "EE"
                and not cfg.operator_profile_id and cfg.inventory.enabled)


def watches(cfg, shop, sku):
    rc = cfg.retailers.get(shop)
    return bool(shop in SOURCES and rc and rc.mode == "live" and sku and enabled(cfg)
                and norm(sku) in {norm(s) for s in cfg.inventory.style_watch})


def index(cfg, db):
    """Include original manufacturer codes and legacy rows without product_json."""
    keys = {norm(s): s for s in cfg.inventory.style_watch if re.fullmatch(r"[A-Za-z0-9._ -]{5,32}", s)}
    primary = defaultdict(list)
    pointers = defaultdict(dict)
    for row in db.conn.execute("""
        SELECT retailer, product_key, stock_checked_at, stock_error, bid_checked_at, goat_status
        FROM inventory_state WHERE retailer IN (SELECT value FROM json_each(?))
    """, (json.dumps(sorted(live_bid_retailers(cfg))),)):
        sku = keys.get(norm(row["product_key"] or ""))
        if sku:
            primary[sku].append(dict(row))
    for row in db.conn.execute("""
        SELECT *, CASE WHEN json_valid(product_json) THEN
          json_extract(product_json,'$.retailer_sku') END AS shop_sku
        FROM retail_products WHERE retailer IN ('weekend','sns','rademar')
          AND style_code IS NOT NULL ORDER BY last_seen DESC
    """):
        shop = row["retailer"]
        code = market_code(shop, row["style_code"], row["brand"], row["name"], row["shop_sku"])
        sku = keys.get(norm(code))
        if not sku or not watches(cfg, shop, sku) or shop in pointers[sku]:
            continue
        try:
            p = _product_from_row(dict(row))
            if (not trusted(p, shop) or p.url != row["url"] or norm(code_for(p) or "") != norm(sku)):
                continue
            if shop == "weekend" and not p.retailer_sku:
                p.retailer_sku = row["style_code"]
            pointers[sku][shop] = p
        except (ValueError, TypeError, KeyError):
            continue
    return {sku: (primary[sku], pointers[sku]) for sku in keys.values()}


def catalogs(db, cfg, sku):
    sx = db.get_resolution(sku, cfg.stockx.negative_cache_days)
    gp = db.get_goat_product("sku:" + sku, cfg.goat.negative_cache_days)
    stockx = (sx[0] if sx and sx[0] and sx[1] >= max(.95, cfg.filters.alert_min_confidence)
              and stockx_matches(sku, sx[0]) else None)
    alias = gp[0] if gp and gp[0] and style_ids_match(sku, gp[0].sku, gp[0].name) else None
    return stockx, alias


def observations(db, cfg, sku):
    """Real observation times, never the time a job was queued or deferred."""
    sx, gp = catalogs(db, cfg, sku)
    at = db.conn.execute("SELECT max(fetched_at) FROM market_snapshots WHERE product_id=?",
                         (sx.product_id,)).fetchone()[0] if sx else None
    gt = db.conn.execute("SELECT fetched_at FROM goat_snapshots WHERE goat_product_id=?",
                         (packet_snapshot_key(gp.product_id),)).fetchone() if gp else None
    return {"stockx_at": at, "alias_at": gt[0] if gt else None}


class SharedBook(GoatMarket):
    """An existing live source owns discovery and background refresh for a style."""
    reuse_only = False

    async def resolve(self, sx_product, codes):
        if not self.reuse_only:
            return await super().resolve(sx_product, codes)
        if codes and self.operations.allowed(codes):
            found = self.db.get_goat_product("sku:" + codes[0], self.cfg.negative_cache_days)
            return found[0] if found else None

    async def quotes(self, product, max_age_minutes):
        # A profitable candidate can still use the standard confirmation path.
        if self.reuse_only and max_age_minutes > 0:
            # A cheaper second shop can make a previously cold bid worth
            # confirming. A historical quote is screening evidence only.
            rows = self.db.get_goat_snapshot(packet_snapshot_key(product.product_id),
                                             max(max_age_minutes, self.cfg.refresh_minutes_cold))
            if rows is not None and all(q.usd_to_eur and q.product_slug == product.slug for q in rows):
                self.operations.reuse("style_watch")
                return rows, False
            return None, False
        return await super().quotes(product, max_age_minutes)


def numeric_size(s):
    if s.system == "EU":
        return eu_label(s.label) is not None
    if s.system == "US":
        return re.fullmatch(r"\d{1,2}(?:\.5)?[WY]?", s.label)
    return False


def priceable(cfg, old, p, sku):
    if (not p or not p.price_verified or not trusted(p, old.retailer)
            or not watches(cfg, p.retailer, sku) or not can_price(p, cfg)
            or norm(code_for(p) or "") != norm(sku)
            or p.size_stock_unverified or not p.in_stock or not valid_price(p, cfg)
            or not recent(p.scraped_at, utcnow(), 5)):
        return None
    p = apply_policy(p.model_copy(deep=True), cfg)
    p.sizes = [s for s in p.sizes if s.in_stock is True and numeric_size(s)
               and valid_price(p.for_size(s), cfg)]
    if not p.sizes:
        return None
    minimum = min(p.for_size(s).landed_cost - p.extra_cost_eur for s in p.sizes)
    # One order per pair. Do not rely on a membership or combined shipping.
    freight = {"weekend": 0 if minimum > 49 else 2.99, "rademar": 2.90, "sns": 12}
    p.extra_cost_eur = max(p.extra_cost_eur, freight[p.retailer])
    p.buy_note = " ".join(filter(None, (p.buy_note,
        "Delivery order. Check arrival and checkout total before accepting a bid.")))
    return p


async def read_source(scraper, old, sku, cfg, db):
    f = scraper.fetcher
    f.oldest = None
    p = await scraper.enrich(old)
    if (not p or not recent(f.oldest, utcnow(), 5) or not p.price_verified
            or not trusted(p, old.retailer) or not can_price(p, cfg)):
        return None, "unverified"
    if norm(code_for(p) or "") != norm(sku):
        return None, "identity_changed"
    p.scraped_at = f.oldest
    if p.sizes:
        db.sync_alert_stock(p)
    if not p.in_stock:
        return None, "sold_out"
    eligible = priceable(cfg, old, p, sku)
    return eligible, "stocked" if eligible else "unverified"


def owns_book(primary, cfg, now):
    return any(r["goat_status"] in ("available", "no_offer", "no_match")
               and not r["stock_error"]
               and recent(r["stock_checked_at"], now, cfg.inventory.stock_refresh_minutes)
               and recent(r["bid_checked_at"], now, cfg.inventory.stock_refresh_minutes)
               for r in primary)


def clifton_sizes(p, sx, variants):
    """Only this confirmed women's release lacks StockX EU conversions.

    https://au.hoka.com/products/w-clifton-10-1162031-brgl-brgl
    https://hypeibiza.com/p/hoka-one-one-clifton-10-black-rose-gold-womens-1162031-brgl
    """
    if (not sx or sx.product_id != "abfbddfb-9e7b-4c23-b9f8-3e27fe942900"
            or sx.gender != "women" or not stockx_matches("1162031-BRGL", sx)
            or p.retailer != "weekend" or p.retailer_sku != "HK1162031-BRGL"
            or code_for(p) != "1162031-BRGL" or "clifton 10" not in p.name.lower()
            or not variants or any(v.product_id != sx.product_id or
                any(v.conversions.get(k) for k in ("eu", "eu w", "eu m")) for v in variants)):
        return
    for size in p.sizes:
        us = {"37 1/3": "6W", "39 1/3": "7.5W"}.get(size.label)
        if (us and size.system == "EU" and not size.us_size
                and sum(v.size == us for v in variants) == 1):
            size.us_size = us


async def assess(cfg, db, resolver, provider, goat, notifier, sku, products, primary, stats):
    """Only stock with an exact size can trigger a paid seller-price request."""
    sx, _ = catalogs(db, cfg, sku)
    variants = db.get_variants(sx.product_id) if sx else []
    shared = owns_book(primary, cfg, utcnow())
    assessed = {}
    for p in sorted(products, key=lambda x: x.landed_cost):
        if not recent(p.scraped_at, utcnow(), 5):
            assessed[p.retailer] = "expired"
            continue
        if sx and not brand_consistent(p, sx):
            assessed[p.retailer] = "brand_conflict"
            continue
        clifton_sizes(p, sx, variants)
        exact = [s for s in p.sizes if _match_retail_size(s, variants)[1] == 1
                 or (not variants and s.system == "US" and s.us_size)]
        if not exact:
            assessed[p.retailer] = "no_size_link"
            continue
        if goat:
            goat.reuse_only = shared
        # The regular evaluator shares whole-product quotes, TTLs and live
        # confirmation. Do not retry discovery separately for another shop.
        p = p.model_copy(update={"sizes": exact})
        opps, _ = await _evaluate_product(p, cfg, db, resolver, provider, None,
                                          cfg.stockx.market_calls_per_scan > 0, goat=goat)
        shared = True
        assessed[p.retailer] = len(exact)
        for opp in opps:
            if (not notifier or not recent(p.scraped_at, utcnow(), 5)
                    or not any(s.label == opp.size_label and s.system == opp.size_system for s in exact)):
                continue
            await _maybe_alert(opp, None, cfg, db, notifier, stats)
    # A missing retail size is not a missing bid. StockX can refresh the
    # whole product when watch capacity is free. Never spend Packet here.
    if (sx and not any(isinstance(v, int) for v in assessed.values())
            and cfg.stockx.market_calls_per_scan > 0
            and not recent(observations(db, cfg, sku)["stockx_at"], utcnow(),
                           cfg.stockx.refresh_minutes_cold)
            and db.api_requests_last_24h() < cfg.stockx.daily_request_budget * cfg.stockx.watch_budget_ceiling_pct):
        await provider.get_market_data(sx.product_id)
    return assessed


async def cycle(cfg, db, resolver, provider, goat, notifier):
    if not enabled(cfg):
        return
    entries = index(cfg, db)
    stats = ScanStats(False)
    report = json.loads(db.kv_get(STATE) or "{}")
    report = {k: v for k, v in report.items() if k in entries}
    scrapers = {}
    try:
        # Gaps first. Reuse each host session and its ordinary robots and cooldown rules.
        for sku, (primary, pointers) in sorted(entries.items(), key=lambda item: (
                bool(item[1][0]), owns_book(item[1][0], cfg, utcnow()), item[0])):
            previous = report.get(sku, {})
            # Revisit only the previously skipped range-size listings once.
            retry_range = (not previous.get("range_sizes")
                           and previous.get("sources", {}).get("weekend") == "unverified"
                           and "weekend" in pointers and pointers["weekend"].brand == "Crocs")
            if not retry_range and recent(previous.get("at"), utcnow(), cfg.inventory.bid_refresh_minutes):
                continue
            row = {"primary": sorted({r["retailer"] for r in primary}), "sources": {}, "range_sizes": True}
            row["primary_stock_checked_at"] = max((r["stock_checked_at"] for r in primary
                if r["stock_checked_at"] and not r["stock_error"]), default=None)
            row["primary_bid_checked_at"] = max((r["bid_checked_at"] for r in primary
                if r["bid_checked_at"]), default=None)
            products = []
            for shop, old in pointers.items():
                try:
                    if shop not in scrapers:
                        rc = cfg.retailers[shop]
                        scraper = create_scraper(shop, rc, db)
                        await scraper.fetcher.close()
                        scraper.fetcher = FreshFetcher(rc.request_delay_seconds, db)
                        scrapers[shop] = scraper
                    p, status = await read_source(scrapers[shop], old, sku, cfg, db)
                    row["sources"][shop] = status
                    if p:
                        products.append(p)
                except Exception as exc:
                    row["sources"][shop] = "unverified"
                    log.warning("Style watch %s %s stock deferred (%s)", sku, shop, type(exc).__name__)
            try:
                row["linked_sizes"] = await assess(cfg, db, resolver, provider, goat, notifier,
                                                   sku, products, primary, stats)
            except Exception as exc:
                row["deferred"] = type(exc).__name__
                log.warning("Style watch %s market deferred (%s)", sku, type(exc).__name__)
            row.update(observations(db, cfg, sku))
            row["at"] = utcnow().isoformat()
            report[sku] = row
            db.kv_set(STATE, json.dumps(report))
            await asyncio.sleep(0)
        log.info("Style watch checked %d codes, %d alerts delivered", len(report), stats.alerts_sent)
    finally:
        for scraper in scrapers.values():
            await scraper.close()


@packet_job("Live style watch")
async def run_style_watch(cfg, db, resolver, provider, client, notifier):
    market = SharedBook(client, db, cfg.goat) if client else None
    while True:
        try:
            await cycle(cfg, db, resolver, provider, market, notifier)
        except Exception:
            log.exception("Style watch deferred")
        await asyncio.sleep(cfg.inventory.bid_refresh_minutes * 60)
