"""Prevent credit waste without weakening bid freshness or market coverage."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, GoatConfig
from arb.db import Database
from arb.goat.client import PacketClient
from arb.goat.market import GoatMarket, packet_snapshot_key
from arb.goat.operations import PacketOperations, PilotDeferred, usage_summary
from arb.inventory import ObservedGoat, price_inventory
from arb.inventory_store import InventoryStore
from arb.scanner import _evaluate_product
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket
from test_goat import _row


@pytest.fixture
def setup():
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    try:
        yield db, cfg, fixtures.retail_products()[1]
    finally:
        db.close()


def test_two_shops_share_one_valid_live_product_response(setup):
    db, cfg, product = setup
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)
    resolver = CatalogResolver(None, db, 3)
    provider = FixtureProvider(fixtures.market_data())
    async def run():
        first, _ = await _evaluate_product(product, cfg, db, resolver, provider, None, True, goat=goat)
        second, _ = await _evaluate_product(product.model_copy(update={'retailer': 'sportland'}),
            cfg, db, resolver, provider, None, True, goat=GoatMarket(fake, db, cfg.goat))
        assert first[0].goat_sell_now.profit > 0 and second[0].goat_sell_now.profit > 0
    asyncio.run(run())
    assert fake.price_calls == 1 and fake.searches == 1


def test_concurrent_markets_share_a_single_request_lease(setup):
    db, cfg, product = setup
    fake = LiveAliasPacket()
    original = fake.alias_prices
    async def slow(slug):
        await asyncio.sleep(.02)
        return await original(slug)
    fake.alias_prices = slow
    one, two = GoatMarket(fake, db, cfg.goat), GoatMarket(fake, db, cfg.goat)
    async def run():
        gp = await one.resolve(None, [product.style_code])
        results = await asyncio.gather(one.quotes(gp, 0), two.quotes(gp, 0))
        assert all(rows and live for rows, live in results)
    asyncio.run(run())
    assert fake.price_calls == 1


def test_confirmation_rechecks_after_shared_freshness_window(setup):
    db, cfg, product = setup
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        gp = await goat.resolve(None, [product.style_code])
        rows, _ = await goat.quotes(gp, 0)
        at = datetime.now(timezone.utc)-timedelta(minutes=2)
        aged = [q.model_copy(update={'fetched_at': at, 'response_date': at}) for q in rows]
        db.put_goat_snapshot(packet_snapshot_key(gp.product_id), aged, {})
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', (at.isoformat(),))
        db.conn.commit()
        fake.prices = {'availability': [_row(8.5, None)]}
        rows, live = await goat.quotes(gp, 0)
        assert rows == [] and live
    asyncio.run(run())
    assert fake.price_calls == 2


def test_expensive_bid_for_missing_size_does_not_force_refresh(setup):
    db, cfg, product = setup
    fake = LiveAliasPacket(size=16)
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        gp = await goat.resolve(None, [product.style_code])
        rows, _ = await goat.quotes(gp, 0)
        at = datetime.now(timezone.utc)-timedelta(hours=2)
        rows = [q.model_copy(update={'fetched_at': at, 'response_date': at}) for q in rows]
        db.put_goat_snapshot(packet_snapshot_key(gp.product_id), rows, {})
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', (at.isoformat(),))
        db.conn.commit()
        opportunities, _ = await _evaluate_product(product, cfg, db, CatalogResolver(None, db, 3),
            FixtureProvider(fixtures.market_data()), None, True, goat=goat)
        assert opportunities == []
    asyncio.run(run())
    assert fake.price_calls == 1


def test_pilot_pending_calls_count_and_failed_requests_refund(setup):
    db, _, _ = setup
    ops = PacketOperations(db)
    now = datetime.now(timezone.utc)
    db.kv_set('packet:pilot', json.dumps({'phase': 'pilot', 'started_at': now.isoformat(),
        'ends_at': (now+timedelta(hours=48)).isoformat(), 'credit_limit': 2, 'codes': ['KJ1033']}))
    a = ops.begin('/v1/alias/prices', 'refresh', 'one', 1)
    b = ops.begin('/v1/alias/prices', 'refresh', 'two', 1)
    with pytest.raises(PilotDeferred):
        ops.begin('/v1/alias/prices', 'refresh', 'three', 1)
    ops.finish(a, 503)
    c = ops.begin('/v1/alias/prices', 'refresh', 'three', 1)
    ops.finish(b, 200, '19998')
    ops.finish(c, 200, '19997')
    summary = usage_summary(db.conn)
    assert summary['pilot']['credits_used'] == 2
    assert summary['remaining']['credits'] == 19997
    assert ops.allowed(['KJ1033']) and not ops.allowed(['UNSEEN'])


def test_finished_pilot_cannot_continue_spending(setup):
    db, _, _ = setup
    ops = PacketOperations(db)
    now = datetime.now(timezone.utc)
    db.kv_set('packet:pilot', json.dumps({'phase': 'pilot', 'started_at': (now-timedelta(days=3)).isoformat(),
        'ends_at': (now-timedelta(days=1)).isoformat(), 'credit_limit': 2000, 'codes': []}))
    with pytest.raises(PilotDeferred, match='completed'):
        ops.begin('/v1/alias/prices', 'refresh', 'one', 1)


def test_usage_records_endpoint_balance_and_purpose_without_key(setup):
    db, _, _ = setup
    async def run():
        client = PacketClient('SECRET_TEST_KEY_123', db, GoatConfig())
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh', transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={'response': {'hits': []}}, headers={'x-pckt-credits-remaining': '19999'})))
        client._throttle = AsyncMock()
        try:
            assert await client.alias_search('KJ1033') == []
        finally:
            await client.close()
    asyncio.run(run())
    rows = [dict(r) for r in db.conn.execute('SELECT * FROM packet_usage')]
    assert rows[0]['purpose'] == 'discovery' and rows[0]['estimated_credits'] == 1
    assert 'SECRET_TEST_KEY_123' not in json.dumps(rows)


def test_unknown_shop_stock_spends_no_market_credit(setup):
    db, cfg, product = setup
    cfg.retailers = {'ballzy': __import__('arb.config', fromlist=['RetailerConfig']).RetailerConfig()}
    product.retailer = 'ballzy'
    store = InventoryStore(db)
    store.catalog(product)
    scraper = AsyncMock()
    scraper.enrich.return_value = None
    provider = AsyncMock()
    notifier = AsyncMock()
    with patch('arb.inventory.create_scraper', return_value=scraper):
        asyncio.run(price_inventory(cfg, store, CatalogResolver(None, db, 3), provider,
            ObservedGoat(LiveAliasPacket(), db, cfg.goat), notifier, ['ballzy'], once=True))
    provider.get_market_data.assert_not_awaited()
    assert store.state('ballzy', product.url)['goat_status'] == 'stock_pending'
    scraper.enrich.assert_not_awaited()  # the dedicated stock worker handles this


def test_blocked_reede_pages_do_not_dominate_pilot_cost_sample(setup):
    from arb.goat.pilot import cohort
    db, _, product = setup
    store = InventoryStore(db)
    for name in ('reede', 'sportland'):
        for number in range(30):
            p = product.model_copy(update={'retailer': name, 'style_code': f'{name.upper()}-{number}',
                'url': f'https://{name}.ee/product-{number}'})
            store.catalog(p)
            if name == 'reede':
                store.stock_failed(name, p.url, 'HTTP 403', 900)
    codes, _, _, universe = cohort(db, 20)
    assert len(codes) == 20 and all(code.startswith('SPORTLAND-') for code in codes)
    assert sum(universe.values()) == 30


def test_no_known_size_defers_goat_but_preserves_stockx_evaluation(setup):
    from arb.config import RetailerConfig
    db, cfg, product = setup
    cfg.retailers = {'ballzy': RetailerConfig()}
    product = product.model_copy(update={'retailer': 'ballzy', 'sizes': []})
    store = InventoryStore(db)
    store.detail(product, 3600)
    evaluator = AsyncMock(return_value=([], False))
    with patch('arb.inventory.create_scraper', return_value=AsyncMock()), patch('arb.scanner._evaluate_product', evaluator):
        asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(),
            ObservedGoat(LiveAliasPacket(), db, cfg.goat), AsyncMock(), ['ballzy'], once=True))
    assert evaluator.await_count == 1 and evaluator.call_args.kwargs['goat'] is None
    assert store.state('ballzy', product.url)['goat_status'] == 'size_unverified'
