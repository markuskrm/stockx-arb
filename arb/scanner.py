"""Scan pipeline: scrape -> resolve -> market data -> profit -> filter/rank ->
enrich-confirm -> dedup -> alert -> persist.

The bot only finds and notifies. It never buys, lists, or transacts.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Optional

import httpx

from .config import AppConfig
from .db import Database
from .goat.market import drop_implausible, quote_for_variant, quote_for_retail_size
from .product_codes import brand_consistent, code_for
from .matching import (
    ballzy_adidas_variant,
    region_mismatch,
    size_match_confidence,
    style_code_candidates_from_sku,
    style_ids_match,
)
from .models import (GoatProduct, GoatQuote, GoatSizeQuote, MarketData,
                     Opportunity, Product)
from .notify import Notifier, format_opportunity
from .profit import (goat_breakdown, est_days_to_clear, opportunity_score,
                     scenarios)
from .retail import apply_policy, same_identity, valid_price
from .retailers import create_scraper
from .retailers.base import PoliteFetcher, RetailerScraper
from .stockx.catalog import CatalogResolver
from .stockx.client import AccountNotReady, BudgetExhausted, StockXAPIError
from .stockx.market import MarketDataProvider

if TYPE_CHECKING:
    from .goat.market import GoatMarket

log = logging.getLogger(__name__)


class ScanStats:
    def __init__(self, dry_run: bool = False) -> None:
        self.products_seen = 0
        self.candidates = 0
        self.opportunities = 0
        self.alerts_sent = 0
        self.alerts_previewed = 0
        self.dry_run = dry_run
        self.preview_keys: set[str] = set()
        self.status = "failed"
        self.error: Optional[str] = None


async def run_scan(retailer_name: str, cfg: AppConfig, db: Database,
                   resolver: CatalogResolver, provider: MarketDataProvider,
                   notifier: Notifier, limit: Optional[int] = None,
                   force_fresh_all: bool = False,
                   goat: Optional["GoatMarket"] = None,
                   dry_run: bool = False,
                   scraper: Optional[RetailerScraper] = None) -> ScanStats:
    started_at = datetime.now(timezone.utc).isoformat()
    stats = ScanStats(dry_run)
    last_maintenance = db.kv_get("history_maintained_at")
    now = datetime.now(timezone.utc)
    if not last_maintenance or now - datetime.fromisoformat(last_maintenance) >= timedelta(days=1):
        db.prune_history(cfg.retention.market_history_days, cfg.retention.scan_log_days)
        db.kv_set("history_maintained_at", now.isoformat())
    # so the dashboard can tell "still scanning" from "hasn't run in ages"
    db.kv_set(f"scan_started:{retailer_name}", started_at)
    scraper = scraper or create_scraper(retailer_name, cfg.retailers[retailer_name], db)
    resolver.resolutions_this_scan = 0
    resolver.gtin_lookups_this_scan = 0
    market_calls = 0

    try:
        products = await scraper.scan()
        stats.products_seen = len(products)
        if not products:
            stats.status, stats.error = "empty", "No products parsed from the retailer catalog"
        log.info("%s: %d products scraped", retailer_name, len(products))

        for p in products:
            apply_policy(p, cfg)

        # A retail discount is the single biggest reason something becomes
        # arbitrageable, so it must override the bid-refresh tier: these get
        # live market data this scan, not a day-old snapshot.
        changed: set[tuple[str, str]] = set()
        for product in products:
            flags = db.upsert_retail_product(product)
            if not dry_run:
                db.sync_alert_stock(product)
            if flags["price_dropped"] or flags["is_new"] or flags["restocked"]:
                changed.add((product.retailer, product.url))
        if changed:
            log.info("%s: %d new/discounted/restocked -> forcing fresh bids",
                     retailer_name, len(changed))

        candidates = [p for p in products if _cheap_screen(p, cfg)]
        # The ORDER decides what actually gets priced and how soon: candidates
        # are evaluated one at a time against a 1 req/s API, so position N in
        # this list is roughly N seconds of latency, and market_calls_per_scan
        # cuts the tail off entirely. Rank by what we already KNOW first (the
        # cached verdict from the last evaluation — a shoe that was +EUR 76
        # last week goes before anything unassessed), then by markdown depth
        # (the best prior when nothing is known: the only completed trade was
        # a markdown). A full-price pair with a cached +EUR 76 used to rank
        # dead last behind every sale item and waited 14 minutes for its call.
        candidates.sort(key=lambda p: _prior_rank(p, db, cfg), reverse=True)
        if not limit and candidates:
            # Keep bounded StockX batches fair: the same ranked head must not
            # monopolize every scan while GOAT still examines the entire list.
            key = f"scan_candidate_offset:{retailer_name}"
            offset = int(db.kv_get(key) or 0) % len(candidates)
            step = max(1, min(cfg.stockx.market_calls_per_scan,
                              cfg.stockx.max_new_resolutions_per_scan,
                              cfg.stockx.gtin_lookups_per_scan))
            candidates = candidates[offset:] + candidates[:offset]
            db.kv_set(key, str((offset + min(step, len(candidates))) % len(candidates)))
        if limit:
            candidates = candidates[:limit]
        stats.candidates = len(candidates)
        log.info("%s: %d candidates after cheap screen", retailer_name,
                 len(candidates))

        for product in candidates:
            try:
                opportunities, used_market_call = await _evaluate_product(
                    product, cfg, db, resolver, provider, scraper,
                    allow_market_call=market_calls < cfg.stockx.market_calls_per_scan,
                    force_fresh=(force_fresh_all
                                 or (product.retailer, product.url) in changed),
                    goat=goat, dry_run=dry_run)
            except BudgetExhausted as e:
                stats.status, stats.error = "blocked", str(e)
                log.warning("stopping scan early: %s", e)
                break
            except AccountNotReady as e:
                stats.status, stats.error = "blocked", e.message
                log.error("StockX refuses market data until the account can "
                          "sell: %s — add billing + shipping details on "
                          "stockx.com, then re-run. Stopping this scan.",
                          e.message)
                break
            except StockXAPIError as e:
                stats.status, stats.error = "partial", e.message
                # one product's API failure must never abort the whole retailer
                log.warning("skipping %s — StockX said %s", product.url, e.message)
                continue
            if used_market_call:
                market_calls += 1
            for opp in opportunities:
                stats.opportunities += 1
                await _maybe_alert(opp, scraper, cfg, db, notifier, stats)

        else:
            if stats.status == "failed":
                stats.status = "success"

        fetcher = getattr(scraper, "fetcher", None)
        if isinstance(fetcher, PoliteFetcher) and fetcher.failures:
            stats.status = "partial" if products else "blocked"
            stats.error = "; ".join(fetcher.failures[-3:])

        # Liveness heartbeat: written only when a scan ran to completion.
        # The dashboard judges "up" by this, not by log-file mtime — a
        # scanner failing every scan still writes log lines, so log
        # activity proves nothing about health.
        if stats.status == "success":
            db.kv_set("scanner_heartbeat", datetime.now(timezone.utc).isoformat())
    except Exception as e:
        stats.status, stats.error = "failed", str(e)[:300]
        raise
    finally:
        await scraper.close()
        db.log_scan(retailer_name, started_at, stats.products_seen,
                    stats.candidates, stats.opportunities, stats.alerts_sent)
        db.kv_set(f"scan_finished:{retailer_name}",
                  datetime.now(timezone.utc).isoformat())
        db.kv_set(f"scan_status:{retailer_name}", stats.status)
        db.kv_set(f"scan_error:{retailer_name}", stats.error or "")
    log.info("%s scan done: %d products, %d candidates, %d opportunities, "
             "%d alerts", retailer_name, stats.products_seen, stats.candidates,
             stats.opportunities, stats.alerts_sent)
    return stats


def _discount_rank(p: Product) -> float:
    """How deeply discounted, as a fraction off the pre-markdown price.

    0.0 for anything at full price or where the retailer does not state a
    previous price — those still get scanned, just after the markdowns.
    Retailers that never report `list_price` are unaffected: everything from
    them ranks 0.0 and keeps its existing relative order.
    """
    if not p.on_sale or not p.list_price or p.list_price <= p.price:
        return 0.0
    return (p.list_price - p.price) / p.list_price


def _prior_rank(p: Product, db: Database, cfg: AppConfig
                ) -> tuple[int, float, float]:
    """Sort key: (has a cached near-miss-or-better verdict, that verdict,
    markdown depth). Known-close beats deep-discount-unknown beats
    known-hopeless and full-price-unknown, which share the discount tiebreak.
    Costs two indexed lookups and no API call."""
    sku = code_for(p)
    codes = style_code_candidates_from_sku(sku or "")
    if sku and sku not in codes:
        codes.insert(0, sku)
    prior = db.prior_best_profit(codes)
    close = (prior is not None
             and prior >= cfg.filters.min_profit_eur - cfg.stockx.near_miss_eur)
    return (1 if close else 0, prior if close else 0.0, _discount_rank(p))


def _cheap_screen(p: Product, cfg: AppConfig) -> bool:
    # A barcode is a usable key on its own (electronics have no style code at
    # all), so either identifier is enough to be worth evaluating.
    return (p.in_stock and (p.style_code is not None or p.ean is not None)
            and valid_price(p, cfg))


async def _evaluate_product(product: Product, cfg: AppConfig, db: Database,
                            resolver: CatalogResolver,
                            provider: MarketDataProvider,
                            scraper: Optional[RetailerScraper],
                            allow_market_call: bool,
                            force_fresh: bool = False,
                            goat: Optional["GoatMarket"] = None,
                            dry_run: bool = False
                            ) -> tuple[list[Opportunity], bool]:
    """All profitable size-level opportunities for one retail product."""
    from .regions import can_price
    if not can_price(product, cfg):
        return [], False
    sku = code_for(product)
    candidates = style_code_candidates_from_sku(sku or "")
    if sku and sku not in candidates:
        candidates.insert(0, sku)
    sx_product, confidence = None, 0.0
    try:
        if product.style_code:
            sx_product, confidence = await resolver.resolve(
                candidates or [product.style_code],
                brand=product.brand, name=product.name)
        # Barcode-first fallback for products without a manufacturer code.
        if sx_product is None and product.ean:
            sx_product, confidence = await resolver.resolve_by_gtin(product.ean)
    except (BudgetExhausted, StockXAPIError, httpx.HTTPError):
        if goat is None or not cfg.goat.enabled or not goat.active:
            raise
        log.warning("StockX catalog unavailable for %s; checking GOAT independently", product.url)
    # Barcode-first fallback. Electronics carry no MPN in the StockX title and
    # an empty styleId, so for them the EAN is the ONLY exact key there is.
    if sx_product is None:
        return await _evaluate_goat_only(product, candidates, cfg, db, scraper, goat, dry_run), False
    if confidence < cfg.filters.alert_min_confidence or not brand_consistent(product, sx_product):
        db.add_review(product.retailer, product.url, product.style_code,
                      "low_match_confidence",
                      {"confidence": confidence, "stockx": sx_product.title})
        return await _evaluate_goat_only(product, candidates, cfg, db, scraper, goat, dry_run), False

    # Price-sanity backstop, BEFORE any market-data call is spent on it. A
    # listing far below the manufacturer's retail price is a scraper reading
    # the wrong element (a EUR 10.99 accessory under a EUR 170 Kobe produced 21
    # false alerts on 2026-09-11) or a scam listing — either way not something
    # to price, let alone tell a human to buy. Genuine clearance never gets
    # anywhere near this line.
    floor_pct = cfg.filters.min_price_vs_stockx_retail_pct
    msrp = sx_product.retail_price
    if floor_pct and msrp and product.landed_cost < floor_pct * msrp:
        log.warning("%s: retail EUR %.2f is %.0f%% of StockX MSRP EUR %.2f — "
                    "treating as a parse error, not alerting", product.url,
                    product.landed_cost, 100 * product.landed_cost / msrp, msrp)
        db.add_review(product.retailer, product.url, product.style_code,
                      "implausible_price",
                      {"retail_price": product.landed_cost, "stockx_msrp": msrp,
                       "stockx": sx_product.title})
        return [], False

    try:
        variants = await resolver.variants(sx_product.product_id)
    except (BudgetExhausted, StockXAPIError, httpx.HTTPError):
        if goat is None or not cfg.goat.enabled or not goat.active:
            raise
        variants = []
    if not variants:
        return await _evaluate_goat_only(product, candidates, cfg, db, scraper, goat, dry_run), False

    # market data: cached snapshots first, one API call per product otherwise.
    # How stale is acceptable depends on how close this SKU came last time.
    ttl = 0 if force_fresh else _market_ttl_minutes(db, sx_product.product_id, cfg)
    fresh = {
        v.variant_id: md for v in variants
        if (md := db.get_market_snapshot(v.variant_id, ttl)) is not None
    }
    used_call = False
    stockx_unavailable = False
    if len(fresh) < len(variants):
        if not allow_market_call:
            fresh = {v.variant_id: MarketData(variant_id=v.variant_id) for v in variants}
            stockx_unavailable = True
        else:
            fresh, stockx_unavailable = await _stockx_or_alias_only(
                provider, sx_product, variants, goat, cfg)
            used_call = True

    landed = _screening_cost(product, cfg, sx_product.retail_price)
    floor = cfg.filters.min_profit_eur
    prior = db.get_watch(sx_product.product_id)
    best = _best_upside(landed, fresh.values(), cfg)

    # Every eligible product reaches GOAT, independently of StockX's spread.
    goat_ttl = _goat_ttl_minutes(best, prior["best_profit"] if prior else None,
                                 fresh.values(), landed, cfg)
    if stockx_unavailable and goat_ttl is None:
        goat_ttl = cfg.goat.refresh_minutes_warm
    goat_product, goat_quotes, goat_live = await _goat_offers(
        goat, sx_product, variants, fresh, candidates, goat_ttl, cfg, retail_product=product)
    goat_best = _goat_best(landed, _stocked_goat_quotes(product, variants, goat_quotes, goat_product), cfg, for_refresh=True)

    # remember how close this got (on either venue), so the next re-check is
    # scheduled sensibly
    combined = max(best, goat_best)
    # A deferred stock check has no new market evidence. Preserve the last
    # real quote as a scheduling hint without extending its expiry.
    if not stockx_unavailable or goat_live:
        db.put_watch(sx_product.product_id,
                     None if combined == float("-inf") else combined,
                     product.retailer, product.url,
                     min((m.fetched_at.isoformat() for m in fresh.values()), default=None))

    # An alert must never rest on a stale bid. If cached data says this looks
    # profitable, confirm against live market data before going any further —
    # a bid from yesterday is a suggestion, not something to spend money on.
    # That holds for the StockX numbers shown beside a GOAT-led opportunity
    # too, and for the GOAT offer itself when it is what clears the floor.
    if combined >= floor and not used_call and allow_market_call:
        fresh, _ = await _stockx_or_alias_only(provider, sx_product, variants, goat, cfg)
        used_call = True
        best = _best_upside(landed, fresh.values(), cfg)
    elif combined >= floor and not used_call:
        fresh = {v.variant_id: MarketData(variant_id=v.variant_id) for v in variants}
        best = float('-inf')
    if goat_best >= floor and not goat_live:
        goat_product, goat_quotes, goat_live = await _goat_offers(
            goat, sx_product, variants, fresh, candidates, 0, cfg)
        goat_best = _goat_best(landed, _stocked_goat_quotes(product, variants, goat_quotes, goat_product), cfg)
    if max(best, goat_best) != combined:
        combined = max(best, goat_best)
        db.put_watch(sx_product.product_id,
                     None if combined == float("-inf") else combined,
                     product.retailer, product.url,
                     min((m.fetched_at.isoformat() for m in fresh.values()), default=None))

    # any size worth a closer look at all? (product-level, before per-size work)
    if combined < floor:
        return [], used_call

    # product-page confirmation BEFORE size matching: the grid only has EU
    # labels; the page yields per-size stock + the retailer's own US sizes
    if not product.price_verified and scraper is not None:
        confirmed = await scraper.enrich(product)
        if confirmed is None:
            log.info("could not confirm %s — skipping", product.url)
            return [], used_call
        # enrich() builds a NEW Product from the page, so the landed-cost
        # policy stamped in run_scan (your discounts, promos, forwarding costs)
        # would be silently dropped here — carrying it across is what keeps a
        # configured discount from quietly doing nothing.
        confirmed.discount_pct = product.discount_pct
        confirmed.sale_discount_pct = product.sale_discount_pct
        confirmed.extra_cost_eur = product.extra_cost_eur
        confirmed.buy_note = product.buy_note
        if not same_identity(product, confirmed):
            db.add_review(product.retailer, product.url, product.style_code,
                          "confirmed_identity_changed", {"confirmed": confirmed.style_code})
            return [], used_call
        product = confirmed
        if not product.price_verified or not valid_price(product, cfg, sx_product.retail_price):
            db.add_review(product.retailer, product.url, product.style_code,
                          "confirmed_price_invalid", {"price": product.price,
                          "currency": product.currency})
            return [], used_call
        db.upsert_retail_product(confirmed)
        if not dry_run:
            db.sync_alert_stock(confirmed)
        if not product.in_stock:
            return [], used_call
        confirmed_cost = _screening_cost(product, cfg, sx_product.retail_price)
        if max(_best_upside(confirmed_cost, fresh.values(), cfg),
               _goat_best(confirmed_cost, goat_quotes, cfg, for_refresh=True)) < floor:
            return [], used_call

    # SIZELESS products (Lego, trading cards, electronics, watches): StockX
    # returns exactly one variant carrying no size value. There is no size to
    # match, so the size loop below would iterate zero times and the product
    # could never alert. Emit one product-level opportunity instead.
    if _is_sizeless(variants):
        variant = variants[0]
        market = fresh.get(variant.variant_id)
        if market is None:
            return [], used_call
        # Barcode cross-check. The code came from the TITLE for these products,
        # which is weaker evidence than a styleId, so where the retailer
        # publishes an EAN we make it agree. A wrong barcode does not resolve to
        # nothing — probed 2026-07-29, a mistyped Lego EAN resolved cleanly to a
        # different real set — so disagreement has to block.
        if product.ean:
            gv = await resolver.resolve_gtin(product.ean)
            if gv is not None and gv.product_id != sx_product.product_id:
                log.warning("GTIN %s says %s but code %s resolved to %s — "
                            "not alerting", product.ean, gv.product_id[:8],
                            product.style_code, sx_product.product_id[:8])
                db.add_review(product.retailer, product.url, product.style_code,
                              "gtin_product_mismatch",
                              {"ean": product.ean,
                               "gtin_product": gv.product_id,
                               "code_product": sx_product.product_id})
                return [], used_call

        blocker = region_mismatch(sx_product.title, product.name)
        if blocker:
            # e.g. StockX sells the "(US Plug)" variant; a EU-plug unit bought
            # here is a DIFFERENT product and would fail authentication. The
            # titles look near-identical, so this must be refused, not guessed.
            log.info("region marker %r unconfirmed for %s — not alerting",
                     blocker, product.url)
            db.add_review(product.retailer, product.url, product.style_code,
                          "region_marker_unconfirmed",
                          {"stockx_title": sx_product.title,
                           "retail_name": product.name, "marker": blocker})
            return [], used_call
        opp = _build_opportunity(product, None, None, sx_product, variant,
                                 market, confidence, cfg)
        if opp is None:
            return [], used_call
        opp.size_match_method = "sizeless (single variant)"
        return [opp], used_call

    sizes = product.sizes
    if product.size_stock_unverified and not sizes:
        # retailer exposes no size data at all (e.g. Footshop): consider every
        # StockX variant of the matched product; the alert is product-level
        # and clearly labeled, so this synthesizes candidates, not stock claims
        from .models import RetailSize
        sizes = [RetailSize(label=v.conversions.get("eu") or (v.size or "?"),
                            system="EU" if "eu" in v.conversions else "US",
                            us_size=v.size, in_stock=None)
                 for v in variants if v.size]

    direct_sizes = []
    matched_sizes = []
    refresh_goat = False
    by_id = {v.variant_id: v for v in variants}
    for size in sizes:
        if size.in_stock is False:      # None = unknown -> still a candidate,
            continue                    # the alert labels it unverified

        # Barcode first: a GTIN names exactly one product in exactly one size,
        # so there is nothing left to infer. It also cross-checks the style-code
        # match — a barcode pointing at a different product means we got the
        # shoe wrong, which is the one error that must never reach an alert.
        variant, size_conf, method = None, 0.0, "size chart"
        if size.ean:
            gv = await resolver.resolve_gtin(size.ean)
            if gv is not None:
                if gv.product_id == sx_product.product_id:
                    variant = by_id.get(gv.variant_id, gv)
                    size_conf, method = 1.0, "barcode"
                else:
                    log.warning("GTIN %s says %s but style code %s resolved to "
                                "%s — not alerting", size.ean, gv.product_id[:8],
                                product.style_code, sx_product.product_id[:8])
                    db.add_review(product.retailer, product.url,
                                  product.style_code, "gtin_product_mismatch",
                                  {"ean": size.ean, "size": size.label,
                                   "gtin_product": gv.product_id,
                                   "style_code_product": sx_product.product_id})
                    continue

        if variant is None:
            variant, size_conf = _match_retail_size(size, variants)
        if variant is None and goat_product and not goat_product.size_map:
            q = _unmapped_alias_size(product, size, variants, goat_product, goat_quotes)
            priced = product.for_size(size)
            if q and valid_price(priced, cfg, sx_product.retail_price):
                direct_sizes.append((size, priced))
                estimate = _goat_refresh_estimate(q, priced.landed_cost, cfg)
                if estimate and estimate.profit >= floor:
                    refresh_goat = True
        if variant is None or size_conf < 1.0:
            if variant is not None and 0 < size_conf < 1.0:
                db.add_review(product.retailer, product.url, product.style_code,
                              "size_mapping_conflict",
                              {"retail_size": size.label, "us": size.us_size,
                               "variant": variant.variant_id})
            continue
        market = fresh.get(variant.variant_id)
        if market is None:
            continue
        priced = product.for_size(size)
        matched_sizes.append((size, variant, market, priced, method))
        # A current stocked-size StockX purchase also needs a current GOAT
        # comparison, even when the cached GOAT book was empty. Wait until all
        # exact sizes are checked, then refresh the product once and rebuild
        # every size against the same response (including earlier sizes).
        q = goat_quotes.get(variant.variant_id)
        g = _goat_refresh_estimate(q, priced.landed_cost, cfg) if q else None
        if g is not None and g.profit >= floor:
            refresh_goat = True
        if (size.in_stock is True and product.price_verified and product.in_stock
                and not product.size_stock_unverified):
            sx_opp = _build_opportunity(priced, size.label,
                size.us_size or variant.size or "?", sx_product, variant,
                market, confidence, cfg)
            if sx_opp is not None and sx_opp.sell_now is not None \
                    and sx_opp.sell_now.profit > 0 and sx_opp.sell_now.profit >= floor:
                refresh_goat = True

    if refresh_goat and not goat_live:
        goat_product, goat_quotes, goat_live = await _goat_offers(
            goat, sx_product, variants, fresh, candidates, 0, cfg)
    opportunities = []
    if goat_live and goat_product and not goat_product.size_map:
        for size, priced in direct_sizes:
            q = _unmapped_alias_size(product, size, variants, goat_product, goat_quotes)
            if q and (opp := _alias_opportunity(priced, size, goat_product, q, cfg)):
                opportunities.append(opp)
    for size, variant, market, priced, method in matched_sizes:
        opp = _build_opportunity(priced, size.label,
                                 size.us_size or variant.size or "?",
                                 sx_product, variant, market, confidence, cfg,
                                 goat_product,
                                 goat_quotes.get(variant.variant_id))
        if opp is not None:
            opp.size_match_method = method
            opp.size_system = (size.system or "EU").strip().upper()
            opportunities.append(opp)

    if product.size_stock_unverified and opportunities:
        # per-size stock is unknowable at this retailer: emit ONE clearly
        # labeled product-level opportunity (the best size) instead of a
        # spray of per-size alerts we can't stand behind
        best = max(opportunities, key=lambda o: o.score)
        best.key_override = (f"{product.retailer}|{best.stockx.product_id}"
                             f"|unverified")
        opportunities = [best]
    return opportunities, used_call


def _screening_cost(product: Product, cfg: AppConfig, msrp) -> float:
    """Cheap purchasable sizes must reach exact per-size pricing below."""
    costs = [product.landed_cost]
    for size in product.sizes:
        priced = product.for_size(size)
        if size.in_stock is not False and valid_price(priced, cfg, msrp):
            costs.append(priced.landed_cost)
    return min(costs)


async def _evaluate_goat_only(product, codes, cfg, db, scraper, goat, dry_run=False):
    try:
        return await _evaluate_goat_only_impl(product, codes, cfg, db, scraper, goat, dry_run)
    except Exception:
        log.exception("GOAT-only evaluation failed for %s; continuing scan", product.url)
        return []


async def _evaluate_goat_only_impl(product, codes, cfg, db, scraper, goat, dry_run=False):
    """Independent GOAT catalog/prices path; never fabricate a StockX identity."""
    if (goat is None or not cfg.goat.enabled or not cfg.alias.enabled
            or not goat.active or not codes):
        return []
    gp = await goat.resolve(None, codes)
    if (gp is None or not any(style_ids_match(code, gp.sku, gp.name) for code in codes)
            or not brand_consistent(product, gp)):
        return []
    gp = await goat.prepare_product(gp, product)
    if gp is None:
        return []
    quotes, live = await goat.quotes(gp, _goat_quote_ttl(goat, gp, product, cfg))
    if quotes is None:
        return []
    cost = _screening_cost(product, cfg, None)
    eligible_quotes = {q.size: q for size in product.sizes if size.in_stock is True
                       if (q := quote_for_retail_size(size, quotes, gp)) is not None}
    if not eligible_quotes and not product.price_verified and scraper is not None:
        # A category tile can have EU labels only. A promising bid justifies a
        # product-page lookup, never an inferred conversion or an alert.
        eligible_quotes = {q.size: q for q in quotes}
    best = _goat_best(cost, eligible_quotes, cfg, for_refresh=True)
    if best <= 0 or best < cfg.filters.min_profit_eur:
        if quotes and not eligible_quotes:
            db.add_review(product.retailer, product.url, product.style_code,
                          'goat_size_not_confirmed', {'goat_product_id': gp.product_id})
        return []
    if not product.price_verified:
        if scraper is None:
            return []
        confirmed = await scraper.enrich(product)
        if confirmed is None or not same_identity(product, confirmed):
            return []
        for field in ('discount_pct', 'sale_discount_pct', 'extra_cost_eur', 'buy_note'):
            setattr(confirmed, field, getattr(product, field))
        product = confirmed
    if not product.price_verified or not product.in_stock or not valid_price(product, cfg):
        return []
    if not any(s.in_stock is True and quote_for_retail_size(s, quotes, gp) for s in product.sizes):
        db.add_review(product.retailer, product.url, product.style_code,
                      'goat_size_not_confirmed', {'goat_product_id': gp.product_id})
        return []
    if not live:
        quotes, live = await goat.quotes(gp, 0)
    if not live or quotes is None:
        return []
    quotes = drop_implausible(quotes, product.landed_cost, cfg.goat.max_offer_vs_reference,
                             gp.slug or gp.product_id)
    opportunities = []
    for size in product.sizes:
        if size.in_stock is not True:
            continue
        q = quote_for_retail_size(size, quotes, gp)
        priced = product.for_size(size)
        if q is None or not valid_price(priced, cfg):
            continue
        result = goat_breakdown(q, priced.landed_cost, cfg.alias, cfg.vat)
        if result is None or result.profit <= 0 or result.profit < cfg.filters.min_profit_eur:
            continue
        quote = GoatQuote(product=gp, quote=q, sell_now=result)
        if quote.sell_now is None:
            continue
        opportunities.append(Opportunity(retail=priced, size_label=size.label,
            size_system=size.system.upper(), us_size=(size.label if gp.size_map else q.size), goat=quote,
            match_confidence=1.0, size_match_method=('retailer size / explicit Alias metadata' if gp.size_map
                else 'retailer US size / exact GOAT SKU'),
            score=result.profit))
    db.upsert_retail_product(product)
    if not dry_run:
        db.sync_alert_stock(product)
    if not opportunities and quotes:
        db.add_review(product.retailer, product.url, product.style_code,
                      'goat_size_not_confirmed', {'goat_product_id': gp.product_id})
    return opportunities


def _alias_opportunity(priced, size, gp, q, cfg):
    result = goat_breakdown(q, priced.landed_cost, cfg.alias, cfg.vat)
    if result is None or result.profit <= 0 or result.profit < cfg.filters.min_profit_eur:
        return None
    quote = GoatQuote(product=gp, quote=q, sell_now=result)
    if quote.sell_now is None:
        return None
    return Opportunity(retail=priced, size_label=size.label,
        size_system=size.system.upper(), us_size=q.size, goat=quote,
        match_confidence=1.0, size_match_method='retailer US size / exact GOAT SKU',
        score=result.profit)


async def _stockx_or_alias_only(provider, sx_product, variants, goat, cfg):
    try:
        data = await provider.get_market_data(sx_product.product_id)
        return {v.variant_id: (data[v.variant_id] if v.variant_id in data
                              and data[v.variant_id].currency == 'EUR'
                              else MarketData(variant_id=v.variant_id)) for v in variants}, False
    except (BudgetExhausted, StockXAPIError, httpx.HTTPError):
        if goat is None or not cfg.goat.enabled or not goat.active:
            raise
        log.warning("StockX market unavailable for %s; checking Alias independently", sx_product.product_id)
        # Preserve exact cached catalog/size identities, never an invented bid.
        return {v.variant_id: MarketData(variant_id=v.variant_id) for v in variants}, True


def _gate_profit(sell_now, list_ask, cfg: AppConfig,
                 goat_sell_now=None) -> float:
    """The profit figure the min_profit filter judges. With require_live_bid
    (default) that is the best sell-now payout — StockX's highest bid or a
    live GOAT offer, whichever nets more. No live bid on either venue means
    no opportunity, however juicy the ask spread looks."""
    if cfg.filters.require_live_bid:
        bids = [b.profit for b in (sell_now, goat_sell_now) if b]
        return max(bids) if bids else float("-inf")
    profits = [b.profit for b in (sell_now, list_ask, goat_sell_now) if b]
    return max(profits) if profits else float("-inf")


def _opp_gate(opp: Opportunity, cfg: AppConfig) -> float:
    return _gate_profit(opp.sell_now, opp.list_ask, cfg, opp.goat_sell_now)


def _goat_ttl_minutes(best: float, prior_best: Optional[float], markets,
                      landed: float, cfg: AppConfig) -> int:
    """StockX may affect refresh cadence, never GOAT eligibility."""
    k = cfg.goat
    floor = cfg.filters.min_profit_eur
    top = max(best, prior_best if prior_best is not None else float("-inf"))
    gap = floor - top
    if gap <= 0:
        return k.refresh_minutes_hot
    if gap <= k.check_within_eur:
        return k.refresh_minutes_warm
    return k.refresh_minutes_cold


def _unmapped_alias_size(product, size, variants, gp, quotes):
    if (gp is None or not product.style_code or not style_ids_match(code_for(product), gp.sku, gp.name)
            or size.in_stock is not True or size.ean or product.size_stock_unverified):
        return None
    if size.system.upper() == "EU" and _match_variant(None, size.label, variants)[0]:
        return None  # The retailer's US label contradicts a published EU conversion.
    return quote_for_retail_size(size, (q for k, q in quotes.items() if k.startswith("alias-only:")), gp)


def _stocked_goat_quotes(product, variants, quotes, gp=None):
    """An expensive bid on an unavailable size must not force live refreshes."""
    ids = set()
    for size in product.sizes:
        if size.in_stock is not True:
            continue
        variant, confidence = _match_retail_size(size, variants)
        if variant is not None and confidence == 1:
            ids.add(variant.variant_id)
        elif variant is None and (q := _unmapped_alias_size(product, size, variants, gp, quotes)):
            ids.add("alias-only:" + q.size)
    return {key: quote for key, quote in quotes.items() if key in ids}


def _goat_quote_ttl(goat, gp, product, cfg, variants=None):
    """Schedule GOAT from its own stocked-size spread, independent of StockX."""
    from .goat.market import packet_snapshot_key
    from .profit import goat_estimate
    historical = goat.db.get_goat_snapshot(packet_snapshot_key(gp.product_id), 365*24*60)
    if historical is None:
        return cfg.goat.refresh_minutes_cold
    if not historical and not getattr(goat, 'new_listing', False):
        return goat.db.empty_book_minutes(packet_snapshot_key(gp.product_id), cfg.goat.refresh_minutes_nobid)
    best = float('-inf')
    for size in product.sizes:
        if size.in_stock is not True:
            continue
        if variants is None:
            quote = quote_for_retail_size(size, historical, gp)
        else:
            variant, confidence = _match_retail_size(size, variants)
            quote = quote_for_variant(variant, historical, gp.gender, gp.size_map) if variant and confidence == 1 else None
        if quote is not None and quote.validated_sell_now_source:
            estimate = goat_estimate(quote, product.for_size(size).landed_cost, cfg.alias, cfg.vat)
            if estimate is not None:
                best = max(best, estimate.profit)
    if best == float('-inf'):
        return cfg.goat.refresh_minutes_nobid
    if best >= cfg.filters.min_profit_eur:
        return cfg.goat.refresh_minutes_hot
    if cfg.filters.min_profit_eur-best <= cfg.goat.check_within_eur:
        return cfg.goat.refresh_minutes_warm
    return cfg.goat.refresh_minutes_cold


def _best_list_ask(retail_price: float, markets, cfg: AppConfig) -> float:
    best = float("-inf")
    for market in markets:
        _, list_ask = scenarios(retail_price, market, cfg.profit, cfg.vat)
        if list_ask is not None:
            best = max(best, list_ask.profit)
    return best


async def _goat_offers(goat: Optional["GoatMarket"], sx_product, variants,
                       fresh: dict[str, MarketData], codes: list[str],
                       ttl: Optional[int], cfg: AppConfig, retail_product=None
                       ) -> tuple[Optional[GoatProduct], dict[str, GoatSizeQuote], bool]:
    """(GOAT product, {StockX variant_id: GOAT quote with an offer}, live).

    Only sizes with an EXACT GOAT counterpart and a sane offer are returned;
    everything else simply has no GOAT price. Never raises: GOAT trouble
    leaves the StockX side of the evaluation untouched."""
    if (goat is None or ttl is None or not cfg.goat.enabled or not cfg.alias.enabled or not goat.active):
        return None, {}, False
    try:
        gp = await goat.resolve(sx_product, codes)
        if (gp is None or not any(style_ids_match(code, gp.sku, gp.name) for code in codes)
                or (retail_product is not None and not brand_consistent(retail_product, gp))):
            if gp is not None:
                goat.last_error = 'GOAT product SKU does not match the retailer SKU; offers UNKNOWN'
            return None, {}, False
        if retail_product is not None:
            gp = await goat.prepare_product(gp, retail_product)
            if gp is None:
                return None, {}, False
        else:
            # Owned-position checks have real variant identities but no shop
            # Product. This context requests metadata, never creates stock facts.
            from types import SimpleNamespace
            from .models import RetailSize
            from .goat.sizes import label_key
            apparel = (sx_product.product_type or '').lower() in {'apparel', 'clothing', 'streetwear', 'accessories', 'bags'}
            labels = [v.size for v in variants if label_key(v.size, numeric=apparel)]
            if apparel and len(variants) == 1 and not variants[0].size:
                labels = ['MISC']
            if labels:
                context = SimpleNamespace(style_code=next(code for code in codes
                    if style_ids_match(code, gp.sku, gp.name)),
                    sizes=[RetailSize(label=label, system='letter', in_stock=True) for label in labels])
                gp = await goat.prepare_product(gp, context)
                if gp is None:
                    return None, {}, False
        if ttl > 0 and retail_product is not None:
            ttl = _goat_quote_ttl(goat, gp, retail_product, cfg, variants)
        quotes, live = await goat.quotes(gp, ttl)
    except Exception as e:
        goat.last_error = str(e)
        log.exception("GOAT lookup failed for %s — continuing StockX-only",
                      sx_product.product_id)
        return None, {}, False
    if not quotes:
        return gp, {}, live
    reference = max([sx_product.retail_price or 0.0]
                    + [m.lowest_ask or 0.0 for m in fresh.values()]
                    + [m.highest_bid or 0.0 for m in fresh.values()])
    quotes = drop_implausible(quotes, reference,
                              cfg.goat.max_offer_vs_reference,
                              gp.slug or gp.product_id)
    by_variant = {}
    for v in variants:
        q = quote_for_variant(v, quotes, gp.gender, gp.size_map)
        if q is not None and q.highest_offer:
            by_variant[v.variant_id] = q
    linked = {q.size for q in by_variant.values()}
    for q in quotes:
        if q.highest_offer and q.size not in linked:
            by_variant["alias-only:" + q.size] = q
    return gp, by_variant, live


def _goat_refresh_estimate(quote, paid: float, cfg: AppConfig):
    """Expired validated bids can trigger a refresh, never qualify a purchase."""
    from .profit import goat_estimate
    if quote.validated_sell_now_source:
        return goat_estimate(quote, paid, cfg.alias, cfg.vat)
    return None


def _goat_best(retail_price: float, quotes: dict[str, GoatSizeQuote],
               cfg: AppConfig, for_refresh: bool = False) -> float:
    """Best profit selling into any size's GOAT offer, via Alias fees."""
    best = float("-inf")
    for q in quotes.values():
        if q.highest_offer:
            result = (_goat_refresh_estimate(q, retail_price, cfg) if for_refresh
                      else goat_breakdown(q, retail_price, cfg.alias, cfg.vat))
            if result is not None:
                best = max(best, result.profit)
    return best


