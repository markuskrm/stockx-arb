"""Schedule background work from completed cache observations, never fake freshness."""
from datetime import datetime, timezone
from types import SimpleNamespace
import hashlib
import json
import math
import re

from .matching import style_ids_match
from .product_codes import code_for, stockx_matches


IDLE_LOSS = .4     # every size at least this share of the price below break-even


def cached_market_wait(product, cfg, db, *, skip_goat=False):
    """Seconds until the earliest known venue expires, or None if incomplete.

    This is only a queue hint. Execution still needs current stock and fresh
    market confirmation. Re-reading a cache never extends its original expiry.
    """
    from .scanner import _goat_quote_ttl, _market_ttl_minutes
    from .goat.market import packet_snapshot_key
    at = datetime.now(timezone.utc).timestamp()
    deadlines = []

    def expiry(stamp, minutes):
        parsed = datetime.fromisoformat(stamp)
        if parsed.tzinfo is None:
            raise ValueError('Missing observation timezone')
        observed = parsed.timestamp()
        if not math.isfinite(observed) or observed > at + 5:
            raise ValueError('Invalid observation time')
        deadlines.append(observed + minutes * 60)

    try:
        sku = code_for(product)
        if not sku:
            return None
        sx = db.get_resolution(sku, cfg.stockx.negative_cache_days)
        if sx is None:
            return None
        variants = None
        if sx[0] is not None and sx[1] < cfg.filters.alert_min_confidence:
            # Cached for good and never able to alert, so StockX sets no deadline.
            deadlines.append(at + cfg.stockx.negative_cache_days * 86400)
        elif sx[0] is None:
            row = db.conn.execute('SELECT resolved_at FROM stockx_products WHERE cache_key=?',
                                  (sku,)).fetchone()
            expiry(row[0], cfg.stockx.negative_cache_days * 1440)
        else:
            if not stockx_matches(sku, sx[0]):
                return None
            variants = db.get_variants(sx[0].product_id)
            if not variants:
                return None
            ttl = _market_ttl_minutes(db, sx[0].product_id, cfg)
            for variant in variants:
                row = db.conn.execute('SELECT fetched_at FROM market_snapshots WHERE variant_id=?',
                                      (variant.variant_id,)).fetchone()
                if row is None:
                    return None
                if db.get_market_snapshot(variant.variant_id, 365 * 1440) is None:
                    return None
                expiry(row[0], ttl)
        if cfg.goat.enabled and cfg.alias.enabled and not skip_goat:
            key = 'sku:' + sku
            gp = db.get_goat_product(key, cfg.goat.negative_cache_days)
            if gp is None and sx[0] is not None and sx[1] >= cfg.filters.alert_min_confidence:
                key = sx[0].product_id
                gp = db.get_goat_product(key, cfg.goat.negative_cache_days)
                if gp is not None and gp[0] is None and re.search(r'[/,]', sx[0].style_id or ''):
                    return None
            if gp is None:
                return None
            if gp[0] is None:
                row = db.conn.execute('SELECT resolved_at FROM goat_products WHERE stockx_product_id=?',
                                      (key,)).fetchone()
                expiry(row[0], cfg.goat.negative_cache_days * 1440)
            else:
                gp = gp[0]
                if not style_ids_match(sku, gp.sku, gp.name):
                    return None
                from .goat.sizes import label_key, declared_sizes
                if any(s.in_stock is True and (label_key(s.label, numeric=s.system.upper() == 'LETTER')
                           or s.label.strip().upper() == 'MISC') for s in product.sizes):
                    meta = json.loads(db.kv_get('alias:size-options:' + str(gp.slug)) or '{}')
                    if not style_ids_match(sku, meta.get('sku')) or meta.get('slug') != gp.slug or meta.get('error'):
                        return None
                    expires = datetime.fromisoformat(meta['expires_at'])
                    if expires.tzinfo is None or expires.timestamp() > at + 7*86400 + 60:
                        return None
                    deadlines.append(expires.timestamp())
                    gp = gp.model_copy(update=declared_sizes(meta['response'], gp, product))
                snapshot_key = packet_snapshot_key(gp.product_id)
                quotes = db.get_goat_snapshot(snapshot_key, 365 * 1440)
                if quotes is None or any(not q.validated_sell_now_source for q in quotes):
                    return None
                row = db.conn.execute('SELECT fetched_at FROM goat_snapshots WHERE goat_product_id=?',
                                      (snapshot_key,)).fetchone()
                expiry(row[0], _goat_quote_ttl(SimpleNamespace(db=db), gp, product, cfg, variants))
        return max(0, min(deadlines) - at) if deadlines else None
    except (ValueError, TypeError, KeyError, IndexError, OverflowError):
        # Unknown, malformed or incomplete cache state keeps the normal retry.
        return None


