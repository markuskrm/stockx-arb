"""Refresh the exact seller markets independently. A failed read is not a lost bid."""
from __future__ import annotations

from collections import Counter
import logging
import math

from .goat.market import packet_snapshot_key, quote_for_variant, size_key
from .bid_cadence import live_check_scheduled
from .matching import style_ids_match
from .product_codes import code_for, stockx_matches
from .models import utcnow
from .reverse_plan import additional, pool
from .reverse_supply import Demand
from .scanner import _liquidity_ok
from .sourcing_depth import fetch_book
from .sourcing_market import Style, Target, chart_eu, eu_label, recent
from .sourcing_plan import Quote

log = logging.getLogger(__name__)


def stockx_room(cfg, db):
    return cfg.stockx.market_calls_per_scan > 0 and db.api_requests_last_24h() < (
        cfg.stockx.daily_request_budget * cfg.stockx.watch_budget_ceiling_pct)


def alias_allowed(cfg, goat, sku):
    return (cfg.goat.enabled and cfg.alias.enabled and goat and goat.active
            and goat.operations.allowed([sku]))


def labels(opp):
    eu = chart_eu(opp.variant) if opp.variant else None
    if not eu and opp.size_system.upper() == "EU":
        eu = eu_label(opp.size_label or "")
    return eu


def anchor_ids(opp):
    keys = set()
    if opp.variant:
        keys.add(("StockX", opp.variant.variant_id))
    if opp.goat and opp.goat.quote.validated_sell_now_source:
        keys.add(("Alias", opp.goat.product.product_id, size_key(opp.goat.quote.size)))
    return keys


def groups(originals):
    """Merge a GOAT-only alert with a later dual-venue observation of the same pair."""
    result = []
    for opp in sorted(originals, key=lambda x: (not x.variant, not x.goat, x.key)):
        keys = anchor_ids(opp)
        matches = [group for group in result if any(anchor_ids(x) & keys for x in group)]
        if matches:
            matches[0].append(opp)
            for other in matches[1:]:
                matches[0].extend(other)
                result.remove(other)
        else:
            result.append([opp])
    return result