def _best_upside(retail_price: float, markets, cfg: AppConfig) -> float:
    """Best profit any variant could yield at this retail price. Returned as a
    number (not a bool) so we can remember HOW CLOSE a near-miss came and
    re-check the close ones more often than the hopeless ones."""
    best = float("-inf")
    for market in markets:
        sell_now, list_ask = scenarios(retail_price, market, cfg.profit, cfg.vat)
        best = max(best, _gate_profit(sell_now, list_ask, cfg))
    return best


def _any_upside(retail_price: float, markets, cfg: AppConfig) -> bool:
    return _best_upside(retail_price, markets, cfg) >= cfg.filters.min_profit_eur


def _market_ttl_minutes(db: Database, product_id: str, cfg: AppConfig) -> int:
    """How stale may this product's bids be before we spend a call refreshing?

    One market-data call covers a whole product, so the daily budget decides how
    often each SKU can be looked at. Refreshing everything at the same rate
    would spend most of it on shoes whose bid is a fraction of retail. Instead
    the gap to profitability sets the cadence."""
    watch = db.get_watch(product_id)
    if watch is None:
        return cfg.stockx.refresh_minutes_hot        # never assessed: look now
    if watch["best_profit"] is None:
        # Assessed, and no variant had a live bid at all. Under
        # require_live_bid these can never alert, so treating NULL as "hot"
        # spent half the daily budget refreshing bid-less shoes 32x/day.
        # They get their own (slower) cadence when configured, so the cold
        # tier can tighten for shoes that DO have a bid without doubling the
        # spend on the 46% that have none.
        return (cfg.stockx.refresh_minutes_nobid
                or cfg.stockx.refresh_minutes_cold)
    gap = cfg.filters.min_profit_eur - watch["best_profit"]
    if (cfg.inventory.enabled and gap <= cfg.inventory.near_profit_eur and db.api_requests_last_24h()
            < cfg.stockx.daily_request_budget * cfg.stockx.watch_budget_ceiling_pct):
        return min(cfg.inventory.near_refresh_minutes, cfg.stockx.refresh_minutes_hot)
    if gap <= 0:
        return cfg.stockx.refresh_minutes_hot        # currently profitable
    if gap <= cfg.stockx.near_miss_eur:
        return cfg.stockx.refresh_minutes_warm       # a bid move could flip it
    return cfg.stockx.refresh_minutes_cold           # far away; check daily


