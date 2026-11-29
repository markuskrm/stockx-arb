"""Keep source I/O out of the bid queue without weakening purchase gates."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import ObservedGoat, price_inventory, refresh_stock
from arb.inventory_store import InventoryStore
from test_alias_sell_now import LiveAliasPacket


@pytest.fixture
def flow():
    db = Database(':memory:')
    store = InventoryStore(db)
    cfg = AppConfig(retailers={'ballzy': RetailerConfig(), 'sportland': RetailerConfig()})
    cfg.goat.enabled = True
    p = fixtures.retail_products()[1]
    store.catalog(p)
    try:
        yield store, cfg, p, ObservedGoat(LiveAliasPacket(), db, cfg.goat)
    finally:
        db.close()


def run_once(flow, scraper, evaluator):
    store, cfg, p, goat = flow
    with patch('arb.inventory.create_scraper', return_value=scraper), \
            patch('arb.scanner._evaluate_product', evaluator):
        asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat,
                                    AsyncMock(), ['ballzy'], once=True))


def test_stale_stock_is_queued_without_blocking_stockx_or_spending_goat(flow):
    store, cfg, p, goat = flow
    scraper, evaluator = AsyncMock(), AsyncMock(return_value=([], False))
    run_once(flow, scraper, evaluator)
    scraper.enrich.assert_not_awaited()
    assert evaluator.await_count == 1 and evaluator.call_args.kwargs['goat'] is None
    assert store.state(p.retailer, p.url)['goat_status'] == 'stock_pending'


def test_unchanged_stock_completion_wakes_pending_pricing(flow):
    store, _, p, _ = flow
    store.detail(p, 3600)
    store.db.conn.execute("UPDATE inventory_state SET goat_status='stock_pending',next_bid_at='2999-01-01'")
    store.db.conn.commit()
    old = store.state(p.retailer, p.url)
    store.detail(p, 3600)
    state = store.state(p.retailer, p.url)
    assert state['revision'] == old['revision']
    assert state['goat_status'] == 'stock_ready' and state['next_bid_at'] == ''
    # Completion during a pricing evaluation cannot be overwritten by its
    # older pending outcome, even when stock facts did not change revision.
    store.priced(old, 'stock_pending', None, 900)
    state = store.state(p.retailer, p.url)
    assert state['goat_status'] == 'stock_ready' and state['next_bid_at'] == ''


def test_fresh_canonical_catalog_absence_skips_source_and_preserves_stockx(flow):
    store, _, p, _ = flow
    store.db.put_goat_product('sku:' + p.style_code, None)
    store.db.put_resolution(p.style_code, None, 0)
    scraper, evaluator = AsyncMock(), AsyncMock(return_value=([], False))
    run_once(flow, scraper, evaluator)
    scraper.enrich.assert_not_awaited()
    assert evaluator.call_args.kwargs['goat'] is None
    assert store.state(p.retailer, p.url)['goat_status'] == 'no_match'


def test_catalog_skip_honors_expiry_and_never_uses_grouped_negative(flow):
    from datetime import datetime, timedelta, timezone
    from arb.inventory import unmatched_wait
    store, cfg, p, _ = flow
    store.db.put_resolution(p.style_code, None, 0)
    store.db.put_goat_product('shared-stockx-id', None)
    assert unmatched_wait(p, cfg, store.db) is None
    store.db.put_goat_product('sku:' + p.style_code, None)
    at = datetime.now(timezone.utc)-timedelta(days=cfg.goat.negative_cache_days)+timedelta(minutes=5)
    store.db.conn.execute("UPDATE goat_products SET resolved_at=? WHERE stockx_product_id=?",
                          (at.isoformat(), 'sku:' + p.style_code))
    store.db.conn.commit()
    # datetime.timestamp and time.time can round a fraction of a microsecond
    # differently on Windows; the original expiry must still be preserved.
    assert 0 < unmatched_wait(p, cfg, store.db) <= 300.001


def test_safe_single_sku_legacy_absence_is_reused_but_grouped_absence_is_not(flow):
    from arb.inventory import cached_goat_absence
    store, cfg, p, _ = flow
    fixtures.seed_catalog(store.db)
    sx = store.db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    store.db.put_goat_product(sx.product_id, None)
    assert cached_goat_absence(p, cfg, store.db)
    store.db.put_resolution(p.style_code, sx.model_copy(update={'style_id': p.style_code + '/OTHER'}), 1)
    assert not cached_goat_absence(p, cfg, store.db)


def test_unrecognized_size_stock_never_spends_on_unsupported_goat_contract(flow):
    from arb.models import RetailSize
    store, cfg, p, goat = flow
    p.sizes = [RetailSize(label='Custom Fit', system='letter', in_stock=True)]
    store.detail(p, 3600)
    evaluator = AsyncMock(return_value=([], False))
    run_once(flow, AsyncMock(), evaluator)
    assert evaluator.call_args.kwargs['goat'] is None
    assert store.state(p.retailer, p.url)['goat_status'] == 'size_unverified'


def test_requested_stock_is_prioritized_without_bypassing_failure_retry(flow):
    from datetime import datetime, timedelta, timezone
    store, _, p, _ = flow
    other = p.model_copy(update={'url': p.url + '/new'})
    store.catalog(other)
    old = store.state(p.retailer, p.url)
    store.request_stock(old)
    assert store.due_stock('ballzy', 1)[0]['url'] == p.url
    store.stock_failed(p.retailer, p.url, 'timeout', 3600)
    retry = store.state(p.retailer, p.url)['next_stock_at']
    store.request_stock(store.state(p.retailer, p.url))
    assert store.state(p.retailer, p.url)['next_stock_at'] == retry
    assert store.due_stock('ballzy', 1)[0]['url'] == other.url


def test_changed_catalog_facts_cannot_reuse_recent_stock_confirmation(flow):
    store, _, p, _ = flow
    store.detail(p, 3600)
    store.catalog(p.model_copy(update={'price': p.price + 10}))
    evaluator = AsyncMock(return_value=([], False))
    run_once(flow, AsyncMock(), evaluator)
    assert evaluator.call_args.kwargs['goat'] is None
    assert store.state(p.retailer, p.url)['goat_status'] == 'stock_pending'


def test_stock_worker_uses_advertised_bounded_detail_batch(flow):
    store, cfg, p, _ = flow
    cfg.inventory.stock_batch = 2
    scraper = AsyncMock()
    scraper.detail_batch_size = 8
    for i in range(8):
        store.catalog(p.model_copy(update={'retailer': 'sportland', 'url': p.url+str(i)}))
    scraper.enrich_many.return_value = []
    asyncio.run(refresh_stock('sportland', cfg, store, scraper))
    assert len(scraper.enrich_many.await_args.args[0]) == 8


def test_streamed_stock_wakes_pricing_before_next_page_and_survives_later_failure(flow):
    store, cfg, p, _ = flow
    second = p.model_copy(update={'url': p.url + '/second'})
    store.catalog(second)
    store.request_stock(store.state(p.retailer, p.url))
    class Stream:
        detail_batch_size = 1
        async def iter_details(self, products):
            yield p, p
            assert store.state(p.retailer, p.url)['goat_status'] == 'stock_ready'
            assert store.state(p.retailer, p.url)['stock_checked_at']
            raise RuntimeError('later page failed')
    assert asyncio.run(refresh_stock('ballzy', cfg, store, Stream())) == 1
    assert store.state(p.retailer, p.url)['stock_error'] is None
    assert store.state(second.retailer, second.url)['stock_error'] == 'later page failed'


def test_market_reuses_scraper_session_and_closes_it_on_cancellation(flow):
    store, cfg, p, goat = flow
    store.detail(p, 3600)
    second = p.model_copy(update={'url': p.url + '/second'})
    store.catalog(second); store.detail(second, 3600)
    scraper = AsyncMock()
    count = 0
    async def evaluate(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise asyncio.CancelledError()
        return [], False
    async def run():
        with patch('arb.inventory.create_scraper', return_value=scraper) as factory, \
                patch('arb.scanner._evaluate_product', side_effect=evaluate):
            with pytest.raises(asyncio.CancelledError):
                await price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat,
                                      AsyncMock(), ['ballzy'])
            assert factory.call_count == 1
            scraper.close.assert_awaited_once()
    asyncio.run(run())


def test_concurrent_shops_share_stockx_read_and_errors_are_not_cached():
    from arb.inventory import CoalescingProvider
    from arb.models import MarketData
    async def run():
        source = AsyncMock()
        async def read(_):
            await asyncio.sleep(.01)
            return {'v': MarketData(variant_id='v', highest_bid=100)}
        source.get_market_data.side_effect = read
        provider = CoalescingProvider(source)
        a, b = await asyncio.gather(provider.get_market_data('p'), provider.get_market_data('p'))
        assert a == b and source.get_market_data.await_count == 1
        source.get_market_data.side_effect = RuntimeError('unavailable')
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await provider.get_market_data('other')
        assert source.get_market_data.await_count == 3
    asyncio.run(run())


def test_both_venues_wait_for_stock_then_compare_before_alert(flow):
    from arb.models import MarketData
    from arb.stockx.catalog import CatalogResolver
    from arb.stockx.market import FixtureProvider
    store, cfg, p, _ = flow
    fixtures.seed_catalog(store.db)
    cfg.filters.min_profit_eur = 0
    sx = store.db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = store.db.get_variants(sx.product_id)[0]
    data = fixtures.market_data()
    data[sx.product_id][v.variant_id] = MarketData(variant_id=v.variant_id, highest_bid=200)
    scraper, notifier = AsyncMock(), AsyncMock()
    scraper.enrich.return_value = p
    scraper.enrich_many.return_value = [(p, p)]
    notifier.send.return_value = True
    goat = ObservedGoat(LiveAliasPacket(offer_eur=250), store.db, cfg.goat)
    with patch('arb.inventory.create_scraper', return_value=scraper):
        asyncio.run(price_inventory(cfg, store, CatalogResolver(None, store.db, 3),
            FixtureProvider(data), goat, notifier, ['ballzy'], once=True))
        assert notifier.send.await_count == 0
        asyncio.run(refresh_stock('ballzy', cfg, store, scraper))
        asyncio.run(price_inventory(cfg, store, CatalogResolver(None, store.db, 3),
            FixtureProvider(data), goat, notifier, ['ballzy'], once=True))
    assert notifier.send.await_count == 1
    text = notifier.send.await_args.args[0]
    assert 'Müü GOAT:' in text and 'Müü StockX:' in text and 'Suurim kasum: GOAT' in text


def test_one_retailer_wait_cannot_block_another_bid_worker(monkeypatch):
    from types import SimpleNamespace
    import arb.inventory as inventory
    async def run():
        db = Database(':memory:')
        cfg = AppConfig(retailers={n: RetailerConfig() for n in ('ballzy', 'sportland')})
        client = AsyncMock()
        monkeypatch.setattr('arb.config.Secrets', lambda: SimpleNamespace(packet_configured=False))
        monkeypatch.setattr('arb.cli._build_stockx', lambda *a: (client, object(), object()))
        entered, stop = set(), asyncio.Event()
        async def block(*args, **kwargs):
            await stop.wait()
        async def prices(cfg, store, resolver, provider, goat, notifier, names, **kwargs):
            entered.update(names)
            if len(entered) == 2:
                stop.set()
            await stop.wait()
        monkeypatch.setattr(inventory, 'sync_catalog', block)
        monkeypatch.setattr(inventory, 'refresh_stock', block)
        monkeypatch.setattr(inventory, 'price_inventory', prices)
        task = asyncio.create_task(inventory.run_inventory_loop(cfg, db, AsyncMock()))
        try:
            await asyncio.wait_for(stop.wait(), 1)
            assert entered == {'ballzy', 'sportland'}
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            db.close()
    asyncio.run(run())
