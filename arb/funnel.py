"""Where listings drop out between a shop's catalog and a delivered alert.

Read-only and offline: it reuses stored pages and cached bids, contacts nobody
and never qualifies a purchase. Sizes, costs and fees go through the scanner's
own helpers. Barcode matches and the plausibility limit on GOAT offers are not
repeated here, so the alert path stays the only judge of a real opportunity.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .db import Database
from .goat.market import packet_snapshot_key, quote_for_retail_size, quote_for_variant
from .inventory_store import page_missing
from .matching import style_ids_match
from .product_codes import code_for, stockx_matches
from .profit import goat_estimate, scenarios
from .regions import live_bid_retailers
from .retail import apply_policy, valid_price

# In funnel order. "stock_fresh" is reported beside the funnel, not inside it.
STAGES = ('listed', 'page_present', 'in_stock', 'matched', 'any_bid', 'near', 'profitable', 'alerted')
EXTRA = ('retired', 'missing', 'stock_fresh', 'stockx_bid', 'goat_bid',
         'bid_checks_1h', 'missing_bid_checks_1h')
NEAR_EUR = 10
QUOTE_MAX_AGE_MIN = 24 * 60       # an older cached bid says nothing about today
MAX_DETAILS = 25


class CacheReader(Database):
    """The scanner's cache lookups on a read-only connection, without migrations."""

    def __init__(self, conn):
        self.conn = conn


def _age_min(stamp, at):
    try:
        return (at - datetime.fromisoformat(stamp)).total_seconds() / 60
    except (TypeError, ValueError):
        return None


def cached_candidates(product, db, cfg, max_age=QUOTE_MAX_AGE_MIN):
    """(profit, venue, size, bid, currency, quoted_at, alert key, stock state) per stocked size."""
    from .scanner import _is_sizeless, _match_retail_size, _unmapped_alias_size
    code = code_for(product)
    hit = db.get_resolution(code, cfg.stockx.negative_cache_days) if code else None
    sx, confidence = hit if hit else (None, 0)
    matched = bool(sx and confidence >= cfg.filters.alert_min_confidence and stockx_matches(code, sx))
    variants = db.get_variants(sx.product_id) if matched else []
    msrp = sx.retail_price if matched else None

    goat = None
    if code and cfg.goat.enabled and cfg.alias.enabled:
        cached = db.get_goat_product('sku:' + code, cfg.goat.negative_cache_days)
        if cached is None and matched:
            cached = db.get_goat_product(sx.product_id, cfg.goat.negative_cache_days)
        if cached and cached[0] and style_ids_match(code, cached[0].sku, cached[0].name):
            goat = cached[0]
    quotes = (db.get_goat_snapshot(packet_snapshot_key(goat.product_id), max_age) or []) if goat else []
    by_variant, used = {}, set()
    for variant in variants if quotes else []:
        quote = quote_for_variant(variant, quotes, goat.gender, goat.size_map)
        if quote is not None:
            by_variant[variant.variant_id] = quote
            used.add(quote.size)
    by_variant.update({'alias-only:' + q.size: q for q in quotes if q.size not in used})

    found = []
    sizeless = matched and _is_sizeless(variants)
    for size in [None] if sizeless else product.sizes:
        if size is not None and size.in_stock is False:
            continue
        priced = product if size is None else product.for_size(size)
        if not valid_price(priced, cfg, msrp):
            continue
        label, stock = ('', product.in_stock) if size is None else (size.label, size.in_stock)
        variant, certainty = (variants[0], 1) if sizeless else _match_retail_size(size, variants)
        if variant is not None and certainty == 1:
            market = db.get_market_snapshot(variant.variant_id, max_age)
            sell_now = (scenarios(priced.landed_cost, market, cfg.profit, cfg.vat)[0]
                        if market and market.currency == 'EUR' else None)
            if sell_now is not None:
                key = f'{product.retailer}|{variant.variant_id}' + (f'|{label}' if label else '')
                found.append((sell_now.profit, 'StockX', label, market.highest_bid, 'EUR',
                              market.fetched_at.isoformat(), key, stock))
        quote = None
        if goat and size is not None and size.in_stock is True:
            if variant is not None and certainty == 1:
                quote = by_variant.get(variant.variant_id)
            elif variants:
                quote = _unmapped_alias_size(product, size, variants, goat, by_variant)
            else:
                quote = quote_for_retail_size(size, quotes, goat)
        if quote is not None and quote.validated_sell_now_source:
            result = goat_estimate(quote, priced.landed_cost, cfg.alias, cfg.vat)
            if result is not None:
                key = (f'{product.retailer}|{variant.variant_id}|{label}' if variant is not None
                       else f'{product.retailer}|goat:{goat.product_id}|{quote.size}')
                found.append((result.profit, 'GOAT', label, quote.offer_usd, 'USD',
                              quote.fetched_at.isoformat(), key, stock))
    return matched or goat is not None, found