def _is_sizeless(variants) -> bool:
    """True when StockX carries this product in exactly one variant that has no
    size value. Deliberately strict: a single-variant SNEAKER (a one-size-left
    listing would not look like this, but a data glitch could) still has a size
    string, so it keeps going down the size-matching path."""
    return len(variants) == 1 and not (variants[0].size or "").strip()


def _match_variant(us_size: Optional[str], eu_label: Optional[str], variants):
    """Best (variant, confidence) for a retail size row. Never guesses:
    an EU-only match that fits MORE than one variant of the product is
    ambiguous and gets downgraded to review-queue confidence."""
    full_matches = []
    best, best_conf = None, 0.0
    for v in variants:
        conf = size_match_confidence(
            us_size, eu_label, v.size,
            v.conversions.get("eu") or v.conversions.get("eu w")
            or v.conversions.get("eu m"))
        if conf >= 1.0:
            full_matches.append(v)
        if conf > best_conf:
            best, best_conf = v, conf
    if len(full_matches) > 1:
        return full_matches[0], 0.5
    return best, best_conf


def _match_retail_size(size, variants):
    """Map a normalized RetailSize without confusing its sizing system.

    SNS and Teamsport publish US labels. Passing their display label into the
    EU slot as well made a correct US match contradict StockX's EU conversion,
    downgrading every result to review-only confidence 0.5. Letter sizes use
    StockX's primary variant label; UK/unknown labels require an explicit,
    retailer-provided US conversion rather than a guess.
    """
    system = (size.system or "").strip().upper()
    if size.uk_size:
        return ballzy_adidas_variant(size, variants)
    retail_us = size.us_size
    retail_eu = size.label if system == "EU" else None
    if system in {"US", "LETTER"}:
        retail_us = retail_us or size.label
    return _match_variant(retail_us, retail_eu, variants)