def _best_cached(product, cfg, db):
    """Best last-known profit on any size of this product, whatever its age. A
    queue hint like the ones above, never a reason to alert."""
    from .funnel import cached_candidates
    _, found = cached_candidates(product, db, cfg, 365 * 1440)
    return max((c[0] for c in found), default=None)


def near_profit(product, cfg, db):
    """A size that is not sold out was last seen within reach of the profit floor."""
    best = _best_cached(product, cfg, db)
    return best is not None and best >= cfg.filters.min_profit_eur - cfg.inventory.near_profit_eur


def background_stock_wait(product, cfg, db):
    """Cold background cadence is separate from the paid-read freshness gate."""
    from .goat.operations import out_of_credits
    normal = cfg.inventory.stock_refresh_minutes * 60
    if near_profit(product, cfg, db):
        return min(normal, cfg.inventory.near_refresh_minutes * 60)
    # An hourly page check cannot help while GOAT cannot be asked anything.
    # When credits return, the bid check itself asks for fresh stock first.
    market_wait = cached_market_wait(product, cfg, db,
                                     skip_goat=out_of_credits(db.kv_get('packet:last_error')))
    if market_wait is None:
        return normal
    if market_wait > normal:
        # Count sold-out sizes too: a good bid on one makes a restock worth finding.
        restocked = product.model_copy(update={'sizes': [
            s.model_copy(update={'in_stock': True}) for s in product.sizes]})
        best = _best_cached(restocked, cfg, db)
        if best is None or best < -IDLE_LOSS * product.landed_cost:
            return max(normal, cfg.inventory.idle_stock_refresh_minutes * 60)
    return max(normal, min(cfg.inventory.cold_stock_refresh_minutes * 60, market_wait))


def sync_pricing_policy(cfg, store):
    """Wake only the affected pricing territory, never unrelated inventory pilots."""
    from .regions import STORES, country_for
    def fingerprint(raw):
        return hashlib.sha256(json.dumps(raw,sort_keys=True).encode()).hexdigest()
    global_fields={'profit','alias','goat','vat','filters','stockx'}
    economic_fields={'enabled','mode','extra_cost_eur','discount_pct','sale_discount_pct','buy_note','prefer_retailer'}
    current={'global':fingerprint(cfg.model_dump(mode='json',include=global_fields)),
        'retailers':{n:fingerprint(r.model_dump(mode='json',include=economic_fields))
            for n,r in cfg.retailers.items() if n in STORES and country_for(n)==cfg.execution_country}}
    key='inventory:pricing_policy:v2:'+cfg.execution_country+':'+(cfg.operator_profile_id or 'owner')
    before=json.loads(store.db.kv_get(key) or 'null')
    # First observation establishes the scoped baseline. The historical v1
    # fingerprint is retained; deployment does not manufacture a catch-up run.
    if before:
        changed=[n for n,value in current['retailers'].items()
                 if before['global']!=current['global'] or before['retailers'].get(n)!=value]
        if changed:
            with store.db.conn:
                store.db.conn.execute("UPDATE inventory_state SET next_bid_at='' WHERE retailer IN (SELECT value FROM json_each(?))",(json.dumps(changed),))
    store.db.kv_set(key,json.dumps(current))
