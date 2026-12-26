"""Independent catalog, size-stock and marketplace workers for the live stock list."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
import time
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from weakref import WeakValueDictionary

from .goat.market import GoatMarket
from .goat.operations import packet_job
from .matching import normalize_style_code, style_ids_match
from .product_codes import code_for
from .inventory_store import InventoryStore, digest, inventory_summary, now, page_missing
from .inventory_schedule import background_stock_wait, cached_market_wait, near_profit, sync_pricing_policy
from .bid_cadence import followup_seconds
from .retail import apply_policy, same_identity, valid_price
from .retailers import create_scraper
from . import sportland_browser, sportland_catalog, sportland_pickup

log = logging.getLogger(__name__)
from .regions import STORES
SUPPORTED = frozenset(STORES)
HOSTS = {name: store.host for name, store in STORES.items()}
NO_ANSWER_S = 300


class ScraperPool:
    """Reuse connections/robots for five minutes; retire failed sessions."""
    def __init__(self, cfg, store):
        self.cfg, self.store, self.items = cfg, store, {}

    async def get(self, name):
        entry = self.items.get(name)
        if entry is not None and time.monotonic() - entry[0] >= 300:
            await self.discard(name)
        if name not in self.items:
            self.items[name] = (time.monotonic(), create_scraper(name, self.cfg.retailers[name], self.store.db))
        return self.items[name][1]

    async def discard(self, name):
        entry = self.items.pop(name, None)
        if entry is not None:
            await entry[1].close()

    async def close(self):
        for name in list(self.items):
            await self.discard(name)


class CoalescingProvider:
    """Concurrent stores share a just-completed StockX product read."""
    def __init__(self, provider):
        self.provider, self.locks, self.recent = provider, WeakValueDictionary(), {}

    async def get_market_data(self, product_id):
        async with self.locks.setdefault(product_id, asyncio.Lock()):
            cached = self.recent.get(product_id)
            if cached is not None and time.monotonic() - cached[0] < 1:
                return cached[1]
            result = await self.provider.get_market_data(product_id)
            if result:
                # The sharing window lasts one second. Thousands of expired
                # variant books used to stay resident for hours.
                stamp = time.monotonic()
                self.recent = {k: v for k, v in self.recent.items() if stamp - v[0] < 1}
                self.recent[product_id] = stamp, result
                if len(self.recent) > 32:
                    self.recent.pop(next(iter(self.recent)))
            return result


def cached_goat_absence(product, cfg, db):
    """Only the actual SKU's fresh negative catalog observation is absence."""
    if not product.style_code:
        return False
    cached = db.get_goat_product('sku:' + code_for(product), cfg.goat.negative_cache_days)
    if cached is None:
        sx = db.get_resolution(code_for(product), cfg.stockx.negative_cache_days)
        if (sx is not None and sx[0] is not None and sx[1] >= cfg.filters.alert_min_confidence
                and sx[0].style_id and not re.search(r'[/,]', sx[0].style_id)
                and style_ids_match(code_for(product), sx[0].style_id, sx[0].title)):
            legacy = db.get_goat_product(sx[0].product_id, cfg.goat.negative_cache_days)
            if legacy is not None and legacy[0] is None:
                cached = legacy
    return cached is not None and cached[0] is None


def goat_sized_stock(product):
    """Numeric sizes or labels that can use an explicit Alias metadata mapping."""
    from .goat.sizes import label_key
    return any(s.in_stock is True and (s.ean or
        label_key(s.label, numeric=s.system.upper() == 'LETTER') or
        s.label.strip().upper() == 'MISC' or
        (s.us_size and re.fullmatch(r'\d+(?:[.,]\d+)?', s.us_size.strip())) or
        (s.system.upper() in {'EU', 'US', 'UK'} and re.match(r'^\d', s.label)))
        for s in product.sizes)


def unmatched_wait(product, cfg, db):
    """Avoid repeating source work for two valid catalog misses; honor expiry."""
    if not cached_goat_absence(product, cfg, db):
        return None
    sx = db.get_resolution(code_for(product), cfg.stockx.negative_cache_days)
    if sx is None or sx[0] is not None:
        return None
    seconds = cfg.inventory.unmatched_refresh_minutes * 60
    for table, key, ttl in (('stockx_products', 'cache_key', cfg.stockx.negative_cache_days),
                            ('goat_products', 'stockx_product_id', cfg.goat.negative_cache_days)):
        identity = code_for(product) if table == 'stockx_products' else 'sku:' + code_for(product)
        row = db.conn.execute('SELECT resolved_at FROM ' + table + ' WHERE ' + key + '=?', (identity,)).fetchone()
        if row is None:
            return None
        expires = datetime.fromisoformat(row[0]).timestamp() + ttl * 86400
        seconds = min(seconds, max(1, expires - time.time()))
    return seconds