def _build_opportunity(product: Product, size_label: Optional[str],
                       us_size: Optional[str],
                       sx_product, variant, market: MarketData,
                       confidence: float, cfg: AppConfig,
                       goat_product: Optional[GoatProduct] = None,
                       goat_quote: Optional[GoatSizeQuote] = None
                       ) -> Optional[Opportunity]:
    # profit is judged on LANDED cost (price + any reshipping/forwarding)
    if not valid_price(product, cfg, sx_product.retail_price) or market.currency != "EUR":
        return None
    landed = product.landed_cost
    sell_now, list_ask = scenarios(landed, market, cfg.profit, cfg.vat)
    goat = None
    if cfg.goat.enabled and cfg.alias.enabled and goat_product is not None and goat_quote is not None \
            and goat_quote.highest_offer:
        result = goat_breakdown(goat_quote, landed, cfg.alias, cfg.vat)
        if result is not None:
            candidate = GoatQuote(product=goat_product, quote=goat_quote, sell_now=result)
            goat = candidate if candidate.sell_now is not None else None
    if sell_now is None and list_ask is None and goat is None:
        return None        # null market data: logged by provider, skip cleanly

    gate = _gate_profit(sell_now, list_ask, cfg, goat.sell_now if goat else None)
    if gate <= 0 or gate < cfg.filters.min_profit_eur:
        return None

    goat_qualifies = (goat is not None and goat.sell_now.profit > 0
                      and goat.sell_now.profit >= cfg.filters.min_profit_eur)
    if not goat_qualifies and not _liquidity_ok(market, cfg):
        return None

    opp = Opportunity(
        retail=product, size_label=size_label, us_size=us_size,
        stockx=sx_product, variant=variant, market=market,
        sell_now=sell_now, list_ask=list_ask, goat=goat,
        est_days_to_clear=est_days_to_clear(market),
        match_confidence=confidence,
    )
    # score on the SAME profit the gate judged — not best_profit, which under
    # require_live_bid is usually the untakeable list-ask figure (audit 0.2)
    viable = any(b is not None and b.profit > 0
                 for b in (sell_now, goat.sell_now if goat else None))
    opp.score = opportunity_score(gate, viable, market, other_bid=goat is not None)
    return opp


