"""CLI entry point.

  python -m arb scan [--once] [--dry-run] [--retailer NAME] [--limit N]
                     [--provider official|fixture]
  python -m arb selftest          offline pipeline check, no network/creds
  python -m arb resolve CODE      one live style-code resolution (debug)
  python -m arb goat CODE         GOAT match + live offers via Packet (debug)
  python -m arb status            DB / budget overview
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from typing import Optional

# The AV product on this machine injects SSLKEYLOGFILE=\\.\aswMonFltProxy\<handle>
# into every process it launches. ssl.create_default_context() honours that
# variable, cannot open the device, and every httpx client construction dies
# with PermissionError before a single request is made. We never want to dump
# TLS session keys anyway, so drop it before any SSL context exists.
os.environ.pop("SSLKEYLOGFILE", None)

from .config import AppConfig, Secrets, load_config
from .db import Database
from .notify import ConsoleNotifier, DiscordNotifier, Notifier, TelegramNotifier
from .stockx.auth import TokenManager
from .stockx.client import StockXAPIError, StockXClient
from .stockx.market import StockXOfficialProvider

log = logging.getLogger("arb")


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S", stream=sys.stdout)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _build_stockx(cfg: AppConfig, secrets: Secrets, db: Database):
    from .stockx.auth import TokenManager
    from .stockx.catalog import CatalogResolver
    from .stockx.client import StockXClient
    from .stockx.market import StockXOfficialProvider

    client = StockXClient(TokenManager(secrets, db), db, cfg.stockx)
    resolver = CatalogResolver(client, db, cfg.stockx.negative_cache_days,
                               cfg.stockx.max_new_resolutions_per_scan,
                               cfg.stockx.gtin_lookups_per_scan)
    provider = StockXOfficialProvider(client, db, cfg.stockx)
    return client, resolver, provider


def _build_goat(cfg: AppConfig, secrets: Secrets, db: Database):
    """GOAT offers via Packet (pckt.sh), or None when not configured — the
    scanner then runs StockX-only, exactly as before."""
    if not cfg.goat.enabled or not cfg.alias.enabled:
        return None
    if not getattr(secrets, "packet_configured", False):   # tests stub Secrets
        log.info("PACKET_API_KEY not set — GOAT pricing off, StockX only")
        return None
    from .goat.client import PacketClient
    from .goat.market import GoatMarket
    return GoatMarket(PacketClient(secrets.packet_api_key, db, cfg.goat),
                      db, cfg.goat)


def _build_notifier(cfg: AppConfig, secrets: Secrets, dry_run: bool) -> Notifier:
    method = cfg.notifications.method
    if dry_run or method == "console":
        return ConsoleNotifier()
    if method == "discord":
        return DiscordNotifier(secrets)
    if method == "telegram":
        return TelegramNotifier(secrets)
    raise SystemExit(f"unknown notifications.method '{method}'")


async def _cmd_scan(args) -> int:
    cfg = load_config(args.config)
    if getattr(args, "backfill", False):
        # one-time full-catalog pass: lift the per-scan caps; the daily budget
        # guard and 1 req/s throttle still apply, and everything lands in cache
        cfg.stockx.max_new_resolutions_per_scan = 10**9
        cfg.stockx.market_calls_per_scan = 10**9
        args.once = True
    secrets = Secrets()
    if args.provider == "fixture":
        # fixture runs seed fake catalog data — keep them out of the real state
        db = Database(cfg.db_file.with_name("state-fixture.db"))
    else:
        db = Database(cfg.db_file)
    # Offline fixture opportunities must never reach a real webhook.
    if args.provider == "fixture":
        args.dry_run = True
    notifier = _build_notifier(cfg, secrets, args.dry_run)

    goat = None
    if args.provider == "fixture":
        from . import fixtures
        from .stockx.market import FixtureProvider
        fixtures.seed_catalog(db)
        provider = FixtureProvider(fixtures.market_data())
        client = None

        from .stockx.catalog import CatalogResolver
        resolver = CatalogResolver(None, db, cfg.stockx.negative_cache_days)  # type: ignore[arg-type]
    else:
        if not secrets.stockx_configured:
            log.error("STOCKX_* credentials missing in .env — run with "
                      "--provider fixture to test without them")
            return 2
        client, resolver, provider = _build_stockx(cfg, secrets, db)
        goat = _build_goat(cfg, secrets, db)

    from .scanner import run_loop, run_scan
    try:
        exit_code = 0
        if args.once:
            retailers = ([args.retailer] if args.retailer else
                         [n for n, rc in cfg.retailers.items() if rc.enabled])
            for name in retailers:
                result = await run_scan(name, cfg, db, resolver, provider, notifier,
                               limit=args.limit,
                               force_fresh_all=getattr(args, "force_fresh", False),
                               goat=goat, dry_run=args.dry_run)
                if result.status != "success":
                    exit_code = 1
        else:
            await run_loop(cfg, db, resolver, provider, notifier,
                           retailer_filter=args.retailer, goat=goat,
                           dry_run=args.dry_run)
    finally:
        if client is not None:
            await client.close()
        if goat is not None:
            await goat.close()
        await notifier.close()
        db.close()
    return exit_code


async def _cmd_auth(args) -> int:
    from .stockx.authorize import run_auth_flow
    await run_auth_flow(manual=args.manual, port=args.port,
                        redirect_uri=args.redirect_uri)
    return 0


async def _cmd_selftest(args) -> int:
    """Offline end-to-end: fixtures through the real pipeline, in-memory DB."""
    from . import fixtures
    from .scanner import _cheap_screen, _evaluate_product, _maybe_alert, run_scan, ScanStats
    from .stockx.catalog import CatalogResolver
    from .stockx.market import FixtureProvider

    cfg = load_config(args.config)
    db = Database(":memory:")
    fixtures.seed_catalog(db)
    provider = FixtureProvider(fixtures.market_data())
    resolver = CatalogResolver(None, db, 3)  # type: ignore[arg-type]
    notifier = ConsoleNotifier()

    failures: list[str] = []
    all_opps = []
    for product in fixtures.retail_products():
        if not _cheap_screen(product, cfg):
            failures.append(f"fixture excluded by scan screen: {product.url}")
            continue
        opps, _ = await _evaluate_product(product, cfg, db, resolver, provider,
                                          scraper=None, allow_market_call=True)
        all_opps.extend(opps)

    # expectations: AJ1 size 42 profitable; size 44 null-market (skipped);
    # size 45 out of stock (skipped); Campus below min profit; sizeless Lego
    # profitable at product level; sizeless PS5 refused on its region marker
    # despite clearing the floor by a mile.
    #
    # The old assertion here was "exactly 1 opportunity, size 42" — it could
    # not observe a sizeless product at all, which is why the expansion plan's
    # "re-run the sneakers unchanged" acceptance test proved nothing.
    sized = [o for o in all_opps if not o.sizeless]
    sizeless = [o for o in all_opps if o.sizeless]
    if len(sized) != 1:
        failures.append(f"expected exactly 1 sized opportunity, got {len(sized)}")
    if len(sizeless) != 1:
        failures.append(f"expected exactly 1 sizeless opportunity, got "
                        f"{len(sizeless)}")
    elif sizeless[0].retail.style_code != "75192":
        failures.append(f"wrong sizeless item: {sizeless[0].retail.style_code}")
    if any(o.retail.ean == fixtures.FIX_PS5_EAN for o in all_opps):
        failures.append("region-marked product alerted without confirmation")
    if not any(r["reason"] == "region_marker_unconfirmed" for r in db.list_reviews()):
        failures.append("PS5 fixture never reached the region guard")

    if sized:
        opp = sized[0]
        if opp.size_label != "42":
            failures.append(f"wrong size alerted: {opp.size_label}")
        # Derived from the live config, not hardcoded: fee literals here went
        # stale the moment the Level 1 rate was corrected 9.5% -> 9% (audit 10.3).
        p = cfg.profit
        expected_profit = (145
                           - max(145 * p.transaction_fee_pct,
                                 p.min_transaction_fee_eur)
                           - 145 * p.processing_fee_pct
                           - p.shipping_to_stockx_eur
                           - 79)
        if abs(opp.sell_now.profit - expected_profit) > 0.01:
            failures.append(f"sell_now profit {opp.sell_now.profit:.2f} != "
                            f"{expected_profit:.2f}")
        if opp.market.sales_72h is not None:
            failures.append("official-style fixture should have None sales_72h")

        class _NoEnrich:
            async def enrich(self, p):  # price_verified fixtures never enrich
                raise AssertionError("enrich should not be called")

        stats = ScanStats()
        await _maybe_alert(opp, _NoEnrich(), cfg, db, notifier, stats)
        if stats.alerts_sent != 1:
            failures.append("first alert was not sent")
        await _maybe_alert(opp, _NoEnrich(), cfg, db, notifier, stats)
        if stats.alerts_sent != 1:
            failures.append("duplicate alert was not suppressed")

    # Exercise the public scan orchestration too, not just its pricing helper.
    from .config import RetailerConfig
    scan_cfg = cfg.model_copy(deep=True)
    class _FixtureScraper:
        def __init__(self, name):
            self.name = name
        async def scan(self):
            return [p for p in fixtures.retail_products() if p.retailer == self.name]
        async def enrich(self, p):
            raise AssertionError("fixtures already have verified page data")
        async def close(self):
            pass
    full_db = Database(":memory:")
    try:
        fixtures.seed_catalog(full_db)
        full_resolver = CatalogResolver(None, full_db, 3)
        for name in ("ballzy", "apollo", "klick"):
            scan_cfg.retailers[name] = RetailerConfig()
        for cycle in range(2):
            delivered = 0
            for name in ("ballzy", "apollo", "klick"):
                result = await run_scan(name, scan_cfg, full_db, full_resolver,
                    provider, notifier, scraper=_FixtureScraper(name))
                delivered += result.alerts_sent
            if delivered != (2 if cycle == 0 else 0):
                failures.append(f"full scan cycle {cycle}: {delivered} alerts")
    finally:
        full_db.close()
        db.close()
    print()
    if failures:
        for f in failures:
            print(f"FAIL: {f}")
        return 1
    print("selftest OK: full scan -> 1 sized + 1 sizeless alert; "
          "region guard reached, null market skipped, second scan deduplicated")
    return 0


async def _cmd_resolve(args) -> int:
    cfg = load_config(args.config)
    secrets = Secrets()
    if not secrets.stockx_configured:
        log.error("STOCKX_* credentials missing in .env")
        return 2
    db = Database(cfg.db_file)
    client, resolver, provider = _build_stockx(cfg, secrets, db)
    try:
        product, confidence = await resolver.resolve([args.code])
        if product is None:
            print(f"no StockX match for {args.code}")
            return 1
        print(f"{product.title}  [{product.brand}]")
        print(f"  productId : {product.product_id}")
        print(f"  styleId   : {product.style_id}")
        print(f"  url       : {product.url}")
        print(f"  confidence: {confidence}")
        variants = await resolver.variants(product.product_id)
        print(f"  variants  : {len(variants)}")
        if args.market:
            from .stockx.client import StockXAPIError
            try:
                md = await provider.get_market_data(product.product_id)
            except StockXAPIError as e:
                print(f"  market data unavailable: {e.message}")
                return 1
            for v in variants:
                m = md.get(v.variant_id)
                if m:
                    print(f"    US {v.size or '?':>5}  ask {m.lowest_ask}  "
                          f"bid {m.highest_bid}")
    finally:
        await client.close()
        db.close()
    return 0


async def _cmd_goat_public(args) -> int:
    """Read-only public EE diagnostic, available while automatic GOAT is paused."""
    import json
    from .goat.public import PublicOfferClient, PublicOfferError

    client = PublicOfferClient()
    try:
        snapshot = await client.fetch(args.product_id)
        print(json.dumps({"status": "offers" if snapshot.offers else "no_offers",
            "product_id": snapshot.product_id, "country": snapshot.country_code,
            "currency": snapshot.currency, "source_url": snapshot.source_url,
            "fetched_at": snapshot.fetched_at.isoformat(),
            "source_date": snapshot.source_date.isoformat(),
            "offers": [{"us_size": o.size, "top_offer_usd": o.amount_usd_cents / 100}
                       for o in snapshot.offers],
            "diagnostic_only": True, "automatic_goat_enabled_by_this_command": False}))
        return 0
    except PublicOfferError as e:
        print(json.dumps({"status": "unknown", "reason": str(e),
                          "country": "EE", "currency": "USD", "diagnostic_only": True}))
        return 2
    finally:
        await client.close()


async def _cmd_goat(args) -> int:
    """Debug one style code against GOAT via Packet: the Alias match, the raw
    prices body, the USD->EUR rate and the offers read from it per size."""
    import json as _json

    from .goat.market import (drop_implausible, match_goat_hits,
                              parse_alias_sell_now, quote_for_variant)
    from .models import StockXProduct

    cfg = load_config(args.config)
    secrets = Secrets()
    if not secrets.packet_configured:
        log.error("PACKET_API_KEY missing in .env")
        return 2
    db = Database(cfg.db_file)
    # Explicit diagnostic only: it must not require enabling automatic alerts.
    from .goat.client import PacketClient, ALIAS_EU
    from .goat.market import GoatMarket
    goat = GoatMarket(PacketClient(secrets.packet_api_key, db, cfg.goat), db, cfg.goat)
    print(f"Packet region: {ALIAS_EU}; target market: EE; diagnostic only")
    client = goat.client
    sx_client = None
    try:
        hits = await client.alias_search(args.code.replace("-", " "))
        product, n = match_goat_hits(args.code, hits)
        print(f"Alias search '{args.code}': {len(hits)} hits, "
              f"{n} exact SKU match(es)")
        for h in hits[:5]:
            print(f"  {str(h.get('sku')):<14} {h.get('slug')}")
        if product is None:
            print("no unambiguous GOAT match — nothing would be priced")
            return 1
        print(f"matched: {product.name}  [{product.sku}]  {product.url}")

        rate = await goat.usd_to_eur()
        if rate is None:
            print("no USD->EUR rate — GOAT offers cannot be priced in EUR")
            return 1
        print(f"USD->EUR {rate:.4f}, less {cfg.goat.fx_spread_pct:.0%} "
              "conversion spread")
        raw = await client.alias_prices(product.slug)
        text = _json.dumps(raw, indent=1, default=str)
        print(f"\nraw prices body ({len(text)} chars, first {args.raw_chars}):")
        print(text[:args.raw_chars])
        quotes = parse_alias_sell_now(raw, rate, cfg.goat.fx_spread_pct)
        print(f"\n{len(quotes)} size(s) with Alias EU Sell Now bids (new, good box):")
        print("Alias seller region 2 includes Estonia. This diagnostic does not send alerts.")
        for q in sorted(quotes, key=lambda q: float(q.size)
                        if q.size.replace(".", "").isdigit() else 0):
            state = 'SELL NOW' if q.execution_verified else 'UNVERIFIED / STALE'
            print(f"  US {q.size:>5}  Alias bid ${q.offer_usd:.0f} = €{q.highest_offer:.2f} ({state})")

        if args.compare:
            if not secrets.stockx_configured:
                print("\n--compare needs STOCKX_* credentials")
                return 0
            sx_client, resolver, provider = _build_stockx(cfg, secrets, db)
            sx, _conf = await resolver.resolve([args.code])
            if not isinstance(sx, StockXProduct):
                print(f"\nno StockX match for {args.code}")
                return 0
            variants = await resolver.variants(sx.product_id)
            md = await provider.get_market_data(sx.product_id)
            reference = max([sx.retail_price or 0.0]
                            + [m.lowest_ask or 0.0 for m in md.values()]
                            + [m.highest_bid or 0.0 for m in md.values()])
            sane = drop_implausible(quotes, reference,
                                    cfg.goat.max_offer_vs_reference, args.code)
            print(f"\nStockX {sx.title} — per size (StockX bid vs Alias EU Sell Now):")
            for v in variants:
                m = md.get(v.variant_id)
                q = quote_for_variant(v, sane, product.gender)
                bid = f"€{m.highest_bid:.0f}" if m and m.highest_bid else "—"
                offer = (f"€{q.highest_offer:.0f} (GOAT {q.size})"
                         if q and q.highest_offer else "—")
                print(f"  US {v.size or '?':>6}  bid {bid:>6}  offer {offer}")
    except Exception as e:
        print(f"Packet call failed: {e}")
        return 1
    finally:
        await goat.close()
        if sx_client is not None:
            await sx_client.close()
        db.close()
    return 0


async def _cmd_report(args) -> int:
    """What can I buy and flip RIGHT NOW?

    Re-checks every recorded opportunity against live bids and the current
    retail price before printing. The stored figures are history: bids get
    taken and prices change, so printing them unverified would invite buying
    against a bid that no longer exists.
    """
    import json as _json
    import sqlite3

    from .models import Opportunity
    from .profit import scenarios
    from .retail import apply_policy, same_identity, valid_price
    from .retailers import create_scraper
    from .scanner import _product_from_row, _match_retail_size
    from .notify import size_text
    from .venues import check_sell_now

    cfg = load_config(args.config)
    # read-only: the scanner may be mid-write, and we must never block it
    ro = sqlite3.connect(cfg.db_file.resolve().as_uri() + "?mode=ro", uri=True, timeout=30)
    ro.row_factory = sqlite3.Row
    rows = ro.execute("SELECT key, last_alerted, payload_json "
                      "FROM opportunities").fetchall()
    if not rows:
        print("no opportunities recorded yet")
        ro.close()
        return 0

    secrets = Secrets()
    if args.no_verify or not secrets.stockx_configured:
        if not args.no_verify:
            print("(StockX not configured — showing stored figures UNVERIFIED)")
        _print_stored(rows, ro, args.limit)
        ro.close()
        return 0

    # Report calls consume the same official API quota as scanner calls. Use
    # the configured DB so budget accounting remains global and the refreshed
    # snapshots benefit the scanner too. WAL keeps the read-only connection
    # above concurrent with these short writes.
    api_db = Database(cfg.db_file)
    client = StockXClient(TokenManager(secrets, api_db), api_db, cfg.stockx)
    provider = StockXOfficialProvider(client, api_db, cfg.stockx)
    goat = _build_goat(cfg, secrets, api_db)
    live, gone = [], []
    scrapers = {}
    confirmed_pages = {}
    markets = {}
    try:
        for r in rows:
            o = Opportunity.model_validate_json(r["payload_json"])
            rcfg = cfg.retailers.get(o.retail.retailer)
            if rcfg is None or not rcfg.enabled:
                gone.append((o, "retailer disabled or not configured"))
                continue
            cur = ro.execute("SELECT * FROM "
                             "retail_products WHERE retailer=? AND url=?",
                             (o.retail.retailer, o.retail.url)).fetchone()
            page_key = (o.retail.retailer, o.retail.url)
            if page_key not in confirmed_pages:
                scraper = scrapers.get(o.retail.retailer)
                if scraper is None:
                    scraper = create_scraper(o.retail.retailer, rcfg, api_db)
                    scrapers[o.retail.retailer] = scraper
                previous = (_product_from_row(dict(cur)) if cur is not None
                            else o.retail.model_copy(update={"price_verified": False}))
                try:
                    confirmed = await scraper.enrich(apply_policy(previous, cfg))
                except Exception:
                    log.exception("could not confirm retail listing %s", o.retail.url)
                    confirmed = None
                confirmed_pages[page_key] = confirmed
            confirmed = confirmed_pages[page_key]
            if confirmed is None or not confirmed.price_verified or not same_identity(o.retail, confirmed):
                gone.append((o, "retail price/identity could not be confirmed"))
                continue
            confirmed = apply_policy(confirmed.model_copy(deep=True), cfg)
            if not valid_price(confirmed, cfg, o.stockx.retail_price if o.stockx else None):
                gone.append((o, "retail price/currency failed validation"))
                continue
            api_db.upsert_retail_product(confirmed)
            api_db.sync_alert_stock(confirmed)
            if not confirmed.in_stock:
                gone.append((o, "out of stock"))
                continue
            if not o.sizeless:
                from .goat.market import quote_for_retail_size
                matching = [s for s in confirmed.sizes if s.in_stock is True
                            and (_match_retail_size(s, [o.variant])[1] == 1.0 if o.variant
                                 else quote_for_retail_size(s, [o.goat.quote], o.goat.product) is not None)]
                if len(matching) != 1:
                    gone.append((o, "size stock not confirmed"))
                    continue
                size = matching[0]
                confirmed = confirmed.for_size(size)
                o.size_label, o.size_system = size.label, size.system.upper()
            if not valid_price(confirmed, cfg, o.stockx.retail_price if o.stockx else None):
                gone.append((o, "retail price/currency failed validation"))
                continue
            if o.stockx and o.stockx.product_id not in markets:
                try:
                    markets[o.stockx.product_id] = await provider.get_market_data(o.stockx.product_id)
                except Exception as e:
                    markets[o.stockx.product_id] = e
            if o.stockx:
                checked = await check_sell_now(o.stockx, o.variant, confirmed.landed_cost,
                                                cfg, provider, goat,
                                                markets=markets[o.stockx.product_id], apply_liquidity=True)
            else:
                from .venues import check_goat_only
                checked = await check_goat_only(o.goat.product, size, confirmed.landed_cost,
                                                cfg, goat)
            profit = checked.best[1].profit if checked.best else float("-inf")
            if profit <= 0 or profit < cfg.filters.min_profit_eur:
                gone.append((o, checked.describe().replace("\n", "; ")))
                continue
            o.retail = confirmed
            live.append((profit, o, confirmed.price, checked, True))
    finally:
        for scraper in scrapers.values():
            await scraper.close()
        await client.close()
        if goat is not None:
            await goat.close()
        api_db.close()

    print(f"=== LIVE SELL-NOW OPPORTUNITIES: {len(live)} "
          f"(retail price, stock and configured sell-now venues re-checked now) ===")
    for profit, o, price, checked, size_ok in sorted(live, key=lambda x: -x[0])[:args.limit]:
        if o.sizeless:
            flag = "no size (single variant)"
        else:
            flag = ("size in stock" if size_ok else
                    "SIZE NOT IN STOCK" if size_ok is False else
                    "size stock UNKNOWN")
        where = "—" if o.sizeless else size_text(o)
        print(f"\n  €{profit:+8.2f}  {o.title[:52]}")
        print(f"            {where} @ {o.retail.retailer} €{price:.2f}"
              f" | {flag}")
        print("            " + checked.describe().replace("\n", "\n            "))
        print(f"            {o.retail.url}")
    if gone:
        print(f"\n=== not confirmed / below profit floor: {len(gone)} ===")
        for o, why in gone[:args.limit]:
            size = "—" if o.sizeless else size_text(o)
            print(f"  {o.title[:44]:46} {size:<9} {why}")
    open_reviews = ro.execute(
        "SELECT COUNT(*) FROM review_queue WHERE resolved=0").fetchone()[0]
    if open_reviews:
        print(f"\nreview queue: {open_reviews} open items")
    ro.close()
    return 0


async def _cmd_review(args) -> int:
    """Read and manually close conservative match/size review entries."""
    import json as _json

    cfg = load_config(args.config)
    db = Database(cfg.db_file)
    try:
        if args.resolve is not None:
            if db.resolve_review(args.resolve):
                print(f"review {args.resolve} resolved")
                return 0
            print(f"open review {args.resolve} not found")
            return 1

        rows = db.list_reviews(limit=args.limit, reason=args.reason,
                               retailer=args.retailer,
                               resolved=args.resolved)
        if not args.resolved:
            counts = db.review_reason_counts()
            total = sum(r["n"] for r in counts)
            summary = ", ".join(f"{r['reason']}={r['n']}" for r in counts)
            print(f"open reviews: {total}" + (f" ({summary})" if summary else ""))
        print(f"showing {len(rows)} {'resolved' if args.resolved else 'open'} rows")
        for row in rows:
            try:
                detail = _json.loads(row["detail_json"] or "{}")
                detail_text = _json.dumps(detail, ensure_ascii=False,
                                          separators=(",", ":"))
            except (TypeError, ValueError):
                detail_text = str(row["detail_json"] or "")
            print(f"\n#{row['id']}  {row['created_at'][:19]}  "
                  f"{row['retailer']}  {row['reason']}")
            print(f"  style: {row['style_code'] or '—'}")
            print(f"  detail: {detail_text[:500]}")
            print(f"  {row['url']}")
        return 0
    finally:
        db.close()


def _print_stored(rows, ro, limit: int) -> None:
    import json as _json
    print("stored (HISTORICAL, not re-checked):")
    for r in rows[:limit]:
        try:
            p = _json.loads(r["payload_json"])
            sn = (p.get("sell_now") or {}).get("profit")
            size = f"{p.get('size_system') or 'EU'} {p['size_label']} " if p.get("size_label") else ""
            label = (f"{(p.get('stockx') or {}).get('title') or p['retail']['name']} {size}@ "
                     f"{p['retail']['retailer']} €{p['retail']['price']:.0f}")
        except Exception:
            sn, label = None, r["key"]
        print(f"  sell-now {('€%.2f' % sn) if sn is not None else 'n/a':>10}  "
              f"{r['last_alerted'][:16]}  {label}")


async def _cmd_watch(args) -> int:
    """Watch both sell-now exits for an owned item; API failure stays UNKNOWN."""
    import json
    from datetime import datetime, timezone
    from .models import StockXProduct
    from .stockx.catalog import _product_from_search_hit
    from .venues import check_sell_now, watch_changed

    cfg = load_config(args.config)
    secrets = Secrets()
    if not secrets.stockx_configured:
        log.error("STOCKX_* credentials missing in .env")
        return 2
    db = Database(cfg.db_file)
    client, resolver, provider = _build_stockx(cfg, secrets, db)
    goat = _build_goat(cfg, secrets, db)
    notifier = _build_notifier(cfg, secrets, args.dry_run)
    name = args.label or args.variant[:8]
    state_key = f"{'preview:' if args.dry_run else ''}watch:v2:{args.variant}"
    raw = db.kv_get(state_key)
    previous = json.loads(raw) if raw else None
    deadline = None
    if args.until:
        parsed = datetime.fromisoformat(args.until)
        if parsed.hour == parsed.minute == parsed.second == 0:
            parsed = parsed.replace(hour=23, minute=59, second=59)
        deadline = parsed.replace(tzinfo=timezone.utc)
    try:
        sx = db.stockx_product_by_id(args.product)
        if sx is None:
            body = await client.get_product(args.product)
            sx = _product_from_search_hit(body) if body else StockXProduct(product_id=args.product)
        variants = await resolver.variants(args.product)
        variant = next((v for v in variants if v.variant_id == args.variant), None)
        if variant is None:
            log.error("variant does not belong to the given product")
            return 2
        while True:
            if deadline and datetime.now(timezone.utc) >= deadline:
                return 0
            checked = await check_sell_now(sx, variant, args.paid, cfg, provider, goat)
            current = checked.state()
            if previous is not None and watch_changed(previous, current, args.move):
                message = f"🔎 SELL-NOW UPDATE — {name}\nPaid €{args.paid:.2f}\n" + checked.describe()
                if not await notifier.send(message):
                    log.warning("watch delivery failed; retaining previous state for retry")
                    await asyncio.sleep(args.every * 60)
                    continue
            else:
                log.info("%s: %s", name, checked.describe().replace("\n", "; "))
            previous = current
            db.kv_set(state_key, json.dumps(current))
            await asyncio.sleep(args.every * 60)
    finally:
        await client.close()
        if goat is not None:
            await goat.close()
        await notifier.close()
        db.close()


async def _cmd_sold(args) -> int:
    """Log a completed sale, and show how far the fee model was off.

    Every other number in this database is a prediction. This is the only
    place a REAL outcome gets recorded, which makes it the only way to find
    out whether the fee model is telling the truth.
    """
    from .models import MarketData
    from .profit import scenarios

    cfg = load_config(args.config)
    db = Database(cfg.db_file)

    predicted = None
    venue = getattr(args, "venue", "stockx")
    if args.bid:
        if venue == "goat":
            from .profit import alias_breakdown
            try:
                sn = alias_breakdown(args.bid, args.paid, cfg.alias, cfg.vat,
                                     getattr(args, "usd_to_eur", None))
            except ValueError as e:
                log.error("%s; supply --usd-to-eur (net rate) or omit --bid", e)
                db.close()
                return 2
        else:
            sn, _ = scenarios(args.paid,
                          MarketData(variant_id=args.variant or "x",
                                     currency="EUR", highest_bid=args.bid),
                          cfg.profit, cfg.vat)
        predicted = sn.payout if sn else None

    row_id = db.record_sale(
        retailer=args.retailer, style_code=args.code, title=args.title,
        size_label=args.size, variant_id=args.variant, paid_eur=args.paid,
        bid_eur=args.bid, payout_eur=args.payout,
        predicted_payout=predicted, note=args.note, venue=venue)

    profit = args.payout - args.paid
    print(f"logged sale #{row_id} on {venue}: {args.title or args.code or '?'}")
    print(f"  paid    €{args.paid:.2f}")
    if args.bid:
        print(f"  sold at €{args.bid:.2f} bid")
    print(f"  payout  €{args.payout:.2f}")
    print(f"  PROFIT  €{profit:+.2f}  ({profit / args.paid * 100:+.0f}%)")
    if predicted is not None:
        gap = args.payout - predicted
        print(f"  model predicted €{predicted:.2f} -> off by €{gap:+.2f}"
              + ("  (model OPTIMISTIC)" if gap < 0 else "  (model conservative)"
                 if gap > 0 else ""))

    sales = [s for s in db.sales() if s["venue"] == venue]
    if len(sales) > 1:
        gaps = [s["payout_eur"] - s["predicted_payout"] for s in sales
                if s["predicted_payout"] is not None]
        if gaps:
            print()
            print(f"  across {len(gaps)} logged sales: model off by "
                  f"€{sum(gaps) / len(gaps):+.2f} on average")
    db.close()
    return 0


async def _cmd_funnel(args) -> int:
    import json

    from .funnel import read, render
    cfg = load_config(args.config)
    report = read(cfg.db_file, cfg)
    print(json.dumps(report, indent=1) if args.json else render(report))
    return 0


async def _cmd_dashboard(args) -> int:
    import asyncio as _asyncio

    from .dashboard import run_dashboard
    cfg = load_config(args.config)
    # blocking server; run it off the event loop so Ctrl+C still lands
    await _asyncio.get_running_loop().run_in_executor(
        None, run_dashboard, cfg, args.host, args.port)
    return 0


async def _cmd_status(args) -> int:
    cfg = load_config(args.config)
    db = Database(cfg.db_file)
    c = db.conn
    n = lambda q: c.execute(q).fetchone()[0]  # noqa: E731
    print(f"db: {cfg.db_file}")
    print(f"retail products tracked : {n('SELECT COUNT(*) FROM retail_products')}")
    print(f"style codes resolved    : {n('SELECT COUNT(*) FROM stockx_products WHERE found=1')}")
    print(f"  negative (no match)   : {n('SELECT COUNT(*) FROM stockx_products WHERE found=0')}")
    print(f"market snapshots        : {n('SELECT COUNT(*) FROM market_snapshots')}")
    print(f"opportunities alerted   : {n('SELECT COUNT(*) FROM opportunities')}")
    print(f"review queue (open)     : {n('SELECT COUNT(*) FROM review_queue WHERE resolved=0')}")
    print(f"API requests last 24h   : {db.api_requests_last_24h()} / "
          f"{cfg.stockx.daily_request_budget}")
    print(f"GOAT products matched   : {n('SELECT COUNT(*) FROM goat_products WHERE found=1')}"
          f" (of {n('SELECT COUNT(*) FROM goat_products')} looked up)")
    budget = cfg.goat.daily_credit_budget
    print(f"Packet credits last 24h : {db.goat_api_credits_last_24h():g} / "
          + (f"{budget:g}" if budget is not None else "unlimited"))
    rows = c.execute("SELECT * FROM scan_log ORDER BY started_at DESC LIMIT 5").fetchall()
    if rows:
        print("recent scans:")
        for r in rows:
            print(f"  {r['started_at'][:19]} {r['retailer']:8} "
                  f"seen={r['products_seen']} cand={r['candidates']} "
                  f"opp={r['opportunities']} alerts={r['alerts_sent']}")
    db.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arb", description=__doc__)
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    from .discount_sweep import command as sweep_command
    sweep = sub.add_parser("sweep", help="one-off discount estimates from shared bid data")
    sweep.add_argument("--retailer", required=True)
    sweep.add_argument("--discount-pct", type=float, required=True, help="percent off displayed prices")
    sweep.add_argument("--refresh", action="store_true", help="fill a bounded batch of missing Packet books")
    sweep.set_defaults(func=sweep_command)

    from .sourcing_worker import command as sourcing_command
    sourcing = sub.add_parser("sourcing", help="reverse sourcing board (local cache by default)")
    sourcing.add_argument("--inputs", help="JSON with watch list, promotions, lots and depth")
    sourcing.add_argument("--pickup", action="store_true", help="check the next batch of physical branches")
    sourcing.add_argument("--refresh", action="store_true", help="refresh a bounded batch of market targets")
    sourcing.add_argument("--discover", type=int, choices=range(1, 101), metavar="N",
                          help="sample up to N products per additional shop")
    sourcing.add_argument("--limit", type=int, default=20, help="console rows")
    sourcing.add_argument("--csv", help="write all targets to CSV")
    dest = sourcing.add_mutually_exclusive_group()
    dest.add_argument("--output", help="write JSON to this file")
    dest.add_argument("--publish", action="store_true", help="update the local dashboard snapshot")
    sourcing.set_defaults(func=sourcing_command)

    p_scan = sub.add_parser("scan", help="scan retailers for opportunities")
    p_scan.add_argument("--once", action="store_true",
                        help="single pass instead of the scheduler loop")
    p_scan.add_argument("--dry-run", action="store_true",
                        help="print alerts to console instead of Telegram")
    p_scan.add_argument("--retailer", default=None)
    p_scan.add_argument("--limit", type=int, default=None,
                        help="max candidates per scan (for testing)")
    p_scan.add_argument("--provider", choices=["official", "fixture"],
                        default="official")
    p_scan.add_argument("--force-fresh", action="store_true",
                        help="ignore the staleness tiers and re-fetch LIVE market "
                             "data for every candidate. --backfill only lifts the "
                             "per-scan caps; cached bids inside their TTL are still "
                             "reused, so a backfill alone re-reads day-old prices")
    p_scan.add_argument("--backfill", action="store_true",
                        help="one-time full-catalog pass: resolve and price "
                             "EVERYTHING now (implies --once; ~1h for Ballzy, "
                             "resumes from cache if interrupted)")
    p_scan.set_defaults(func=_cmd_scan)

    p_auth = sub.add_parser("auth", help="one-time StockX OAuth login "
                                         "(fills STOCKX_REFRESH_TOKEN in .env)")
    p_auth.add_argument("--manual", action="store_true",
                        help="no local listener; paste the callback URL instead")
    p_auth.add_argument("--port", type=int, default=8123,
                        help="localhost callback port (default 8123)")
    p_auth.add_argument("--redirect-uri", default=None,
                        help="override the callback URL — must match the app's "
                             "registered Callback URI exactly (use with --manual "
                             "if it isn't a localhost URL)")
    p_auth.set_defaults(func=_cmd_auth)

    p_self = sub.add_parser("selftest", help="offline pipeline check")
    p_self.set_defaults(func=_cmd_selftest)

    p_res = sub.add_parser("resolve", help="resolve one style code (live)")
    p_res.add_argument("code")
    p_res.add_argument("--market", action="store_true",
                       help="also fetch market data")
    p_res.set_defaults(func=_cmd_resolve)

    p_goat = sub.add_parser(
        "goat", help="match one style code and inspect Alias EU Sell Now bids "
                     "(read-only Packet diagnostic; up to ~2.5 credits)")
    p_goat.add_argument("code")
    p_goat.add_argument("--compare", action="store_true",
                        help="also show StockX bids per size beside GOAT offers")
    p_goat.add_argument("--raw-chars", type=int, default=1500,
                        help="how much of the raw offers body to print")
    p_goat.set_defaults(func=_cmd_goat)

    p_public = sub.add_parser("goat-public", help="read-only public EE/USD Top Offer diagnostic; no alerts")
    p_public.add_argument("product_id", help="exact numeric GOAT product template ID")
    p_public.set_defaults(func=_cmd_goat_public)

    p_status = sub.add_parser("status", help="DB / budget overview")
    p_status.set_defaults(func=_cmd_status)

    p_funnel = sub.add_parser(
        "funnel", help="where listings drop out before an alert (cached data, read-only)")
    p_funnel.add_argument("--json", action="store_true")
    p_funnel.set_defaults(func=_cmd_funnel)

    p_report = sub.add_parser(
        "report", help="what you can buy and flip right now (re-checks live bids)")
    p_report.add_argument("--limit", type=int, default=25)
    p_report.add_argument("--no-verify", action="store_true",
                          help="print stored history without re-checking StockX")
    p_report.set_defaults(func=_cmd_report)

    p_review = sub.add_parser(
        "review", help="inspect conservative match/size review-queue entries")
    p_review.add_argument("--limit", type=int, default=25)
    p_review.add_argument("--reason", default=None)
    p_review.add_argument("--retailer", default=None)
    p_review.add_argument("--resolved", action="store_true",
                          help="show closed rows instead of open rows")
    p_review.add_argument("--resolve", type=int, default=None, metavar="ID",
                          help="mark one manually inspected open row resolved")
    p_review.set_defaults(func=_cmd_review)

    p_watch = sub.add_parser(
        "watch", help="watch StockX and GOAT on ONE variant you already own "
                      "(alerts when it moves, drops below your floor, or vanishes)")
    p_watch.add_argument("--variant", required=True,
                         help="StockX variant id (from an alert payload)")
    p_watch.add_argument("--product", required=True,
                         help="StockX product id the variant belongs to")
    p_watch.add_argument("--paid", type=float, required=True,
                         help="what the pair cost you, landed, in EUR")
    p_watch.add_argument("--label", default="",
                         help="human name for the alerts")
    p_watch.add_argument("--every", type=int, default=20,
                         help="minutes between checks (default 20)")
    p_watch.add_argument("--until", default=None,
                         help="stop after this UTC date, e.g. 2026-08-10")
    p_watch.add_argument("--move", type=float, default=10.0,
                         help="EUR change in net profit worth telling you about")
    p_watch.add_argument("--dry-run", action="store_true",
                         help="print to console instead of Discord")
    p_watch.set_defaults(func=_cmd_watch)

    p_sold = sub.add_parser(
        "sold", help="log a completed sale (real payout vs what the model said)")
    p_sold.add_argument("--paid", type=float, required=True,
                        help="landed cost you actually paid, EUR")
    p_sold.add_argument("--payout", type=float, required=True,
                        help="what the sale venue actually paid you, EUR")
    p_sold.add_argument("--bid", type=float, default=None,
                        help="the bid you sold into, EUR")
    p_sold.add_argument("--venue", choices=("stockx", "goat"), default="stockx")
    p_sold.add_argument("--usd-to-eur", type=float, default=None,
                        help="net USD->EUR rate including conversion costs, for a GOAT prediction")
    p_sold.add_argument("--retailer", default="")
    p_sold.add_argument("--code", default="", help="style code")
    p_sold.add_argument("--title", default="")
    p_sold.add_argument("--size", default="")
    p_sold.add_argument("--variant", default="")
    p_sold.add_argument("--note", default="")
    p_sold.set_defaults(func=_cmd_sold)

    p_dash = sub.add_parser("dashboard", help="live web dashboard (read-only)")
    p_dash.add_argument("--host", default="127.0.0.1")
    p_dash.add_argument("--port", type=int, default=8787)
    p_dash.set_defaults(func=_cmd_dashboard)

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return asyncio.run(args.func(args))
