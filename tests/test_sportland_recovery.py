"""Verify recovery and alert delivery entirely on an in-memory transport."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, Secrets
from arb.db import Database
from arb.inventory import (ConfirmingScraper, cooldown_message, host_wait, price_inventory,
                           refresh_stock, run_inventory_loop, sportland_recovery_wait)
from arb.inventory_store import InventoryStore, now
from arb.notify import DiscordNotifier
from arb.retailers.sportland import SportlandScraper
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider


@pytest.fixture
def shop(monkeypatch):
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    store = InventoryStore(db)
    cfg = AppConfig(retailers={'sportland': RetailerConfig(request_delay_seconds=0)})
    p = fixtures.retail_products()[0].model_copy(update={
        'retailer': 'sportland', 'url': 'https://sportland.ee/product/jordan_hq2010_005',
        'retailer_sku': 'HQ2010_005', 'price_verified': False, 'sizes': []})
    store.catalog(p)
    store.request_stock(store.state(p.retailer, p.url))
    store.retry_confirmation(p.retailer, p.url, now())
    routes = {}
    factory = httpx.AsyncClient

    def handle(req):
        return routes[req.url.host, req.url.path](req)

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, 'AsyncClient', lambda **kw: factory(transport=transport, **kw))
    routes['sportland.ee', '/robots.txt'] = lambda req: httpx.Response(200, text='User-agent: *\nAllow: /\n')
    try:
        yield cfg, store, p, routes
    finally:
        db.close()


def product():
    return {'url_key': 'jordan_hq2010_005', 'sku': 'HQ2010_005', 'name': 'Air Jordan 1 Low Se',
            'stock_status': 'IN_STOCK', '__typename': 'ConfigurableProduct',
            'price_range': {'minimum_price': {'final_price': {'value': 79, 'currency': 'EUR'}}},
            'configurable_options': [{'attribute_code': 'footwear_size',
                                      'values': [{'label': '42', 'value_index': 40}]}],
            'variants': [{'product': {'footwear_size': '40', 'sku': 'child',
                                      'stock_status': 'IN_STOCK'}}]}


def test_refusal_then_stock_pricing_confirmation_and_single_delivery(shop):
    cfg, store, p, routes = shop
    db = store.db
    seen, sent = [], []
    allow = routes['sportland.ee', '/robots.txt']

    def refuse(req):
        seen.append('refused')
        return httpx.Response(403, headers={'Retry-After': '7200', 'CF-Ray': '1234567890abcdef-AMS'})

    def graphql(req):
        seen.append('batch' if 'pageSize:' in req.url.params['query'] else 'confirmation')
        return httpx.Response(200, json={'data': {'products': {'items': [product()]}}})

    def accept(req):
        sent.append(json.loads(req.content)['content'])
        return httpx.Response(204)

    routes['sportland.ee', '/robots.txt'] = refuse
    routes['sportland.ee', '/graphql'] = graphql
    routes['discord.com', '/api/webhooks/fixture/fake'] = accept

    async def scenario():
        notifier = DiscordNotifier(Secrets(_env_file=None, discord_webhook_url=
                                    'https://discord.com/api/webhooks/fixture/fake'))
        args = (cfg, store, CatalogResolver(None, db, 3), FixtureProvider(fixtures.market_data()),
                None, notifier, ['sportland'])
        try:
            initial = dict(store.state(p.retailer, p.url))
            assert await refresh_stock('sportland', cfg, store) == 0
            assert host_wait(store, 'sportland') > 7190
            assert not host_wait(store, 'ballzy')
            assert 'HTTP 403 on robots.txt' in cooldown_message(store, 'sportland')
            assert json.loads(db.kv_get('sportland:last_refusal'))['ray'] == '1234567890abcdef-AMS'
            assert await refresh_stock('sportland', cfg, store) == 0
            await price_inventory(*args, once=True)
            assert dict(store.state(p.retailer, p.url)) == initial
            assert db.conn.execute('SELECT count(*) FROM inventory_rechecks').fetchone()[0] == 1
            assert seen == ['refused'] and sent == []

            # Only the test database advances to the end of the quiet period,
            # and to a daily browser attempt that found the shop open again.
            db.kv_set('sportland:refusal_streak', '0')
            db.kv_set('retailer:host:sportland.ee', json.dumps({'until': time.time() - 1}))
            routes['sportland.ee', '/robots.txt'] = allow
            assert 0 < sportland_recovery_wait(store, 'sportland') < 90
            assert not sportland_recovery_wait(store, 'teamsport')
            assert await refresh_stock('sportland', cfg, store, limit=12) == 1
            assert not db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()
            assert store.state(p.retailer, p.url)['goat_status'] == 'stock_ready'
            await price_inventory(*args, once=True)
            assert seen == ['refused', 'batch', 'confirmation']
            assert len(sent) == 1 and p.url in sent[0] and '42' in sent[0]
            with db.conn:
                db.conn.execute("UPDATE inventory_state SET next_bid_at=''")
            await price_inventory(*args, once=True)
            assert seen[-2:] == ['confirmation', 'confirmation']
            assert len(sent) == 1
            assert db.conn.execute('SELECT count(*) FROM opportunities').fetchone()[0] == 1
        finally:
            await notifier.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('reply', [
    'invalid', 'null', '{"data":{"products":null}}',
    '{"errors":[{"message":"Internal server error"}],"data":{"products":{"items":[]}}}',
    '{"data":{"products":{"items":{}}}}',
    '{"data":{"products":{"items":[null,{}]}}}',
    '{"errors":[{"path":["products"]}],"data":{"products":{"items":[{"url_key":"x"}]}}}',
])
def test_unavailable_batch_preserves_all_rechecks_and_stock(shop, reply):
    cfg, store, p, routes = shop
    for i in range(39):
        other = p.model_copy(update={'url': p.url + str(i)})
        store.catalog(other)
        store.retry_confirmation(other.retailer, other.url, now())
    routes['sportland.ee', '/graphql'] = lambda req: httpx.Response(200, text=reply)
    assert asyncio.run(refresh_stock('sportland', cfg, store)) == 0
    assert 110 < host_wait(store, 'sportland') <= 120
    assert store.db.conn.execute('SELECT count(*) FROM inventory_rechecks').fetchone()[0] == 40
    assert not store.db.conn.execute('SELECT 1 FROM inventory_state WHERE stock_error IS NOT NULL '
                                     'OR stock_checked_at IS NOT NULL').fetchone()
    assert not store.db.conn.execute('SELECT 1 FROM opportunities').fetchone()


def test_variant_failure_never_confirms_the_broken_item_or_stalls_healthy_stock(shop):
    cfg, store, p, routes = shop
    other = p.model_copy(update={'url': 'https://sportland.ee/product/another'})
    store.catalog(other)
    broken = dict(product(), url_key='another', variants=None)
    reply = {'errors': [{'path': ['products', 'items', 0, 'variants']}],
             'data': {'products': {'items': [broken, product()]}}}
    routes['sportland.ee', '/graphql'] = lambda req: httpx.Response(200, json=reply)
    assert asyncio.run(refresh_stock('sportland', cfg, store)) == 1
    assert store.state(p.retailer, p.url)['stock_checked_at']
    failed = store.state(other.retailer, other.url)
    assert failed['stock_error'] and failed['stock_checked_at'] is None
    assert failed['next_stock_at'] > now()
    assert not host_wait(store, 'sportland')
    assert store.product(other.retailer, other.url).in_stock


def test_one_missing_confirmation_does_not_pause_other_listings(shop):
    cfg, store, p, routes = shop
    routes['sportland.ee', '/graphql'] = lambda req: httpx.Response(200, json={
        'errors': [{'path': ['products', 'items', 0, 'variants']}],
        'data': {'products': {'items': [product()]}}})

    async def scenario():
        scraper = ConfirmingScraper(SportlandScraper(cfg.retailers['sportland'], store.db), cfg, store)
        try:
            assert await scraper.enrich(p) is None
            assert not host_wait(store, p.retailer)
            assert not store.state(p.retailer, p.url)['stock_checked_at']
            assert store.db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()
        finally:
            await scraper.close()

    asyncio.run(scenario())


@pytest.mark.parametrize('status,minimum', [(401, 3600), (403, 3600), (429, 1800)])
def test_storefront_refusal_retains_longer_cooldown_and_sanitizes_metadata(shop, status, minimum):
    cfg, store, p, routes = shop
    routes['sportland.ee', '/graphql'] = lambda req: httpx.Response(
        status, headers={'CF-Ray': 'not-a-ray', 'Set-Cookie': 'hidden'}, text='secret')
    assert asyncio.run(refresh_stock('sportland', cfg, store)) == 0
    assert host_wait(store, 'sportland') > minimum - 10
    info = store.db.kv_get('sportland:last_refusal')
    assert json.loads(info)['resource'] == 'storefront' and json.loads(info)['ray'] is None
    assert 'secret' not in info and 'hidden' not in info
    assert not store.state(p.retailer, p.url)['stock_error']
    assert store.db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()


def test_worker_resumes_with_small_priority_batch_before_catalog(shop, monkeypatch):
    cfg, store, p, routes = shop
    db = store.db
    db.kv_set('retailer:host:sportland.ee', json.dumps({'until': time.time() - 1}))
    for i in range(40):
        other = p.model_copy(update={'url': 'https://sportland.ee/product/another_' + str(i)})
        store.catalog(other)
        if i < 5:
            store.retry_confirmation(other.retailer, other.url, now())
    monkeypatch.setattr('arb.config.Secrets', lambda: SimpleNamespace(packet_configured=False))
    monkeypatch.setattr('arb.cli._build_stockx', lambda *args: (AsyncMock(), None, None))
    catalog = AsyncMock()
    monkeypatch.setattr('arb.inventory.sync_catalog', catalog)
    monkeypatch.setattr('arb.inventory.price_inventory', AsyncMock())

    async def scenario():
        event = asyncio.Event()
        queries = []

        def refuse(req):
            queries.append(req.url.params['query'])
            event.set()
            return httpx.Response(403)

        routes['sportland.ee', '/graphql'] = refuse
        worker = asyncio.create_task(run_inventory_loop(cfg, db, AsyncMock()))
        try:
            await asyncio.wait_for(event.wait(), 3)
            catalog.assert_not_awaited()
            assert len(queries) == 1 and 'pageSize: 12' in queries[0]
            assert 'jordan_hq2010_005' in queries[0]
            assert all(f'"another_{i}"' in queries[0] for i in range(5))
            assert db.kv_get('scan_status:sportland') == 'blocked'
            assert 'HTTP 403 on storefront' in db.kv_get('scan_error:sportland')
            assert db.conn.execute('SELECT count(*) FROM inventory_rechecks').fetchone()[0] == 6
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    asyncio.run(scenario())