def _liquidity_ok(market: MarketData, cfg: AppConfig) -> bool:
    """Apply liquidity floors where the provider supplies the numbers.
    Unknown (None) fields only fail the check under strict_liquidity."""
    f = cfg.filters
    checks = [(market.num_bids, f.min_bids), (market.sales_72h, f.min_sales_72h)]
    for value, floor in checks:
        if value is None:
            if f.strict_liquidity and floor > 0:
                return False
        elif value < floor:
            return False
    return True


def _attach_preferred_source(opp: Opportunity, cfg: AppConfig, db: Database) -> None:
    """If a preferred sibling storefront also carries this shoe, say so on the
    alert. Never suppresses the alert: the sibling frequently lacks the exact
    size, and a missed opportunity is worse than an extra line of text."""
    rc = cfg.retailers.get(opp.retail.retailer)
    if not rc or not rc.prefer_retailer or not opp.retail.style_code:
        return
    alt = db.find_by_style_code(rc.prefer_retailer, opp.retail.style_code)
    if not alt or not alt["in_stock"]:
        return
    try:
        sizes = json.loads(alt["sizes_json"] or "[]")
    except json.JSONDecodeError:
        sizes = []
    in_stock = [s["label"] for s in sizes if s.get("in_stock")]
    if opp.sizeless:
        has = "in stock"          # no sizes to compare on either side
    elif in_stock:
        has = ("HAS EU " + opp.size_label if opp.size_label in in_stock
               else f"sizes: {', '.join(in_stock[:8])}")
    else:
        has = "size availability unknown — check"
    saving = ""
    if opp.retail.extra_cost_eur:
        saving = f", saves €{opp.retail.extra_cost_eur:.0f} reshipping"
    opp.prefer_note = (f"BUY HERE FIRST → {rc.prefer_retailer} "
                       f"€{alt['price']:.2f} ({has}{saving}): {alt['url']}")


