"""Budgeted sourcing and product-only alerts alongside inventory."""
from __future__ import annotations

import asyncio
import csv
import json
import logging
import os
import tempfile
from datetime import timedelta
from pathlib import Path

from .matching import normalize_style_code, style_ids_match
from .product_codes import market_code, stockx_matches
from .goat.operations import packet_job
from .models import utcnow
from .retail import valid_price
from .retailers import create_scraper
from .sourcing import check_pickups, prepare
from .sourcing_market import recent
from .sourcing_plan import load_inputs
from .sourcing_regional import SHOPS, regional_loop, public_loop
from .sourcing_depth import check_depth
from .sourcing_alerts import queue_live_checks
from .reverse import enabled as reverse_enabled, run_reverse, summaries
from .sourcing_feeds import public_leads

log = logging.getLogger(__name__)


def board_path(cfg):
    return cfg.db_file.with_suffix(".sourcing.json")


def save_report(path, report):
    with tempfile.NamedTemporaryFile("w", dir=path.parent, prefix=path.name + ".",
                                     encoding="utf-8", delete=False) as out:
        tmp = Path(out.name)
        try:
            json.dump(report, out, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        except Exception:
            out.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def last_report(cfg):
    try:
        return json.loads(board_path(cfg).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def previous_targets(cfg):
    """Keep only change detection and refresh hints between full snapshots."""
    data = last_report(cfg)
    rows = []
    priority = []
    for r in data.get("rows", []):
        offers = r["offers"]
        rows.append(dict(key=r["key"],kind=r["kind"],
                         offers=[{"cost":offers[0]["cost"]}] if offers else []))
        if any((o["quantity"] or 1) > 1 and not o["promotion"] and o["cost"] <= r["max_cost"]
               for o in offers):
            priority.append(r["sku"])
    return {"rows":rows}, list(dict.fromkeys(priority))


def export_csv(path, report):
    """One row per size and source. Protect spreadsheet readers from formula cells."""
    def safe(x):
        return "'" + x if isinstance(x, str) and x.lstrip().startswith(("=", "+", "-", "@")) else x

    with Path(path).open("w", newline="", encoding="utf-8-sig") as file:
        writer = csv.writer(file)
        writer.writerow(["Snapshot", "SKU", "Product", "EU", "US", "Category", "Status",
                         "Max landed EUR", "Source", "Location", "Channel", "Observed",
                         "Landed EUR", "Quantity", "Promotion scenario", "Bid exits", "Est. profit EUR",
                         "Included in estimate", "Ask scenarios", "Link", "Markets and timestamps"])
        for row in report["rows"]:
            for index, o in enumerate(row["offers"] + row["references"] or [{}]):
                writer.writerow(map(safe, [report["at"], row["sku"], row["name"], row["eu"], row["us"],
                    ", ".join(row["tags"]), o.get("status") or ("promotion" if o.get("promotion")
                    else "bid" if o.get("units") else "ask" if o.get("asks")
                    else "watch" if o else "target"), row["max_cost"],
                    o.get("shop"), o.get("location") or ", ".join(o.get("locations", [])),
                    o.get("channel"), o.get("observed_at", o.get("at")),
                    o.get("cost"), o.get("quantity"), o.get("promotion"), json.dumps(o.get("units", [])),
                    o.get("total"), row["included"] and index == 0, json.dumps(o.get("asks", [])),
                    o.get("url"), json.dumps(row["markets"])]))


async def discover(name, cfg, db, limit=None, inputs=None):
    """Streaming research inventory does not enter the normal purchase queue."""
    rc = cfg.retailers[name].model_copy()
    if name == "rademar":
        rc.sitemap_slice_per_scan = min(rc.sitemap_slice_per_scan, 36)
        rc.slug_filters = list(set(rc.slug_filters) | {"asics","hoka","saucony","salomon","timberland","crocs"})
    if limit:
        rc.sitemap_slice_per_scan = min(rc.sitemap_slice_per_scan, limit)
    if name == "overkill":
        rc.request_delay_seconds = max(15, rc.request_delay_seconds)
    scraper = create_scraper(name, rc, db)
    count = 0
    try:
        if name == "overkill":
            # Do not crawl this host's segmented sitemap. Prefer sale-page
            # handles bearing an exact code from the scanner's demand index.
            previous = await asyncio.to_thread(last_report, cfg)
            wanted = {normalize_style_code(r["sku"]) for r in previous.get("rows", [])}
            rules = inputs or load_inputs(cfg)
            wanted.update(map(normalize_style_code, rules.watch + rules.discontinued))
            stream = scraper.sale_targets(wanted, min(4, limit or 4))
        else:
            stream = scraper.iter_catalog()
        async for product in stream:
            if not product.style_code or not valid_price(product, cfg):
                continue
            if name == "rademar" and product.in_stock:
                product = await scraper.confirm_quantities(product) or product
            db.upsert_retail_product(product)
            count += 1
            if limit and count >= limit:
                break
        db.kv_set("sourcing:shop:" + name, json.dumps(dict(
            at=utcnow().isoformat(), products=count, partial=bool(scraper.fetcher.failures))))
        return count
    finally:
        await scraper.close()


def market_queue(cfg, db, inputs, now):
    """Reserve time for explicitly wanted SKUs, clearance and missing web stock."""
    budget = cfg.sourcing.market_products
    if not budget:
        return []
    wanted = inputs.watch + inputs.discontinued + [
        lot.sku for lot in inputs.lots if lot.observed_at <= now < lot.expires_at]
    seen = json.loads(db.kv_get("sourcing:checked") or "{}")
    seen = {k: v for k, v in seen.items() if recent(v, now, 7 * 1440)}
    candidates = {}
    shops = list(cfg.sourcing.discovery_retailers)
    if cfg.sourcing.regional:
        shops.extend(SHOPS)
        for code in sorted({r["sku"] for r in public_leads(db, now) if r["sku"]}):
            candidates[code] = (False, -1)
    pickup = [n for n in ("sportland", "ballzy") if n in cfg.retailers and cfg.retailers[n].enabled]
    for code, retailer, price, regular, brand, name, shop_sku in db.conn.execute("""
        SELECT style_code,retailer,price,list_price,brand,name,
               CASE WHEN json_valid(product_json) THEN json_extract(product_json,'$.retailer_sku') END
        FROM retail_products
        WHERE style_code IS NOT NULL AND (
            (retailer IN (SELECT value FROM json_each(?)) AND in_stock=1 AND last_seen>=?)
            OR (retailer IN (SELECT value FROM json_each(?)) AND in_stock=0))
        AND json_valid(sizes_json) AND EXISTS (
          SELECT 1 FROM json_each(sizes_json) WHERE json_extract(value,'$.system') IN ('EU','US','USM','USW'))
        ORDER BY last_seen DESC LIMIT 5000""", (json.dumps(shops),
            (now - timedelta(minutes=cfg.inventory.stock_refresh_minutes)).isoformat(), json.dumps(pickup))):
        discount = 1 - price / regular if regular and price else 0
        code = market_code(retailer, code, brand, name, shop_sku)
        candidates.setdefault(code, (retailer not in shops, -discount))
    for code in wanted:
        candidates[code] = (False, -2)
    due = []
    for code in candidates:
        key = normalize_style_code(code)
        if key and not recent(seen.get(key), now, 30 if code in wanted else 240):
            due.append(code)
    due.sort(key=lambda code: (code not in wanted, candidates[code][0],
                               seen.get(normalize_style_code(code), ""), candidates[code][1], code))
    # A long watch list must leave a slot for other discovery each round.
    if budget > 1 and len(due) > budget and due[budget - 1] in wanted:
        other = next((code for code in due if code not in wanted), None)
        if other:
            due.remove(other)
            due.insert(budget - 1, other)
    selected = []
    for code in due:
        key = normalize_style_code(code)
        if seen.get(key) == now.isoformat():
            continue
        selected.append(code)
        seen[key] = now.isoformat()
        if len(selected) == budget:
            break
    db.kv_set("sourcing:checked", json.dumps(seen))
    return selected


async def refresh_markets(cfg, db, resolver, provider, goat, inputs, priority=()):
    """Each venue gets its own attempt. No production alert or stock record is synthesized."""
    if priority:
        inputs = inputs.model_copy(update={"watch":[*inputs.watch,*priority]})
    for code in market_queue(cfg, db, inputs, utcnow()):
        sx = None
        try:
            if (resolver and cfg.stockx.market_calls_per_scan > 0 and db.api_requests_last_24h() <
                    cfg.stockx.daily_request_budget * cfg.stockx.watch_budget_ceiling_pct):
                sx, confidence = await resolver.resolve([code])
                if sx and (confidence < max(.95, cfg.filters.alert_min_confidence)
                           or not stockx_matches(code, sx)):
                    sx = None
                if sx:
                    variants = await resolver.variants(sx.product_id)
                    if variants and not any(db.get_market_snapshot(v.variant_id, 4) for v in variants):
                        await provider.get_market_data(sx.product_id)
        except Exception as error:
            log.warning("Sourcing StockX unavailable for %s (%s)", code, type(error).__name__)
        try:
            if goat and goat.active and cfg.goat.enabled and cfg.alias.enabled:
                gp = await goat.resolve(sx, [code])
                if gp and style_ids_match(code, gp.sku, gp.name):
                    await goat.quotes(gp, 4)
        except Exception as error:
            log.warning("Sourcing Alias unavailable for %s (%s)", code, type(error).__name__)


async def cycle(cfg, db=None, *, inputs=None, limit=0, previous=None, goat=None):
    inputs = inputs or load_inputs(cfg)
    board = await asyncio.to_thread(prepare, cfg, inputs)
    cursor = int(db.kv_get("sourcing:cursor") or 0) if db else 0
    if limit:
        cursor = await check_pickups(board, db, limit, cursor)
        if db:
            db.kv_set("sourcing:cursor", str(cursor))
    if goat is not None:
        await check_depth(board, goat)
        board.now = utcnow()
    report = await asyncio.to_thread(board.report, previous)
    if db:
        if reverse_enabled(cfg):
            report["reverse"] = list(summaries(db, utcnow()).values())
        if cfg.sourcing.regional:
            report["leads"] = public_leads(db, board.now)
            for check in report.get("reverse", []):
                if recent(check["at"], utcnow(), 360):
                    report["leads"].extend(check["leads"])
            report["leads"] = list({r["url"]: r for r in report["leads"]}.values())
        report["discovery"] = {name: json.loads(db.kv_get("sourcing:shop:" + name) or "null")
                               for name in [*cfg.sourcing.discovery_retailers, *(SHOPS if cfg.sourcing.regional else ())]}
    return report


@packet_job("Sourcing board")
async def run_sourcing(cfg, db, resolver, provider, goat, *, alerts_enabled=False):
    """Runs only in the full inventory scheduler. Shop and market errors are isolated."""
    from .config import Secrets
    from .notify import DiscordNotifier
    destination = (Secrets().ghost_destination() if alerts_enabled and cfg.sourcing.discord
                   and cfg.notifications.method == "discord" else None)
    planning = DiscordNotifier(destination) if destination else None
    async def catalog(name):
        while True:
            try:
                count = await discover(name, cfg, db)
                log.info("Sourcing %s observed %d products", name, count)
            except Exception:
                log.exception("Sourcing catalog unavailable for %s", name)
            await asyncio.sleep(max(1, cfg.retailers[name].scan_interval_minutes) * 60)

    async def publish():
        while True:
            try:
                inputs = load_inputs(cfg)
                previous, priority = await asyncio.to_thread(previous_targets, cfg)
                await refresh_markets(cfg, db, resolver, provider, goat, inputs, priority)
                report = await cycle(cfg, db, inputs=inputs, limit=cfg.sourcing.pickup_products,
                                     previous=previous, goat=goat)
                await asyncio.to_thread(save_report, board_path(cfg), report)
                queued = queue_live_checks(cfg, db, report) if alerts_enabled else 0
                log.info("Sourcing published %d targets, %d live checks queued", len(report["rows"]), queued)
                for row in report["rows"]:
                    if row["change"] and row["included"]:
                        log.info("Sourcing %s %s EU %s US %s at %s, estimated profit EUR %.2f",
                                 row["change"], row["sku"], row["eu"], row["us"],
                                 row["offers"][0]["shop"], row["offers"][0]["total"])
                del previous, report
            except Exception as exc:
                log.exception("Sourcing refresh failed (%s)", type(exc).__name__)
            await asyncio.sleep(cfg.sourcing.refresh_minutes * 60)

    regions = [regional_loop(cfg, db, resolver), public_loop(db)] if cfg.sourcing.regional else []
    if reverse_enabled(cfg):
        regions.append(run_reverse(cfg, db, resolver, provider, goat, planning))
    try:
        await asyncio.gather(publish(), *regions, *(catalog(n) for n in set(cfg.sourcing.discovery_retailers)
                                                 if n in cfg.retailers and not cfg.retailers[n].enabled))
    finally:
        if planning:
            await planning.close()


@packet_job("Manual sourcing")
async def command(args):
    from .cli import _build_goat, _build_stockx
    from .config import Secrets, load_config
    from .db import Database

    cfg = load_config(args.config)
    inputs = load_inputs(cfg, args.inputs)
    db = goat = client = None
    try:
        if args.pickup or args.refresh or args.discover:
            db = Database(cfg.db_file)
        if args.discover:
            for name in cfg.sourcing.discovery_retailers:
                print(f"{name} - {await discover(name, cfg, db, args.discover, inputs)} products")
        if args.refresh:
            secrets = Secrets()
            resolver = provider = None
            if secrets.stockx_configured:
                client, resolver, provider = _build_stockx(cfg, secrets, db)
            goat = _build_goat(cfg, secrets, db)
            if not goat and not resolver:
                raise ValueError("A configured marketplace is required for --refresh")
            await refresh_markets(cfg, db, resolver, provider, goat, inputs)
        report = await cycle(cfg, db, inputs=inputs, limit=cfg.sourcing.pickup_products if args.pickup else 0,
                             previous=last_report(cfg), goat=goat)
        if args.csv:
            export_csv(args.csv, report)
        if args.output or args.publish:
            save_report(Path(args.output) if args.output else board_path(cfg), report)
        print(json.dumps({k: v for k, v in report.items() if k != "rows"}, ensure_ascii=True))
        for row in report["rows"][:args.limit]:
            print(row["sku"], "EU", row["eu"], "US", row["us"], row["kind"],
                  "max EUR", row["max_cost"], row["offers"][0]["shop"] if row["offers"] else "")
        return 0
    finally:
        if goat:
            await goat.close()
        if client:
            await client.close()
        if db:
            db.close()
