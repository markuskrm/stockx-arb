"""Offline regressions for the large live catalog and concurrent pickup worker."""
import asyncio
from contextlib import closing
from datetime import datetime, timezone, timedelta
import sqlite3
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.dashboard import monitor_stats, collect_stats, collect_inventory
from arb.db import Database
from arb.inventory import BidQueue, CoalescingProvider, refresh_stock
from arb.inventory_store import InventoryStore
from arb.models import MarketData
from arb.retailers.base import PoliteFetcher
from arb.retailers.ballzy import BallzyScraper
from arb.retailers.sportland import SportlandScraper


@pytest.fixture
def inventory(tmp_path):
    with closing(Database(tmp_path / 'state#scanner.db')) as db:
        yield InventoryStore(db)


def shoe(n):
    return fixtures.retail_products()[1].model_copy(update={'url': f'https://ballzy.eu/item-{n:03d}'})


def test_waiting_uses_no_bid_turn_and_wakes_on_detail_or_price_drop(inventory):
    p = shoe(1)
    inventory.catalog(p)
    inventory.detail(p, 0)
    for action in ('detail', 'price_drop'):
        item = inventory.state('ballzy', p.url)
        inventory.request_stock(item)
        inventory.priced(item, 'stock_pending', None, -1)
        assert not inventory.due_bids('ballzy', 10, wait_for_stock=True)
        assert inventory.due_bids('ballzy', 1)  # StockX remains independent when Alias is off
        if action == 'detail':
            inventory.detail(p, 3600)
        else:
            inventory.catalog(p.model_copy(update={'price': p.price - 2}))
        assert inventory.due_bids('ballzy', 1, wait_for_stock=True)[0]['url'] == p.url


def test_batch_rechecks_deadlines_revisions_and_signal(inventory):
    for i in range(40):
        inventory.catalog(shoe(i))
    queue = BidQueue(inventory)
    selected = queue.take('ballzy', [], False, True)
    assert selected['url'] == shoe(0).url
    inventory.priced(selected, 'no_match', None, 3600)
    inventory.priced(inventory.state('ballzy', shoe(1).url), 'no_offer', None, 3600)
    p = shoe(2)
    revision = inventory.state('ballzy', p.url)['revision']
    inventory.catalog(p.model_copy(update={'price': p.price - 1}))
    row = queue.take('ballzy', [], False, True)
    assert row['url'] == p.url and row['signal'] == 'price_drop' and row['revision'] == revision + 1


def test_retry_slots_respect_cooldowns_and_preserve_healthy_work(inventory):
    for i in range(10):
        inventory.catalog(shoe(i))
    inventory.stock_failed('ballzy', shoe(9).url, 'network', -10)
    inventory.stock_failed('ballzy', shoe(8).url, 'network', 3600)
    rows = inventory.due_stock('ballzy', 4, fair=True)
    assert rows[0]['stock_error'] is None
    assert shoe(9).url in {r['url'] for r in rows}
    assert shoe(8).url not in {r['url'] for r in rows}
    assert len({r['url'] for r in rows}) == 4


def test_missed_confirmation_gets_one_retry_without_changing_stock_or_deadline(inventory):
    from arb.inventory import ConfirmingScraper
    for i in range(10):
        inventory.catalog(shoe(i))
    p = shoe(9)
    inventory.stock_failed('ballzy', p.url, 'network', 3600)
    before = dict(inventory.state('ballzy', p.url))
    scraper = AsyncMock()
    scraper.enrich.return_value = None
    assert asyncio.run(ConfirmingScraper(scraper, AppConfig(), inventory).enrich(p)) is None
    assert dict(inventory.state('ballzy', p.url)) == before
    assert p.url not in [r['url'] for r in inventory.due_stock('ballzy', 4)]
    with inventory.db.conn as c:
        c.execute("UPDATE inventory_state SET next_stock_at='' WHERE url=?", (p.url,))
    assert inventory.due_stock('ballzy', 4)[1]['url'] == p.url
    inventory.detail(p, 3600)
    assert not c.execute('SELECT 1 FROM inventory_rechecks').fetchone()
    assert not inventory.retry_confirmation('ballzy', p.url, '2026-01-01')
    assert not c.execute('SELECT 1 FROM opportunities').fetchone()


def test_recent_catalog_transient_retry_precedes_missing_and_retired_urls(inventory):
    for i in range(10):
        inventory.catalog(shoe(i))
    for i, err in [(7, 'HTTP 404: missing'), (8, 'network'), (9, 'network')]:
        inventory.stock_failed('ballzy', shoe(i).url, err, -30)
    with inventory.db.conn as c:
        c.execute("UPDATE inventory_state SET catalog_seen_at=NULL WHERE url=?", (shoe(8).url,))
    batch = inventory.due_stock('ballzy', 6)
    assert batch[0]['stock_error'] is None
    assert [r['url'] for r in batch if r['stock_error']] == [shoe(9).url]