async def _maybe_alert(opp: Opportunity, scraper: RetailerScraper, cfg: AppConfig,
                       db: Database, notifier: Notifier, stats: ScanStats) -> None:
    from .regions import can_price
    if not can_price(opp.retail, cfg):
        return
    # Retailer and watch tasks can discover the same opportunity together.
    # Hold the per-key lock across delivery so both cannot pass dedup first.
    async with db.alert_lock(opp.key):
        await _deliver_alert(opp, scraper, cfg, db, notifier, stats)


async def _deliver_alert(opp: Opportunity, scraper: RetailerScraper, cfg: AppConfig,
                         db: Database, notifier: Notifier, stats: ScanStats) -> None:
    _attach_preferred_source(opp, cfg, db)
    if opp.stockx is None:
        # GOAT-only candidates are confirmed by their dedicated evaluator above.
        # Delivery still checks expiry, profitability and dedup below.
        if not opp.retail.price_verified or opp.goat_sell_now is None:
            return
    # confirm against the product page before telling the human to run for it
    if not opp.retail.price_verified:
        confirmed = await scraper.enrich(opp.retail)
        if confirmed is None:
            log.info("could not confirm %s on product page — not alerting",
                     opp.retail.url)
            return
        if not same_identity(opp.retail, confirmed) or not confirmed.price_verified:
            return
        confirmed.discount_pct = opp.retail.discount_pct
        confirmed.sale_discount_pct = opp.retail.sale_discount_pct
        confirmed.extra_cost_eur = opp.retail.extra_cost_eur
        confirmed.buy_note = opp.retail.buy_note
        size_row = next((s for s in confirmed.sizes
                         if s.label == opp.size_label), None)
        # A sizeless product has no size rows to consult, so their absence says
        # nothing — product-level stock is the whole answer. Otherwise: when
        # per-size stock is unknowable (size_stock_unverified), a missing or
        # None row is not evidence the size is gone either.
        size_gone = (not opp.sizeless
                     and not confirmed.size_stock_unverified
                     and (size_row is None or size_row.in_stock is False))
        if not confirmed.in_stock or size_gone:
            log.info("size %s of %s gone on product page — not alerting",
                     opp.size_label, opp.retail.url)
            if not stats.dry_run:
                db.mark_out_of_stock(opp.key)
            return
        if size_row is not None:
            confirmed = confirmed.for_size(size_row)
        rebuilt = _build_opportunity(
                confirmed, opp.size_label, opp.us_size, opp.stockx, opp.variant,
                opp.market, opp.match_confidence, cfg,
                opp.goat.product if opp.goat else None,
                opp.goat.quote if opp.goat else None)
        if rebuilt is None:
            log.info("%s no longer profitable at confirmed price €%.2f",
                         opp.key, confirmed.price)
            return
        rebuilt.size_match_method = opp.size_match_method
        rebuilt.size_system = opp.size_system
        rebuilt.key_override = opp.key_override
        rebuilt.prefer_note = opp.prefer_note
        opp = rebuilt
        db.upsert_retail_product(confirmed)

    if not opp.retail.in_stock or not valid_price(opp.retail, cfg,
                                                opp.stockx.retail_price if opp.stockx else None):
        return
    gate_profit = _opp_gate(opp, cfg)
    if gate_profit <= 0 or gate_profit < cfg.filters.min_profit_eur:
        return  # a GOAT bid may have expired while confirming stock/waiting for the lock
    should, reason = db.should_alert(opp.key, gate_profit, opp.retail.in_stock,
                                     cfg.alerts.re_alert_profit_delta_eur)
    if not should and not stats.dry_run and cfg.sourcing.enabled:
        _wake_reverse(cfg, db, opp, delivered=False)
    if not should or opp.key in stats.preview_keys:
        return
    if not stats.dry_run and cfg.sourcing.enabled and reason == "new":
        try:
            from .reverse import on_card
            if on_card(cfg, db, opp):
                return
        except Exception as exc:
            log.warning("Reverse coverage unavailable (%s)", type(exc).__name__)
    if stats.alerts_sent + stats.alerts_previewed >= cfg.alerts.max_per_scan:
        return

    # Only a DELIVERED alert may be recorded: record_alert makes should_alert
    # say "duplicate" from then on, so recording a failed send would suppress
    # this opportunity forever. A failed send leaves no record and the alert
    # simply fires again next cycle.
    if not await notifier.send(format_opportunity(opp, reason, cfg)):
        stats.status = "partial"
        stats.error = "Alert delivery failed; will retry next scan"
        log.warning("alert delivery failed for %s — not recording; "
                    "will retry next scan", opp.key)
        return
    if stats.dry_run:
        stats.preview_keys.add(opp.key)
        stats.alerts_previewed += 1
    else:
        db.record_alert(opp.key, _opp_gate(opp, cfg),
                        opp.retail.in_stock, opp.model_dump_json())
        stats.alerts_sent += 1
        if cfg.sourcing.enabled:
            _wake_reverse(cfg, db, opp, delivered=True)