def _blocker(row, best, alerted, fresh, goat_paused, cfg, at):
    """The first reason this cached profit has not become an alert."""
    if alerted:
        return 'already alerted'
    if row['stock_error']:
        return 'last page check failed'
    if best[7] is None:
        return 'size stock unknown'
    if not fresh:
        return 'stock not confirmed recently'
    if best[1] == 'GOAT' and goat_paused:
        return 'GOAT prices unavailable'
    age = _age_min(best[5], at)
    if age is None or age > cfg.stockx.market_refresh_minutes:
        return 'bid needs a fresh check'
    return 'waiting for live confirmation'


def build(conn, cfg, at=None):
    from .scanner import _product_from_row
    at = at or datetime.now(timezone.utc)
    db = CacheReader(conn)
    shops = sorted(live_bid_retailers(cfg))
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    gone = ({(r['retailer'], r['url']): r for r in conn.execute('SELECT * FROM inventory_missing')}
            if 'inventory_missing' in tables else {})
    alerted = {r[0] for r in conn.execute('SELECT key FROM opportunities WHERE was_in_stock=1')}
    pause = conn.execute("SELECT v FROM kv WHERE k='packet:provider_pause_until'").fetchone()
    goat_paused = bool(pause and pause[0] and pause[0] > at.isoformat())
    hour = (at - timedelta(hours=1)).isoformat()
    report, details = {}, []
    for shop in shops:
        counts = dict.fromkeys(STAGES + EXTRA, 0)
        for row in conn.execute("""SELECT r.*,s.stock_checked_at,s.stock_error,s.bid_checked_at,s.catalog_seen_at
                FROM inventory_state s JOIN retail_products r USING(retailer,url) WHERE s.retailer=?""", (shop,)):
            counts['listed'] += 1
            miss = gone.get((shop, row['url']))
            retired = bool(miss and miss['retired_at'])
            missing = page_missing(row['stock_error'])
            checked = (row['bid_checked_at'] or '') >= hour
            counts['retired'] += retired
            counts['missing'] += missing
            counts['bid_checks_1h'] += checked
            counts['missing_bid_checks_1h'] += checked and missing
            if retired or missing:
                continue
            counts['page_present'] += 1
            age = _age_min(row['stock_checked_at'], at)
            fresh = not row['stock_error'] and age is not None and age <= cfg.inventory.stock_refresh_minutes
            counts['stock_fresh'] += fresh
            if not row['in_stock'] or row['price'] is None:
                continue
            try:
                product = apply_policy(_product_from_row(dict(row)), cfg)
            except (ValueError, TypeError):
                continue        # the scanner cannot price this row either
            counts['in_stock'] += 1
            matched, found = cached_candidates(product, db, cfg)
            counts['matched'] += matched
            if not found:
                continue
            best = max(found, key=lambda c: c[0])
            counts['any_bid'] += 1
            counts['stockx_bid'] += any(c[1] == 'StockX' for c in found)
            counts['goat_bid'] += any(c[1] == 'GOAT' for c in found)
            counts['near'] += best[0] > -NEAR_EUR
            floor = cfg.filters.min_profit_eur
            if best[0] <= 0 or best[0] < floor:
                continue
            sent = best[6] in alerted
            counts['profitable'] += 1
            counts['alerted'] += sent
            details.append(dict(
                retailer=shop, code=product.style_code, name=product.name, url=product.url,
                size=best[2], price=round(product.landed_cost, 2), venue=best[1], bid=best[3],
                currency=best[4], profit=round(best[0], 2), quoted_at=best[5],
                stock_checked_at=row['stock_checked_at'],
                reason=_blocker(row, best, sent, fresh, goat_paused, cfg, at)))
        report[shop] = counts
    details.sort(key=lambda d: -d['profit'])
    return dict(at=at.isoformat(), stock_minutes=cfg.inventory.stock_refresh_minutes, near_eur=NEAR_EUR,
                goat_paused=goat_paused, shops=report, profitable=details[:MAX_DETAILS])


def read(path, cfg):
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        return build(conn, cfg)


def render(report):
    names = list(report['shops'])
    if not names:
        return 'No shop is priced live.'
    labels = dict(listed='Listed', retired='  retired', missing='  page missing', page_present='Page present',
                  stock_fresh=f"  stock confirmed in {report['stock_minutes']} min", in_stock='In stock',
                  matched='Matched to a market', any_bid='Bid on a stocked size', stockx_bid='  StockX',
                  goat_bid='  GOAT', near=f"Within EUR {report['near_eur']} of profit", profitable='Profitable (cached)',
                  alerted='Alerted', bid_checks_1h='Bid checks, last hour', missing_bid_checks_1h='  on missing pages')
    lines = [f"Listing funnel {report['at'][:16]} UTC, cached bids up to 24 h old",
             f"{'':32}" + ''.join(f'{n:>14}' for n in names)]
    lines += [f'{label:32}' + ''.join(f"{report['shops'][n][key]:>14,}" for n in names)
              for key, label in labels.items()]
    if report['goat_paused']:
        lines.append('GOAT prices are unavailable: check the Packet balance.')
    lines += [f"{d['retailer']} {d['code']} {d['size']}: EUR {d['price']:.2f}, {d['venue']} "
              f"{d['currency']} {d['bid']:g}, {d['profit']:+.2f} | {d['reason']}" for d in report['profitable']]
    return '\n'.join(lines)