def test_robots_timeout_does_not_poison_a_batch(inventory):
    async def run():
        cfg = AppConfig(retailers={'ballzy': RetailerConfig()})
        scraper = BallzyScraper(cfg.retailers['ballzy'], inventory.db)
        for i in range(3):
            inventory.catalog(shoe(i))
        try:
            scraper.fetcher._http.get = AsyncMock(side_effect=httpx.ReadTimeout("offline"))
            assert await refresh_stock('ballzy', cfg, inventory, scraper) == 0
            scraper.fetcher._http.get.assert_awaited_once()
            assert inventory.db.conn.execute(
                'SELECT count(*) FROM inventory_state WHERE stock_error IS NOT NULL').fetchone()[0] == 0
        finally:
            await scraper.close()
    asyncio.run(run())


def test_robots_cache_still_honors_paths_and_later_host_refusal(inventory):
    async def run():
        inventory.db.robots_cache = {}
        a, b = [PoliteFetcher(0, inventory.db) for _ in range(2)]
        try:
            a._http.get = AsyncMock(side_effect=[httpx.Response(200, text="User-agent: *\nDisallow: /hidden"),
                                                 httpx.Response(200, text='page')])
            b._http.get = AsyncMock(return_value=httpx.Response(403))
            assert await a.get('https://mock.test/start') == 'page'
            assert await b.get('https://mock.test/hidden') is None
            b._http.get.assert_not_awaited()
            assert await b.get('https://mock.test/product') is None
            assert await a.get('https://mock.test/other') is None
            assert a._http.get.await_count == 2
        finally:
            await a.close()
            await b.close()
    asyncio.run(run())


def test_ghost_open_and_empty_prune_do_not_need_a_writer(inventory):
    db = inventory.db
    path = db.conn.execute('pragma database_list').fetchone()[2]
    with closing(sqlite3.connect(path)) as writer:
        writer.execute('BEGIN IMMEDIATE')
        db.conn.execute('PRAGMA busy_timeout=1')
        inventory.prune()
        db.prune_diagnostics_batch(90, 90)
        with closing(Database.open_worker(path)) as worker:
            assert not worker.conn.in_transaction
            assert worker.kv_get('packet:finds_initialized') == '1'


def test_retention_bounded_and_latest_market_untouched(inventory):
    db = inventory.db
    old = datetime.now(timezone.utc) - timedelta(days=95)
    db.put_market_batch('p', [MarketData(variant_id=str(i), fetched_at=old) for i in range(4)])
    db.put_market_data('p', MarketData(variant_id='0', highest_bid=150))
    db.prune_diagnostics_batch(90, 90, limit=2)
    assert db.conn.execute('SELECT count(*) FROM market_history').fetchone()[0] == 3
    assert db.get_market_snapshot('0', 5).highest_bid == 150
    assert db.conn.execute('SELECT count(*) FROM market_snapshots').fetchone()[0] == 4


def test_monitor_fields_match_dashboard_and_inventory_is_paginated(inventory):
    db = inventory.db
    cfg = AppConfig(db_path=db.conn.execute('pragma database_list').fetchone()[2],
                    retailers={'ballzy': RetailerConfig()})
    for i in range(5):
        inventory.catalog(shoe(i))
    db.put_market_data('p', MarketData(variant_id='a', highest_bid=120))
    db.kv_set('scan_status:ballzy', 'partial')
    db.kv_set('packet:last_price_success_at', datetime.now(timezone.utc).isoformat())
    stats, monitor = collect_stats(cfg), monitor_stats(cfg)
    assert monitor['retailers'] == stats['retailers']
    assert stats['market']['fresh'] == monitor['market']['fresh'] == 1
    assert stats['goat']['last_success_at'] == monitor['goat']['last_success_at']
    page = collect_inventory(cfg, {'limit':['2'], 'offset':['2'], 'q':[shoe(0).style_code]})
    assert [r['url'] for r in page['items']] == [shoe(i).url for i in (2,3)]


def test_coalescing_cache_releases_old_books_and_locks():
    async def run():
        source = AsyncMock()
        source.get_market_data.return_value = {'v': MarketData(variant_id='v')}
        provider = CoalescingProvider(source)
        for i in range(80):
            await provider.get_market_data(i)
        assert len(provider.recent) <= 32 and not provider.locks
    asyncio.run(run())


@pytest.mark.parametrize('name,sku', [('Puma Nitro', '311521_01'), ('Saucony Shadow','S70747_3')])
def test_sportland_exact_color_survives_detail_confirmation(name, sku):
    scraper = object.__new__(SportlandScraper)
    item = dict(sku=sku, name=name, url_key='product', stock_status='IN_STOCK',
                __typename='SimpleProduct', price_range={'minimum_price': {
                    'final_price': {'value': 55, 'currency': 'EUR'}}})
    p = scraper._product_from_item(item)
    assert scraper._enrich_item(p, item).price_verified
    assert scraper._enrich_item(p, dict(item, sku=sku+'1')) is None