def _wake_reverse(cfg, db, opp, *, delivered):
    # Reverse sourcing failures must never block or retry a delivered live alert.
    try:
        from .reverse import enqueue
        enqueue(cfg, db, opp, delivered=delivered)
    except Exception as exc:
        log.warning("Reverse queue unavailable (%s)", type(exc).__name__)


def _product_from_row(row: dict) -> Product:
    """Rebuild a Product from its retail_products row for re-pricing.

    price_verified is deliberately False: the row is the last sighting, not a
    live fact. _evaluate_product enriches from the product page before any
    alert, so a delisted or repriced item is caught there rather than trusted.
    """
    from .models import RetailSize
    from .regions import country_for
    from .retailers.ballzy import normalize_suffixes
    sizes = [RetailSize(**s) for s in json.loads(row.get("sizes_json") or "[]")]
    if row.get("product_json"):
        product = Product.model_validate_json(row["product_json"])
        product.country_code = country_for(row['retailer'])
        product.price = float(row["price"])
        product.currency = row.get("currency") or "EUR"
        product.in_stock = bool(row.get("in_stock", 1))
        product.sizes = normalize_suffixes(product, sizes, legacy=True)
        product.on_sale = bool(row.get("on_sale", 0))
        product.list_price = row.get("list_price")
        product.price_verified = False
        return product
    product = Product(
        country_code=country_for(row['retailer']),
        retailer=row["retailer"], url=row["url"], name=row["name"] or "",
        brand=row.get("brand"), style_code=row.get("style_code"),
        price=float(row["price"]), currency=row.get("currency") or "EUR",
        sizes=sizes, in_stock=bool(row.get("in_stock", 1)),
        on_sale=bool(row.get("on_sale", 0)), list_price=row.get("list_price"),
        price_verified=False,
    )
    normalize_suffixes(product, sizes, legacy=True)
    return product


