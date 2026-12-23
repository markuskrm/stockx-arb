"""One-off scenarios using the live scanner's stock, price cache and credit ledger."""
from __future__ import annotations

import json
from collections import Counter

from .goat.market import packet_snapshot_key
from .goat.operations import packet_job
from .matching import normalize_style_code
from .product_codes import code_for
from .models import utcnow
from .reverse_supply import freight
from .sourcing import Board, _retail
from .sourcing_market import _catalog, targets
from .sourcing_plan import Inputs, cents
from .sourcing_regional import LOCAL_ONLY


def eligible(conn, cfg, styles, counts, now, shop, fraction):
    for p, style, at, verified, conflicts in _retail(conn, cfg, styles, counts, now, shop=shop):
        if (verified and p.in_stock and not p.size_stock_unverified
                and any(s.in_stock is True and freight(shop, cents(p.for_size(s).price * fraction))
                        is not None for s in p.sizes)):
            yield p, style, at, verified, conflicts


async def fill_missing(cfg, db, goat, shop, fraction):
    """Deduplicate listings, reuse known empty books and rotate over missing SKUs."""
    now, counts = utcnow(), Counter()
    codes = {normalize_style_code(code_for(p)): code_for(p) for p, *_ in
             eligible(db.conn, cfg, None, counts, now, shop, fraction)}
    catalog = {code: (sx, gp) for code, sx, gp in _catalog(db.conn, cfg, counts) if code in codes}
    attempts = 0
    age = cfg.sourcing.market_age_minutes
    for code in sorted(codes, key=lambda k: (db.kv_get('sweep:last:' + k) or '', k)):
        if attempts >= cfg.sourcing.market_products or not goat.active:
            break
        sku = codes[code]
        if not goat.operations.allowed([sku]):
            continue
        sx, gp = catalog.get(code, (None, None))
        if gp:
            key = packet_snapshot_key(gp.product_id)
            if (db.get_goat_snapshot(key, age) is not None
                    or db.get_goat_snapshot(key, db.empty_book_minutes(
                        key, cfg.goat.refresh_minutes_nobid)) == []):
                continue
        else:
            cached = db.get_goat_product("sku:" + sku, cfg.goat.negative_cache_days)
            if cached and cached[0] is None:
                continue
            gp = await goat.resolve(sx, [sku])
        db.kv_set('sweep:last:' + code, now.isoformat())
        attempts += 1
        if gp:
            await goat.quotes(gp, age)
    return attempts


class Sweep(Board):
    def __init__(self, cfg, fraction):
        super().__init__(cfg, Inputs(), utcnow())
        self.fraction = fraction

    def retail(self, target, product, channel, at, location=None, quantity=None):
        # Discount the displayed size price once. Recalculate delivery after
        # discount, including any lost free-shipping threshold.
        subtotal = cents(product.price * self.fraction)
        delivery = freight(product.retailer, subtotal)
        if delivery is not None:
            self.offer(target, product.retailer, channel, at,
                       cents(subtotal + max(delivery, product.extra_cost_eur)), 1, url=product.url)

    def estimates(self, conn, shop):
        styles = targets(conn, self.cfg, self.now, self.counts)
        for args in eligible(conn, self.cfg, styles, self.counts, self.now, shop, self.fraction):
            for target in args[1].targets:
                if target.key not in self.rows:
                    self.rows[target.key] = dict(target.summary(self.cfg), offers=[], references=[])
            self.add_product(*args)
        results = []
        for row in self.rows.values():
            offers = [o for o in row['offers'] if o['units'] and o['units'][0]['profit'] > 0]
            if offers:
                best = max(offers, key=lambda o: o['units'][0]['profit'])
                unit = best['units'][0]
                bid_at = next(m['at'] for m in row['markets'] if m['venue'] == unit['venue'])
                results.append(dict(sku=row['sku'], eu=row['eu'], us=row['us'], cost_eur=best['cost'],
                                    url=best['url'], bid_at=bid_at, **unit))
        return sorted(results, key=lambda r: -r['profit'])


@packet_job("Manual sourcing")
async def command(args):
    from .cli import _build_goat
    from .config import Secrets, load_config
    from .db import Database

    cfg = load_config(args.config)
    shop = args.retailer
    if not 0 < args.discount_pct < 100:
        raise ValueError("Supply a discount percentage between 0 and 100")
    if shop in LOCAL_ONLY or freight(shop, 1000) is None:
        raise ValueError("Select a retailer with known delivery costs")
    fraction = 1 - args.discount_pct / 100
    db = Database(cfg.db_file)
    goat = None
    try:
        attempts = 0
        if args.refresh:
            goat = _build_goat(cfg, Secrets(), db)
            if not goat:
                raise ValueError("Packet must be configured for --refresh")
            attempts = await fill_missing(cfg, db, goat, shop, fraction)
        rows = Sweep(cfg, fraction).estimates(db.conn, shop)
        print(json.dumps(dict(retailer=shop, discount_pct=args.discount_pct, refresh_candidates=attempts,
                              status="Estimates only. Reconfirm live bids before buying.", pairs=rows)))
        return 0
    finally:
        if goat:
            await goat.close()
        db.close()