def host_wait(store, name):
    return max(0, store.db.retailer_host_cooldown(HOSTS[name]) - time.time())


def sportland_recovery_wait(store, name):
    """Reserve the first 90 seconds after a pause for small stock checks."""
    if name != 'sportland':
        return 0
    until = store.db.retailer_host_cooldown(HOSTS[name])
    elapsed = time.time() - until
    return 90 - elapsed if until and 0 <= elapsed < 90 else 0


def cooldown_message(store, name):
    db = store.db
    until = db.retailer_host_cooldown(HOSTS[name])
    if name != 'sportland' or until <= time.time():
        return 'Shop cooldown; existing inventory retained'
    refusal = json.loads(db.kv_get('sportland:last_refusal') or '{}')
    reason = 'Sportland paused'
    if refusal and (db.sportland_refused() or refusal.get('retry_at') == until):
        reason = "HTTP %s on %s" % (refusal['status'], refusal['resource'])
    when = datetime.fromtimestamp(until, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    return f'{reason}. Next check no earlier than {when}. Stock remains unverified.'


def record_pause(store, name):
    db = store.db
    message = cooldown_message(store, name)
    if db.kv_get(f'scan_status:{name}') != 'blocked':
        db.kv_set(f'scan_status:{name}', 'blocked')
    if db.kv_get(f'scan_error:{name}') != message:
        db.kv_set(f'scan_error:{name}', message)


class ConfirmingScraper:
    def __init__(self, scraper, cfg, store):
        self.scraper, self.cfg, self.store = scraper, cfg, store

    async def enrich(self, product):
        result = await self.scraper.enrich(product)
        if (result is not None and result.price_verified and same_identity(product, result)
                and valid_price(result, self.cfg)):
            self.store.detail(result, self.cfg.inventory.stock_refresh_minutes * 60)
        elif result is None or not result.price_verified:
            errors = getattr(self.scraper, 'detail_errors', None)
            reason = errors.get(product.url) if isinstance(errors, dict) else None
            if page_missing(reason):
                # The answer a stock check would record. Asking again within
                # minutes only repeats the request.
                self.store.stock_failed(product.retailer, product.url, reason,
                    max(self.cfg.inventory.retry_minutes, self.cfg.inventory.unmatched_refresh_minutes) * 60)
            else:
                self.store.retry_confirmation(product.retailer, product.url, now())
        return result

    async def close(self):
        await self.scraper.close()


def requires_size_chart(product, cfg):
    """Sportland footwear publishes EU labels only. Alias bids are in US sizes.

    Only apply to verified inventory when the entire product lacks a direct
    conversion. New stock, barcodes, supplied mappings or a StockX chart can
    restore the path immediately, without a negative catalog cache entry.
    """
    if (product.retailer != "sportland" or not product.style_code or product.ean
            or product.size_stock_unverified or not product.sizes):
        return False
    if any(normalize_style_code(link.sku) == normalize_style_code(product.style_code)
           for link in getattr(cfg, "alias_size_links", ())):
        return False
    return all(s.system.upper() == "EU" and not s.us_size and not s.ean
               and re.fullmatch(r"[1-5]\d(?:[.,]5| [12]/3)?", s.label.strip())
               for s in product.sizes)


class ObservedGoat(GoatMarket):
    """Keep no-match, no-bid and failed requests distinct in the work queue."""
    def begin(self):
        self.observed_status = 'not_checked'
        self.observed_error = None
        self.needs_chart = False
        self.inventory_signal = False
        self.new_listing = False
        self.chart_missing = False

    async def resolve(self, product, codes):
        self.chart_missing = product is None and getattr(self, 'needs_chart', False)
        result = await super().resolve(product, codes)
        self.observed_status = 'matched' if result else 'no_match'
        if self.deferred_reason:
            self.observed_status = 'pilot_deferred'
        if self.last_error:
            self.observed_status, self.observed_error = 'unavailable', self.last_error
        return result

    async def quotes(self, product, max_age_minutes):
        result, live = await super().quotes(product, max_age_minutes)
        self.observed_status = ('available' if result else 'no_offer') if result is not None else 'unavailable'
        if self.last_error:
            self.observed_error = self.last_error
        if result and self.chart_missing:
            # Collect and retain the whole seller book for sourcing. No guessed
            # conversion and no second paid confirmation for an unlinked size.
            self.observed_status = 'size_unverified'
            return [], False
        return result, live

    async def prepare_product(self, product, retail):
        result = await super().prepare_product(product, retail)
        if result is None:
            self.observed_status, self.observed_error = 'unavailable', self.last_error
        return result


async def sync_catalog(name, cfg, store, scraper=None):
    """Persist each page as it arrives; never infer sellout from a partial crawl."""
    db = store.db
    scraper = scraper or create_scraper(name, cfg.retailers[name], db)
    started, count, changes = now(), 0, 0
    db.kv_set(f'scan_started:{name}', started)
    try:
        async for product in scraper.iter_catalog():
            if not valid_price(product, cfg):
                continue
            changes += int(store.catalog(product))
            if cfg.retailers[name].mode == 'inventory_only':
                with db.conn:
                    db.conn.execute("UPDATE inventory_state SET goat_status='inventory_only' WHERE retailer=? AND url=?",(name,product.url))
            if product.price_verified:
                store.detail(product, cfg.inventory.stock_refresh_minutes * 60)
            count += 1
            if count % 25 == 0:
                db.kv_set('scanner_heartbeat', now())
                await asyncio.sleep(0)
        failures = getattr(scraper.fetcher, 'failures', [])
        status = ('partial' if count else 'blocked') if failures else ('success' if count else 'empty')
        db.kv_set(f'scan_status:{name}', status)
        db.kv_set(f'scan_error:{name}', cooldown_message(store, name) if name == 'sportland'
                  and host_wait(store, name) else '; '.join(failures[-3:]))
        db.kv_set(f'consecutive_failures:{name}', '0' if status == 'success' else str(
            int(db.kv_get(f'consecutive_failures:{name}') or 0) + 1))
        if status == 'success':
            db.kv_set('scanner_heartbeat', now())
        log.info('inventory %s: %d listings, %d new/changed', name, count, changes)
        return count, changes
    finally:
        db.log_scan(name, started, count, count, 0, 0)
        db.kv_set(f'scan_finished:{name}', now())
        await scraper.close()


async def detail_results(scraper, products):
    # Concrete adapters stream pages; small test/third-party adapters exposing
    # only the original batch interface remain compatible.
    if getattr(type(scraper), 'iter_details', None) is not None:
        async for pair in scraper.iter_details(products):
            yield pair
    else:
        for pair in await scraper.enrich_many(products):
            yield pair


async def refresh_stock(name, cfg, store, scraper=None, limit=None, *, fair=False):
    owned = scraper is None
    scraper = scraper or create_scraper(name, cfg.retailers[name], store.db)
    advertised = getattr(scraper, 'detail_batch_size', 1)
    batch_size = max(cfg.inventory.stock_batch, advertised if isinstance(advertised, int) else 1)
    items = store.due_stock(name, limit or min(100, batch_size), fair=fair)
    sweep = name == 'sportland' and sportland_catalog.ready(store.db)
    if sweep and not fair:
        items = sportland_catalog.stock_batch(store.db, items)
    started = time.monotonic()
    checked, attempted = 0, 0
    finished = set()
    try:
        if host_wait(store, name):
            return 0
        products = []
        for item in items:
            try:
                products.append(store.product(name, item['url']))
            except (ValueError, TypeError) as error:
                store.stock_failed(name, item['url'], error, cfg.inventory.retry_minutes * 60)
        try:
            async for old, confirmed in detail_results(scraper, products):
                attempted += 1
                refused = getattr(getattr(scraper, 'fetcher', None), '_given_up', None)
                gave_up = isinstance(refused, set) and HOSTS[name] in refused
                if confirmed is None and (host_wait(store, name) or
                        (gave_up and old.url not in getattr(scraper, 'detail_errors', {}))):
                    break  # host refusal is not a failed check of every queued item
                try:
                    if (confirmed is None or not confirmed.price_verified
                            or not same_identity(old, confirmed) or not valid_price(confirmed, cfg)):
                        errors = getattr(scraper, 'detail_errors', {})
                        reason = errors.get(old.url) if isinstance(errors, dict) else None
                        if reason:
                            store.stock_failed(name, old.url, reason,
                                max(cfg.inventory.retry_minutes, cfg.inventory.unmatched_refresh_minutes) * 60)
                            finished.add(old.url)
                            store.db.kv_set('inventory:stock_progress:' + name, json.dumps({
                                'at': now(), 'planned': len(items), 'attempted': attempted,
                                'confirmed': checked, 'sku': old.style_code, 'error': reason,
                                'elapsed_seconds': round(time.monotonic()-started, 3)}))
                            continue
                        raise ValueError('Current price/stock/identity could not be confirmed')
                    if cfg.retailers[name].mode == 'inventory_only':
                        wait = cfg.inventory.stock_refresh_minutes * 60
                    else:
                        wait = unmatched_wait(confirmed, cfg, store.db)
                        if wait is None:
                            wait = background_stock_wait(apply_policy(confirmed.model_copy(deep=True), cfg), cfg, store.db)
                    store.detail(confirmed, wait)
                    if sweep:
                        with store.db.conn:
                            store.db.conn.execute(
                                'UPDATE sportland_sweep SET checked=? WHERE url=? AND checked IS NULL',
                                (now(), confirmed.url))
                    checked += 1
                except Exception as error:
                    store.stock_failed(name, old.url, error, cfg.inventory.retry_minutes * 60)
                finished.add(old.url)
                store.db.kv_set('scanner_heartbeat', now())
                store.db.kv_set('inventory:stock_progress:' + name, json.dumps({
                    'at': now(), 'planned': len(items), 'attempted': attempted,
                    'confirmed': checked, 'sku': old.style_code,
                    'elapsed_seconds': round(time.monotonic()-started, 3)}))
        except Exception as error:
            if name == 'sportland' and (isinstance(error, sqlite3.Error) or host_wait(store, name)):
                # A database failure or a shared pause tells us nothing
                # about the unprocessed listings. Let the worker recover.
                raise
            for item in items:
                if item['url'] not in finished:
                    store.stock_failed(name, item['url'], error, cfg.inventory.retry_minutes * 60)
        return checked
    finally:
        store.db.kv_set('inventory:stock_batch:' + name, json.dumps({
            'at': now(), 'planned': len(items), 'attempted': attempted, 'confirmed': checked,
            'elapsed_seconds': round(time.monotonic()-started, 3), 'fair': fair}))
        if owned:
            await scraper.close()


class BidQueue:
    """Amortize large queue sorts. A queued URL is never itself price or stock evidence."""
    def __init__(self, store):
        self.store = store
        self.batches = {}

    def take(self, name, pilot_keys, fair, wait_for_stock):
        key = name, fair
        expiry, urls = self.batches.get(key, (0, ()))
        while urls and time.monotonic() < expiry:
            row = self.store.due_listing(name, urls.popleft(), wait_for_stock)
            if row:
                return row
        rows = self.store.due_bids(name, 32, preferred_keys=pilot_keys,
                                   fair=fair, wait_for_stock=wait_for_stock)
        # Preserve immediate reprioritization for small queues.
        if len(rows) == 32:
            self.batches[key] = time.monotonic() + 5, deque(r['url'] for r in rows[1:])
        return rows[0] if rows else None


@packet_job("Live inventory")
async def price_inventory(cfg, store, resolver, provider, goat, notifier, names,
                          *, once=False, dry_run=False):
    pool = ScraperPool(cfg, store)
    try:
        return await _price_inventory(cfg, store, resolver, provider, goat, notifier, names,
                                      pool, once=once, dry_run=dry_run)
    finally:
        await pool.close()


async def _price_inventory(cfg, store, resolver, provider, goat, notifier, names, pool,
                           *, once=False, dry_run=False):
    from .scanner import (_cheap_screen, _evaluate_product, _maybe_alert, ScanStats)
    cursor = 0
    selections = 0
    queue = BidQueue(store)
    processed, market_calls = 0, 0
    delivered = profitable_count = pending_count = 0
    last_summary = time.monotonic()
    while True:
        did_work = False
        pilot = goat.operations.pilot() if goat is not None else {}
        sample_keys = (pilot.get('measurement_codes', pilot.get('codes', []))
                       if pilot.get('scope') == 'eligible_inventory' else pilot.get('codes', []))
        pilot_keys = (sample_keys if pilot.get('phase') == 'pilot'
                      and now() < pilot.get('ends_at', '') else [])
        for name in names[cursor:] + names[:cursor]:
            # One listing per store per round keeps a large catalog from starving others.
            # Four priority turns, then one oldest-assessment turn independent
            # of sample membership, profitability and ongoing stock churn.
            pickup = None
            branch = False
            if name == 'sportland':
                if not dry_run:
                    pickup = sportland_pickup.take(store, cfg)
                    branch = pickup is not None
                if not pickup:
                    if host_wait(store, name):
                        continue
                    if not dry_run:
                        pickup = sportland_browser.receive(store, cfg)
                    if not pickup and sportland_browser.active(store.db):
                        continue
            item = (store.listing(name, pickup[0].url) if pickup else
                    queue.take(name, pilot_keys, selections % 5 == 4,
                               goat is not None and goat.active))
            if item is None:
                continue
            did_work = True
            selections += 1
            try:
                product = apply_policy(pickup[0] if pickup else store.product(name, item['url']), cfg)
            except (ValueError, TypeError) as error:
                if not branch:
                    store.priced(item, 'invalid_inventory', error, cfg.inventory.retry_minutes * 60)
                continue
            if not _cheap_screen(product, cfg):
                if not branch:
                    store.priced(item, 'not_buyable', None, cfg.inventory.bid_refresh_minutes * 60)
                await asyncio.sleep(0)
                continue
            from .regions import can_price
            if not can_price(product, cfg):
                if not branch:
                    store.priced(item, 'inventory_only', None, cfg.inventory.bid_refresh_minutes * 60)
                await asyncio.sleep(0)
                continue
            scraper = ConfirmingScraper(await pool.get(name), cfg, store)
            started = time.monotonic()
            stats = ScanStats(dry_run)
            if goat is not None:
                goat.begin()
                if not goat.active:
                    goat.observed_status = 'unavailable'
                    goat.observed_error = 'GOAT is temporarily unavailable; StockX continues'
            error, status, profitable = None, 'not_checked', False
            confirmed_opps = []
            stock_pending = False
            try:
                # Do not spend market credits on a shop page that cannot establish stock.
                checked_at = item['stock_checked_at']
                if branch and not sportland_pickup.current(store.db, pickup[1]):
                    continue
                stock_fresh = branch or (checked_at and not item['stock_error'] and
                    0 <= (datetime.now(timezone.utc)-datetime.fromisoformat(checked_at)).total_seconds()
                    < cfg.inventory.stock_refresh_minutes*60 and item['stock_hash'] == digest(product))
                goat_allowed = goat is not None and goat.operations.allowed([code_for(product)])
                no_goat_match = cached_goat_absence(product, cfg, store.db) if goat_allowed else False
                goat_screen = goat_allowed and goat.active and not no_goat_match
                no_routes = unmatched_wait(product, cfg, store.db) if no_goat_match else None
                stock_pending = goat_allowed and goat.active and not stock_fresh and no_routes is None
                if stock_pending:
                    store.request_stock(item)
                if not product.in_stock:
                    if not branch:
                        store.priced(item, 'not_buyable', None, cfg.inventory.bid_refresh_minutes*60)
                    continue
                # GOAT needs an exact stocked size. StockX may still support a sizeless item.
                product_goat = goat if goat_screen and stock_fresh and goat_sized_stock(product) else None
                changed = stock_fresh and item['signal'] in ('price_drop','restock')
                if isinstance(product_goat, ObservedGoat):
                    product_goat.needs_chart = requires_size_chart(product, cfg)
                    product_goat.inventory_signal = changed
                    product_goat.new_listing = item['signal'] == 'new'
                market_room = market_calls < cfg.stockx.market_calls_per_scan and not stock_pending
                if pickup:
                    # Preserve unknown historical rows in inventory, never pass
                    # them to the market matcher as current pickup evidence.
                    product = product.model_copy(update={'sizes': [
                        s for s in product.sizes if s.in_stock is True]})
                opportunities, used = await _evaluate_product(product, cfg, store.db, resolver,
                    provider, scraper, market_room, force_fresh=bool(changed and market_room),
                    goat=product_goat, dry_run=dry_run)
                market_calls += int(used)
                status = goat.observed_status if goat is not None else 'disabled'
                error = goat.observed_error if goat is not None else 'GOAT is not configured'
                if goat is not None and not goat_allowed:
                    status, error = 'pilot_deferred', None
                elif stock_pending:
                    status, error = 'stock_pending', None
                elif no_goat_match:
                    status, error = 'no_match', None
                elif goat_screen and product_goat is None:
                    status, error = 'size_unverified', None
                if status in ('unavailable', 'matched') and not error:
                    error = 'GOAT bid response could not be checked'
                for opp in opportunities:
                    if pickup:
                        evidence = pickup[1]
                        shops = evidence['branches'].get(opp.size_label)
                        if (not shops or opp.size_system.upper() != 'EU' or
                                opp.retail.price != evidence['prices'][opp.size_label] or
                                not sportland_browser.fresh(evidence['at']) or
                                (branch and not sportland_pickup.current(store.db, evidence))):
                            continue
                        from .ghost_stores import SPORTLAND
                        local = [s for s in shops if s in SPORTLAND.values()
                                 or 'Sportland ' + s in SPORTLAND.values()]
                        opp.retail.stock_note = 'Kättesaamine: ' + ', '.join((local or shops)[:5])
                    if (not opp.sizeless and not any(s.label == opp.size_label
                            and s.system.upper() == opp.size_system.upper() and s.in_stock is True
                            for s in opp.retail.sizes)):
                        continue
                    profitable = True
                    confirmed_opps.append(opp)
                    await _maybe_alert(opp, scraper, cfg, store.db, notifier, stats)
                if stats.error:
                    error = stats.error
            except Exception as exc:
                error, status = str(exc)[:300], 'stock_pending' if stock_pending else 'unavailable'
                log.warning('inventory bids %s %s failed: %s', name, product.style_code, error)
            finally:
                failures = getattr(getattr(scraper.scraper, 'fetcher', None), '_given_up', None)
                if isinstance(failures, set) and failures:
                    await pool.discard(name)
            wait = (cfg.inventory.retry_minutes if error else cfg.inventory.hot_bid_minutes
                    if profitable else cfg.inventory.bid_refresh_minutes) * 60
            if status == 'stock_pending':
                wait = cfg.inventory.retry_minutes * 60
            if status == 'no_match':
                negative_wait = unmatched_wait(product, cfg, store.db)
                if negative_wait is not None:
                    wait = negative_wait
            if not error and not profitable and status in ('available', 'no_offer', 'no_match'):
                market_wait = cached_market_wait(product, cfg, store.db)
                if market_wait is not None:
                    # An already-due cache retains the usual queue interval;
                    # missing/error data never acquires a cold-book deadline.
                    wait = max(wait, market_wait)
                if near_profit(product, cfg, store.db):
                    wait = min(wait, cfg.inventory.near_refresh_minutes * 60)
            if not dry_run and (profitable or item['profitable']):
                wait = followup_seconds(cfg, store.db, item, confirmed_opps, stats.alerts_sent, error, wait)
            if not branch:
                store.priced(item, status, error, wait, profitable)
            if pickup:
                if not branch and (profitable or stats.error):
                    # Obtain a fresh page for a hot followup or failed delivery.
                    with store.db.conn:
                        store.db.conn.execute("""UPDATE inventory_state SET
                            next_stock_at=min(next_stock_at,next_bid_at)
                            WHERE retailer=? AND url=? AND revision=?""",
                            (name, product.url, item['revision']))
                    if stats.error:
                        store.retry_confirmation(name, product.url, now())
                if branch and stats.error:
                    store.retry_confirmation(name, product.url, now())
                channel = 'branch' if branch else 'browser'
                store.db.kv_set(f'sportland:{channel}:priced', json.dumps(dict(
                    at=now(), sku=product.style_code, sizes=len(product.sizes),
                    profitable=profitable, delivered=stats.alerts_sent, status=status)))
                log.info('Sportland %s %s: %d sizes, %s, %d alerts delivered',channel,
                         product.style_code, len(product.sizes), status, stats.alerts_sent)
            store.db.kv_set('scanner_heartbeat', now())
            store.db.kv_set('inventory:last_bid_progress', json.dumps({
                'at': now(), 'retailer': name, 'sku': product.style_code, 'goat_status': status,
                'alerts_sent': stats.alerts_sent, 'error': error,
                'elapsed_seconds': round(time.monotonic()-started, 3)}))
            processed += 1
            delivered += stats.alerts_sent
            profitable_count += int(profitable)
            pending_count += int(status == 'stock_pending')
            if stats.alerts_sent or time.monotonic() - last_summary >= 300:
                log.info('Live pricing %s: %d profitable listings, %d waiting for stock, %d alerts delivered',
                         ','.join(names), profitable_count, pending_count, delivered)
                delivered = profitable_count = pending_count = 0
                last_summary = time.monotonic()
            await asyncio.sleep(0)
            if processed >= cfg.inventory.market_batch:
                # An explicit bounded batch, with the same global daily budget
                # and request pacing as the scanner. Catalog caps reset per batch.
                await asyncio.sleep(cfg.inventory.idle_seconds)
                resolver.resolutions_this_scan = resolver.gtin_lookups_this_scan = 0
                processed = market_calls = 0
        cursor = (cursor + 1) % max(1, len(names))
        if once:
            return
        if not did_work:
            await asyncio.sleep(cfg.inventory.idle_seconds)


def recheck_ballzy_adidas(cfg, store):
    """Wake promising legacy rows once. Only normal live checks can alert."""
    marker = 'inventory:ballzy_uk:v1'
    db = store.db
    if db.kv_get(marker):
        return
    urls = []
    for row in db.conn.execute("""SELECT r.url FROM retail_products r
            JOIN inventory_state i USING(retailer,url)
            WHERE r.retailer='ballzy' AND lower(trim(r.brand)) LIKE 'adidas%'
              AND r.in_stock=1 AND i.stock_error IS NULL AND i.bid_error IS NULL
              AND EXISTS(SELECT 1 FROM stockx_products x
                         WHERE x.cache_key=i.product_key AND x.found=1)"""):
        try:
            p = apply_policy(store.product('ballzy', row['url']), cfg)
            if any(s.uk_size and s.in_stock is True for s in p.sizes) and near_profit(p, cfg, db):
                urls.append((p.url,))
        except (ValueError, TypeError):
            continue
    with db.conn:
        db.conn.executemany("""UPDATE inventory_state SET next_stock_at=''
            WHERE retailer='ballzy' AND url=? AND stock_error IS NULL AND bid_error IS NULL""", urls)
        db.conn.executemany("""INSERT OR IGNORE INTO inventory_rechecks VALUES ('ballzy',?,?)""",
                            [(url, now()) for url, in urls])
        db.conn.execute('INSERT OR REPLACE INTO kv VALUES (?,?)', (marker, str(len(urls))))
    log.info('Ballzy Adidas: queued %d stock confirmations after size correction', len(urls))


async def run_inventory_loop(cfg, db, notifier, retailer_filter=None, dry_run=False):
    """No long crawl can prevent stock refreshes or bid checks from progressing."""
    from .cli import _build_stockx
    from .config import Secrets
    from .goat.client import PacketClient
    names = [n for n, rc in cfg.retailers.items() if rc.enabled and n in SUPPORTED
             and (retailer_filter is None or n == retailer_filter)]
    if not names:
        raise ValueError('No supported pickup retailers enabled')
    db.robots_cache = {}
    store = InventoryStore(db)
    store.seed(names)
    if not dry_run:
        store.update_market_keys(names)
        store.track_missing(names)
        if cfg.inventory.enabled and 'ballzy' in names and cfg.retailers['ballzy'].mode == 'live':
            recheck_ballzy_adidas(cfg, store)
    sync_pricing_policy(cfg, store)
    secrets = Secrets()
    market_cfg = cfg.model_copy(deep=True)
    # Respect shared product caches and the configured negative-catalog lifetime.
    client, resolver, provider = _build_stockx(market_cfg, secrets, db)
    provider = CoalescingProvider(provider)
    goat = (ObservedGoat(PacketClient(secrets.packet_api_key, db, market_cfg.goat), db, market_cfg.goat)
            if secrets.packet_configured and market_cfg.goat.enabled else None)
    if goat and market_cfg.alias.enabled and 'sportland' in names and not dry_run:
        store.wake_unpriced_books()

    def retry_contention(error, worker):
        code = getattr(error, "sqlite_errorcode", None)
        busy = (code is not None and (code & 0xff) in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})
        if not isinstance(error, sqlite3.OperationalError) or not (
                busy or str(error).lower() in {"database is locked", "database table is locked"}):
            return False
        db.conn.rollback()
        log.warning("inventory %s temporarily blocked by SQLite; retrying", worker)
        return True

    async def catalogs(name):
        while True:
            try:
                wait = host_wait(store, name)
                if wait:
                    record_pause(store, name)
                    await asyncio.sleep(min(60, wait))
                    continue
                if name == 'sportland' and sportland_browser.active(db):
                    await asyncio.sleep(15)
                    continue
                recovery = sportland_recovery_wait(store, name)
                if recovery:
                    await asyncio.sleep(recovery)
                    continue
                await sync_catalog(name, cfg, store)
            except Exception as error:
                if retry_contention(error, "catalog " + name):
                    await asyncio.sleep(cfg.inventory.idle_seconds)
                    continue
                log.exception('inventory catalog %s failed; retaining last known facts', name)
            await asyncio.sleep(cfg.retailers[name].scan_interval_minutes * 60)

    async def stocks(name):
        pool = ScraperPool(cfg, store)
        batches = 0
        try:
            while True:
                try:
                    wait = host_wait(store, name)
                    if wait:
                        await asyncio.sleep(min(60, wait))
                        continue
                    if name == 'sportland' and sportland_browser.active(db):
                        await asyncio.sleep(15)
                        continue
                    recovering = sportland_recovery_wait(store, name)
                    scraper = await pool.get(name)
                    limit = min(12, scraper.detail_batch_size) if recovering else None
                    checked = await refresh_stock(name, cfg, store, scraper, limit=limit,
                                                  fair=not recovering and batches % 5 == 4)
                    if recovering:
                        log.info('Sportland recovery stock check confirmed %d listings', checked)
                    if name == 'sportland' and host_wait(store, name):
                        record_pause(store, name)
                    batches += 1
                    entry = pool.items.get(name)
                    failures = getattr(getattr(entry[1], 'fetcher', None), '_given_up', None) if entry else None
                    if isinstance(failures, set) and failures:
                        await pool.discard(name)
                        if not checked and name != 'sportland':
                            # Several requests in a row went unanswered. The same
                            # pages are still due, so do not ask again at once.
                            await asyncio.sleep(NO_ANSWER_S)
                            continue
                    if recovering:
                        await asyncio.sleep(max(30, cfg.inventory.idle_seconds))
                        continue
                except Exception as error:
                    if not retry_contention(error, "stock " + name):
                        log.exception('inventory stock %s failed; retrying', name)
                        await pool.discard(name)
                await asyncio.sleep(cfg.inventory.idle_seconds)
        finally:
            await pool.close()

    source = db.conn.execute('PRAGMA database_list').fetchone()[2]

    def summary_from_disk():
        from pathlib import Path
        with closing(sqlite3.connect(Path(source).as_uri() + '?mode=ro', uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            return inventory_summary(reader)

    def funnel_from_disk():
        from .funnel import read
        return read(source, cfg)

    async def health():
        next_prune = next_funnel = 0
        while True:
            try:
                summary = (await asyncio.to_thread(summary_from_disk) if source
                           else inventory_summary(db.conn))
                db.kv_set('inventory:progress', json.dumps(summary))
                db.kv_set('inventory:worker_heartbeat', now())
                db.prune_diagnostics_batch(cfg.retention.market_history_days, cfg.retention.scan_log_days)
                if time.monotonic() >= next_prune:
                    store.prune(cfg.retention.scan_log_days)
                    next_prune = time.monotonic() + 600
                if source and not dry_run and time.monotonic() >= next_funnel:
                    next_funnel = time.monotonic() + 900
                    try:
                        db.kv_set('inventory:funnel', json.dumps(await asyncio.to_thread(funnel_from_disk)))
                    except (ValueError, TypeError, KeyError) as error:
                        # A report must never stop stock or bid work.
                        log.warning('Listing funnel unavailable (%s)', type(error).__name__)
            except sqlite3.OperationalError as error:
                if not retry_contention(error, "health"):
                    raise
            await asyncio.sleep(30)

    async def prices(name, local_goat):
        while True:
            try:
                await price_inventory(market_cfg, store, resolver, provider, local_goat, notifier, [name],
                                      dry_run=dry_run)
                return
            except sqlite3.OperationalError as error:
                if not retry_contention(error, "prices"):
                    raise
                await asyncio.sleep(cfg.inventory.idle_seconds)

    try:
        # Observer status is per worker; transport, leases, quote cache and
        # accounting remain shared. A slow retailer/StockX read cannot hold
        # every other store's bid queue behind it.
        from .regions import live_bid_retailers
        live_shops = live_bid_retailers(market_cfg)
        price_names = [name for name in names if name in live_shops]
        workers = {name: (ObservedGoat(goat.client, db, market_cfg.goat) if goat else None)
                   for name in price_names}
        extra = []
        if ('sportland' in live_shops and 'sportland' in names and not dry_run
                and not retailer_filter and cfg.execution_country == "EE"
                and not cfg.operator_profile_id and os.environ.get("ARB_HOSTED_PICKUP") == "1"):
            if notifier is not None:
                sportland_pickup.enable(db)
                if getattr(db, "share_sportland_pickups", False) is True:
                    log.info("Sportland branch pricing ready, evidence expires after %d seconds",
                             sportland_browser.MAX_AGE)
            if os.environ.get("ARB_SPORTLAND_KUST", "1") == "1":
                from .sportland_kust import run as run_sportland_kust
                extra.append(run_sportland_kust(cfg))
                from .sportland_leads import run as run_sportland_leads, run_checks
                extra.append(run_sportland_leads(market_cfg, db, provider, notifier))
                extra.append(run_checks(market_cfg, db, provider,
                    GoatMarket(goat.client, db, market_cfg.goat) if goat else None))
        if (cfg.inventory.style_watch and not dry_run and not retailer_filter
                and cfg.execution_country == "EE" and not cfg.operator_profile_id):
            from .style_watch import run_style_watch
            extra.append(run_style_watch(market_cfg, db, resolver, provider,
                                         goat.client if goat else None, notifier))
        if (cfg.sourcing.enabled and not dry_run and not retailer_filter
                and cfg.execution_country == "EE" and not cfg.operator_profile_id):
            from .sourcing_worker import run_sourcing
            market = GoatMarket(goat.client, db, market_cfg.goat) if goat else None
            extra.append(run_sourcing(market_cfg, db, resolver, provider, market,
                                      alerts_enabled=notifier is not None))
        await asyncio.gather(*extra, *(catalogs(n) for n in names), *(stocks(n) for n in names),
                             *(prices(n, workers[n]) for n in price_names), health())
    finally:
        await client.close()
        if goat is not None:
            await goat.close()