async def run_watch_refresh(cfg: AppConfig, db: Database,
                            resolver: CatalogResolver,
                            provider: MarketDataProvider, notifier: Notifier,
                            once: bool = False,
                            goat: Optional["GoatMarket"] = None,
                            dry_run: bool = False) -> ScanStats:
    """Re-price hot/warm SKUs on their own TTL, independent of retailer scans.

    Why this exists: a SKU's bid was only refreshed when its retailer happened
    to rescan, so the tier TTLs were bounded by scan_interval_minutes — a
    45-minute "hot" TTL at a retailer scanned every 120 minutes meant 120. On
    a machine that is up 24/7 that left ~60% of the daily API budget unused
    while the SKUs most likely to alert waited for their retailer's turn.

    Deliberately yields to retailer scans: those DISCOVER new stock, this only
    re-checks known stock, so it pauses at watch_budget_ceiling_pct and never
    competes for the last slice of budget. Every candidate goes through the
    normal _evaluate_product path — live market data, then product-page
    confirmation before any alert — so nothing here can alert on a stale row.
    """
    interval = cfg.stockx.watch_refresh_interval_minutes * 60
    ceiling = int(cfg.stockx.daily_request_budget
                  * cfg.stockx.watch_budget_ceiling_pct)
    stats = ScanStats(dry_run)
    while True:
        stats = ScanStats(dry_run)
        started_at = datetime.now(timezone.utc).isoformat()
        due: list[dict] = []
        used = db.api_requests_last_24h()
        if used >= ceiling:
            log.info("watch-refresh: %d/%d requests used in 24h — above the "
                     "%.0f%% ceiling, leaving the rest to retailer scans",
                     used, cfg.stockx.daily_request_budget,
                     cfg.stockx.watch_budget_ceiling_pct * 100)
        else:
            due = db.due_watches(
                cfg.filters.min_profit_eur, cfg.stockx.near_miss_eur,
                cfg.stockx.refresh_minutes_hot, cfg.stockx.refresh_minutes_warm,
                cfg.stockx.watch_batch)
            scrapers: dict[str, RetailerScraper] = {}
            try:
                for w in due:
                    if db.api_requests_last_24h() >= ceiling:
                        raise BudgetExhausted("watch-refresh budget ceiling reached; preserving retailer quota")
                    rows = [r for r in db.retail_rows_for_product(w["product_id"])
                            if cfg.retailers.get(r["retailer"]) is not None
                            and cfg.retailers[r["retailer"]].enabled]
                    if not rows:
                        # nothing purchasable behind this SKU any more; stamp
                        # it so it is not re-selected every round
                        db.put_watch(w["product_id"], w["best_profit"])
                        continue
                    for row in rows:
                        if db.api_requests_last_24h() >= ceiling:
                            raise BudgetExhausted("watch-refresh budget ceiling reached; preserving retailer quota")
                        product = _product_from_row(row)
                        rcfg = cfg.retailers[product.retailer]
                        product.extra_cost_eur = rcfg.extra_cost_eur
                        product.discount_pct = rcfg.discount_pct
                        product.sale_discount_pct = rcfg.sale_discount_pct
                        product.buy_note = rcfg.buy_note or None
                        if not _cheap_screen(product, cfg):
                            continue
                        scraper = scrapers.get(product.retailer)
                        if scraper is None:
                            scraper = create_scraper(product.retailer, rcfg, db)
                            scrapers[product.retailer] = scraper
                        stats.candidates += 1
                        try:
                            opps, _used_call = await _evaluate_product(
                                product, cfg, db, resolver, provider, scraper,
                                allow_market_call=True, force_fresh=True,
                                goat=goat, dry_run=dry_run)
                        except StockXAPIError as e:
                            log.warning("watch-refresh skipping %s — StockX "
                                        "said %s", product.url, e.message)
                            continue
                        for opp in opps:
                            stats.opportunities += 1
                            await _maybe_alert(opp, scraper, cfg, db, notifier,
                                               stats)
            except BudgetExhausted as e:
                log.warning("watch-refresh stopping this round: %s", e)
            except Exception:
                log.exception("watch-refresh round failed; continuing after "
                              "interval")
            finally:
                for sc in scrapers.values():
                    await sc.close()
                db.log_scan("watch", started_at, len(due), stats.candidates,
                            stats.opportunities, stats.alerts_sent)
            log.info("watch-refresh: %d due, %d re-priced, %d opportunities, "
                     "%d alerts", len(due), stats.candidates,
                     stats.opportunities, stats.alerts_sent)
        if once:
            return stats
        await asyncio.sleep(interval)


async def run_loop(cfg: AppConfig, db: Database, resolver: CatalogResolver,
                   provider: MarketDataProvider, notifier: Notifier,
                   retailer_filter: Optional[str] = None,
                   goat: Optional["GoatMarket"] = None,
                   dry_run: bool = False) -> None:
    """Simple asyncio loop: each enabled retailer scans on its own interval,
    plus one watch-refresh task re-pricing hot/warm SKUs on their tier TTL."""
    if cfg.inventory.enabled:
        from .inventory import run_inventory_loop
        await run_inventory_loop(cfg, db, notifier, retailer_filter, dry_run)
        return

    async def loop_one(name: str) -> None:
        interval = cfg.retailers[name].scan_interval_minutes * 60
        while True:
            try:
                result = await run_scan(name, cfg, db, resolver, provider, notifier,
                                        goat=goat, dry_run=dry_run)
                fails = int(db.kv_get(f"consecutive_failures:{name}") or 0)
                db.kv_set(f"consecutive_failures:{name}",
                          "0" if result.status == "success" else str(fails + 1))
            except Exception:
                fails = int(db.kv_get(f"consecutive_failures:{name}") or 0) + 1
                db.kv_set(f"consecutive_failures:{name}", str(fails))
                log.exception("scan of %s failed (%d in a row); continuing "
                              "after interval", name, fails)
            await asyncio.sleep(interval)

    names = [n for n, rc in cfg.retailers.items()
             if rc.enabled and (retailer_filter is None or n == retailer_filter)]
    if not names:
        raise SystemExit("no enabled retailers matched")
    tasks = [loop_one(n) for n in names]
    if retailer_filter is None:     # single-retailer debugging stays single
        tasks.append(run_watch_refresh(cfg, db, resolver, provider, notifier,
                                       goat=goat, dry_run=dry_run))
    await asyncio.gather(*tasks)
