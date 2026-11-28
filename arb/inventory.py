"""Independent catalog, size-stock and marketplace workers for the live stock list."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from datetime import datetime, timezone

from .goat.market import GoatMarket
from .inventory_store import InventoryStore, inventory_summary, now
from .retail import apply_policy, same_identity, valid_price
from .retailers import create_scraper

log = logging.getLogger(__name__)
SUPPORTED = frozenset({'sportland', 'ballzy', 'teamsport', 'reede'})
HOSTS = {'sportland':'sportland.ee','ballzy':'ballzy.eu',
         'teamsport':'www.teamsport.ee','reede':'reede.ee'}


def host_wait(store, name):
    return max(0, store.db.retailer_host_cooldown(HOSTS[name]) - time.time())


class ConfirmingScraper:
    def __init__(self, scraper, cfg, store):
        self.scraper, self.cfg, self.store = scraper, cfg, store

    async def enrich(self, product):
        result = await self.scraper.enrich(product)
        if (result is not None and result.price_verified and same_identity(product, result)
                and valid_price(result, self.cfg)):
            self.store.detail(result, self.cfg.inventory.stock_refresh_minutes * 60)
        return result

    async def close(self):
        await self.scraper.close()


class ObservedGoat(GoatMarket):
    """Keep no-match, no-bid and failed requests distinct in the work queue."""
    def begin(self):
        self.observed_status = 'not_checked'
        self.observed_error = None

    async def resolve(self, product, codes):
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
        return result, live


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
            if product.price_verified:
                store.detail(product, cfg.inventory.stock_refresh_minutes * 60)
            count += 1
            if count % 25 == 0:
                db.kv_set('scanner_heartbeat', now())
        failures = getattr(scraper.fetcher, 'failures', [])
        status = ('partial' if count else 'blocked') if failures else ('success' if count else 'empty')
        db.kv_set(f'scan_status:{name}', status)
        db.kv_set(f'scan_error:{name}', '; '.join(failures[-3:]))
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


async def refresh_stock(name, cfg, store, scraper=None, limit=None):
    scraper = scraper or create_scraper(name, cfg.retailers[name], store.db)
    items = store.due_stock(name, limit or cfg.inventory.stock_batch)
    checked = 0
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
            results = await scraper.enrich_many(products)
        except Exception as error:
            for item in items:
                store.stock_failed(name, item['url'], error, cfg.inventory.retry_minutes * 60)
            return 0
        for old, confirmed in results:
            if confirmed is None and host_wait(store, name):
                break  # host refusal is not a separate failed check of every queued item
            try:
                if (confirmed is None or not confirmed.price_verified
                        or not same_identity(old, confirmed) or not valid_price(confirmed, cfg)):
                    raise ValueError('Current price/stock/identity could not be confirmed')
                store.detail(confirmed, cfg.inventory.stock_refresh_minutes * 60)
                checked += 1
            except Exception as error:
                store.stock_failed(name, old.url, error, cfg.inventory.retry_minutes * 60)
            store.db.kv_set('scanner_heartbeat', now())
        return checked
    finally:
        await scraper.close()


async def price_inventory(cfg, store, resolver, provider, goat, notifier, names,
                          *, once=False, dry_run=False):
    from .scanner import (_cheap_screen, _evaluate_product, _maybe_alert, ScanStats)
    cursor = 0
    selections = 0
    processed, market_calls = 0, 0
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
            items = store.due_bids(name, 1, preferred_keys=pilot_keys,
                                   fair=selections % 5 == 4)
            if not items:
                continue
            did_work = True
            item = items[0]
            selections += 1
            try:
                product = apply_policy(store.product(name, item['url']), cfg)
            except (ValueError, TypeError) as error:
                store.priced(item, 'invalid_inventory', error, cfg.inventory.retry_minutes * 60)
                continue
            if not _cheap_screen(product, cfg):
                store.priced(item, 'not_buyable', None, cfg.inventory.bid_refresh_minutes * 60)
                continue
            scraper = ConfirmingScraper(create_scraper(name, cfg.retailers[name], store.db), cfg, store)
            stats = ScanStats(dry_run)
            if goat is not None:
                goat.begin()
                if not goat.active:
                    goat.observed_status = 'unavailable'
                    goat.observed_error = 'GOAT is temporarily unavailable; StockX continues'
            error, status, profitable = None, 'not_checked', False
            try:
                # Do not spend market credits on a shop page that cannot establish stock.
                checked_at = item['stock_checked_at']
                stock_fresh = (checked_at and not item['stock_error'] and
                    (datetime.now(timezone.utc)-datetime.fromisoformat(checked_at)).total_seconds()
                    < cfg.inventory.stock_refresh_minutes*60)
                goat_allowed = goat is not None and goat.operations.allowed([product.style_code])
                goat_screen = goat_allowed and goat.active
                if goat_screen and not stock_fresh:
                    if host_wait(store, name):
                        store.priced(item, 'stock_unverified', 'Shop cooldown; no market credit spent',
                                     cfg.inventory.retry_minutes*60)
                        continue
                    confirmed = await scraper.enrich(product)
                    if (confirmed is None or not confirmed.price_verified or not same_identity(product, confirmed)
                            or not valid_price(confirmed, cfg)):
                        store.priced(item, 'stock_unverified', 'Shop price/stock unavailable; no market credit spent',
                                     cfg.inventory.retry_minutes*60)
                        continue
                    product = apply_policy(confirmed, cfg)
                    item = store.state(name, item['url'])
                if not product.in_stock:
                    store.priced(item, 'not_buyable', None, cfg.inventory.bid_refresh_minutes*60)
                    continue
                # GOAT needs an exact stocked size. StockX may still support a sizeless item.
                product_goat = goat if goat_screen and any(s.in_stock is True for s in product.sizes) else None
                opportunities, used = await _evaluate_product(product, cfg, store.db, resolver,
                    provider, scraper, market_calls < cfg.stockx.market_calls_per_scan,
                    force_fresh=False, goat=product_goat, dry_run=dry_run)
                market_calls += int(used)
                status = goat.observed_status if goat is not None else 'disabled'
                error = goat.observed_error if goat is not None else 'GOAT is not configured'
                if goat is not None and not goat_allowed:
                    status, error = 'pilot_deferred', None
                elif goat_screen and product_goat is None:
                    status, error = 'size_unverified', None
                if status in ('unavailable', 'matched') and not error:
                    error = 'GOAT bid response could not be checked'
                for opp in opportunities:
                    if (not opp.sizeless and not any(s.label == opp.size_label
                            and s.system.upper() == opp.size_system.upper() and s.in_stock is True
                            for s in opp.retail.sizes)):
                        continue
                    profitable = True
                    await _maybe_alert(opp, scraper, cfg, store.db, notifier, stats)
                if stats.error:
                    error = stats.error
            except Exception as exc:
                error, status = str(exc)[:300], 'unavailable'
                log.warning('inventory bids %s %s failed: %s', name, product.style_code, error)
            finally:
                await scraper.close()
            wait = (cfg.inventory.retry_minutes if error else cfg.inventory.hot_bid_minutes
                    if profitable else cfg.inventory.bid_refresh_minutes) * 60
            store.priced(item, status, error, wait, profitable)
            store.db.kv_set('scanner_heartbeat', now())
            store.db.kv_set('inventory:last_bid_progress', json.dumps({
                'at': now(), 'retailer': name, 'sku': product.style_code, 'goat_status': status,
                'alerts_sent': stats.alerts_sent, 'error': error}))
            processed += 1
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


async def run_inventory_loop(cfg, db, notifier, retailer_filter=None, dry_run=False):
    """No long crawl can prevent stock refreshes or bid checks from progressing."""
    from .cli import _build_stockx
    from .config import Secrets
    from .goat.client import PacketClient
    names = [n for n, rc in cfg.retailers.items() if rc.enabled and n in SUPPORTED
             and (retailer_filter is None or n == retailer_filter)]
    if not names:
        raise ValueError('No supported pickup retailers enabled')
    store = InventoryStore(db)
    store.seed(names)
    secrets = Secrets()
    market_cfg = cfg.model_copy(deep=True)
    # Respect shared product caches and the configured negative-catalog lifetime.
    client, resolver, provider = _build_stockx(market_cfg, secrets, db)
    goat = (ObservedGoat(PacketClient(secrets.packet_api_key, db, market_cfg.goat), db, market_cfg.goat)
            if secrets.packet_configured and market_cfg.goat.enabled else None)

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
                    db.kv_set(f'scan_status:{name}', 'blocked')
                    db.kv_set(f'scan_error:{name}', 'Shop cooldown; existing inventory retained')
                    await asyncio.sleep(min(60, wait))
                    continue
                await sync_catalog(name, cfg, store)
            except Exception as error:
                if retry_contention(error, "catalog " + name):
                    await asyncio.sleep(cfg.inventory.idle_seconds)
                    continue
                log.exception('inventory catalog %s failed; retaining last known facts', name)
            await asyncio.sleep(cfg.retailers[name].scan_interval_minutes * 60)

    async def stocks(name):
        while True:
            try:
                wait = host_wait(store, name)
                if wait:
                    await asyncio.sleep(min(60, wait))
                    continue
                await refresh_stock(name, cfg, store)
            except Exception as error:
                if not retry_contention(error, "stock " + name):
                    log.exception('inventory stock %s failed; retrying', name)
            await asyncio.sleep(cfg.inventory.idle_seconds)

    async def health():
        while True:
            try:
                db.kv_set('inventory:progress', json.dumps(inventory_summary(db.conn)))
                db.kv_set('inventory:worker_heartbeat', now())
                store.prune(cfg.retention.scan_log_days)
            except sqlite3.OperationalError as error:
                if not retry_contention(error, "health"):
                    raise
            await asyncio.sleep(30)

    async def prices():
        while True:
            try:
                await price_inventory(market_cfg, store, resolver, provider, goat, notifier, names,
                                      dry_run=dry_run)
                return
            except sqlite3.OperationalError as error:
                if not retry_contention(error, "prices"):
                    raise
                await asyncio.sleep(cfg.inventory.idle_seconds)

    try:
        await asyncio.gather(*(catalogs(n) for n in names), *(stocks(n) for n in names),
                             prices(), health())
    finally:
        await client.close()
        if goat is not None:
            await goat.close()