async def refresh(cfg, db, resolver, provider, goat, group, *, watch_only=False):
    origin = group[0]
    sku = code_for(origin.retail)
    sx, v = origin.stockx, origin.variant
    alias = next((o.goat for o in group if o.goat and o.goat.quote.validated_sell_now_source), None)
    gp, aq = (alias.product, alias.quote) if alias else (None, None)
    labels_seen = {labels(o) for o in group if labels(o)}
    if len(labels_seen) > 1 or len({o.variant.variant_id for o in group if o.variant}) > 1:
        raise ValueError("Conflicting retailer sizes")
    eu = next(iter(labels_seen), None)
    quotes, variants, pending = [], [], False
    md = None
    try:
        # An Alias-only alert can acquire a second exit later through a newly
        # resolved StockX variant. Never convert sizes with a generic chart.
        if not sx and aq:
            resolved = db.get_resolution(sku, 1)
            if resolved is None and resolver and stockx_room(cfg, db):
                resolved = await resolver.resolve([sku])
            if resolved and resolved[0] and resolved[1] >= max(.95, cfg.filters.alert_min_confidence):
                candidate = resolved[0]
                if stockx_matches(sku, candidate):
                    variants = db.get_variants(candidate.product_id)
                    if not variants and resolver and stockx_room(cfg, db):
                        variants = await resolver.variants(candidate.product_id)
                    matched = [x for x in variants if quote_for_variant(x, [aq], gp.gender)]
                    if len(matched) == 1 and (not eu or chart_eu(matched[0]) in (None, eu)):
                        sx, v = candidate, matched[0]
        if v:
            variants = db.get_variants(v.product_id) or [v]
            eu = eu or chart_eu(v)
            md = db.get_market_snapshot(v.variant_id, 2)
            if md is None and provider and stockx_room(cfg, db):
                md = (await provider.get_market_data(v.product_id)).get(v.variant_id)
            if (not md or md.variant_id != v.variant_id or md.currency != "EUR"
                    or not recent(md.fetched_at, utcnow(), 5)):
                pending = bool(origin.sell_now)
            elif (md.highest_bid and math.isfinite(md.highest_bid) and md.highest_bid > 0
                  and _liquidity_ok(md, cfg)):
                quotes.append(Quote("StockX:" + v.variant_id, md.fetched_at, md.highest_bid, sx.url))
    except Exception as exc:
        pending = bool(origin.sell_now)
        log.info("Reverse StockX %s deferred (%s)", sku, type(exc).__name__)

    try:
        if alias_allowed(cfg, goat, sku) and not gp and sx:
            gp = await goat.resolve(sx, [sku])
        if (cfg.goat.enabled and cfg.alias.enabled and gp and gp.slug and not gp.size_map
                and style_ids_match(sku, gp.sku, gp.name)):
            # With no spare supply, share the live scanner's last validated
            # five-minute check. Candidate purchases still use two minutes.
            rows = db.get_goat_snapshot(packet_snapshot_key(gp.product_id), 5 if watch_only else 2)
            if rows and any(not q.execution_verified or q.product_slug != gp.slug for q in rows):
                rows = None
            if rows is None and watch_only and live_check_scheduled(db, group):
                pending = True
            elif rows is None and alias_allowed(cfg, goat, sku):
                rows, _ = await goat.quotes(gp, 2)
            elif rows is not None and goat and watch_only:
                goat.operations.reuse("reverse_watch")
            if rows is None or any(not q.execution_verified or q.product_slug != gp.slug for q in rows):
                pending |= bool(alias)
            else:
                matches = ([q for q in rows if size_key(q.size) == size_key(aq.size)]
                           if aq else [q for q in rows if quote_for_variant(v, [q], gp.gender)])
                if len(matches) > 1:
                    raise ValueError("Ambiguous Alias size")
                if matches:
                    q = matches[0]
                    if v and [x.variant_id for x in variants if quote_for_variant(x, [q], gp.gender)] != [v.variant_id]:
                        raise ValueError("Ambiguous conversion")
                    reference = max((sx.retail_price or 0) if sx else 0,
                                    (md.highest_bid or 0) if md else 0, (md.lowest_ask or 0) if md else 0)
                    if not reference or q.highest_offer <= reference * cfg.goat.max_offer_vs_reference:
                        aq = q
                        quotes.append(Quote(f"Alias:{gp.product_id}:{q.size}",
                            min(q.fetched_at, q.response_date), q.offer_usd, gp.url, q.usd_to_eur))
    except Exception as exc:
        pending |= bool(alias)
        log.info("Reverse Alias %s deferred (%s)", sku, type(exc).__name__)

    t = Target(sku, origin.retail.name, sx.gender if sx else gp.gender,
               sx.retail_price if sx else None, v, eu, aq, quotes)
    reserved = Counter({pool(o.retail.retailer): 1 for o in group})
    return Demand(t, Style(variants if v else [], gp, [t]), reserved, pending)


async def depth(cfg, goat, demand, offers, inputs):
    now = utcnow()
    books = {b.key: b for b in inputs.depth}
    t = demand.target
    spare = additional(offers, demand.reserved, now)
    if not spare or not cfg.sourcing.depth_checks or not alias_allowed(cfg, goat, t.sku):
        return books
    # A single extra source needs a second bid even when each shop reports qty 1.
    wanted = [q for q in t.quotes if recent(q.at, now, 5)
              and not q.levels(books, now, 1)[1] and any(o.cost <= q.ceiling(cfg) for o in spare)]
    for q in sorted(wanted, key=lambda x: -x.ceiling(cfg))[:cfg.sourcing.depth_checks]:
        try:
            book = await fetch_book(goat.client, q)
            if book:
                books[q.key] = book
        except Exception as exc:
            log.info("Reverse %s depth unavailable (%s)", q.venue, type(exc).__name__)
    return books
