"""Cold books should not recycle hourly source work or extend their own expiry."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import ObservedGoat, price_inventory, refresh_stock
from arb.inventory_schedule import background_stock_wait, cached_market_wait, sync_pricing_policy
from arb.inventory_store import InventoryStore
from arb.models import GoatProduct, MarketData
from test_alias_sell_now import LiveAliasPacket


@pytest.fixture
def cold():
    db = Database(':memory:')
    cfg = AppConfig(retailers={'ballzy': RetailerConfig()})
    cfg.goat.enabled = cfg.alias.enabled = True
    cfg.filters.min_profit_eur = 0
    fixtures.seed_catalog(db)
    p = fixtures.retail_products()[1]
    sx = db.get_resolution(p.style_code, 3)[0]
    for variant in db.get_variants(sx.product_id):
        db.put_market_data(sx.product_id, MarketData(variant_id=variant.variant_id))
    db.put_watch(sx.product_id, -100)
    gp = GoatProduct(product_id='123', sku=p.style_code, slug='campus-st')
    db.put_goat_product('sku:'+p.style_code, gp)
    from arb.goat.market import packet_snapshot_key
    db.put_goat_snapshot(packet_snapshot_key(gp.product_id), [], {'availability': []})
    store = InventoryStore(db)
    store.catalog(p)
    store.detail(p, 3600)
    try:
        yield cfg, db, p, store
    finally:
        db.close()


def test_cold_work_uses_earliest_real_expiry(cold):
    cfg, db, p, _ = cold
    assert 86390 < cached_market_wait(p, cfg, db) <= 86400
    assert background_stock_wait(p, cfg, db) == 21600
    at = (datetime.now(timezone.utc)-timedelta(hours=23)).isoformat()
    db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', (at,)); db.conn.commit()
    assert 3590 < cached_market_wait(p, cfg, db) <= 3600
    # Re-reading does not refresh a cache or start a new 24-hour interval.
    assert 3590 < cached_market_wait(p, cfg, db) <= 3600
    assert background_stock_wait(p, cfg, db) == 3600


@pytest.mark.parametrize('change', ['missing_variant', 'missing_goat', 'wrong_sku', 'future', 'legacy'])
def test_incomplete_or_untrusted_state_never_becomes_a_cold_success(cold, change):
    cfg, db, p, _ = cold
    if change == 'missing_variant':
        db.conn.execute('DELETE FROM market_snapshots')
    elif change == 'missing_goat':
        db.conn.execute('DELETE FROM goat_snapshots')
    elif change == 'wrong_sku':
        db.put_goat_product('sku:'+p.style_code, GoatProduct(product_id='123', sku='OTHER', slug='other'))
    elif change == 'future':
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?',
            ((datetime.now(timezone.utc)+timedelta(days=1)).isoformat(),))
    else:
        db.conn.execute("UPDATE goat_snapshots SET quotes_json=?", ('[{"size":"8.5","highest_offer":100}]',))
    db.conn.commit()
    assert cached_market_wait(p, cfg, db) is None
    assert background_stock_wait(p, cfg, db) == cfg.inventory.stock_refresh_minutes*60


def test_hot_stockx_deadline_keeps_normal_source_monitoring(cold):
    cfg, db, p, _ = cold
    db.put_watch(fixtures.FIX_PRODUCT_ID_2, 20)
    assert 2690 < cached_market_wait(p, cfg, db) <= 2700
    assert background_stock_wait(p, cfg, db) == 3600


def test_earlier_stockx_cache_expiry_wins_and_expired_books_are_due(cold):
    cfg, db, p, _ = cold
    at = (datetime.now(timezone.utc)-timedelta(hours=23, minutes=50)).isoformat()
    db.conn.execute('UPDATE market_snapshots SET fetched_at=?', (at,)); db.conn.commit()
    assert 590 < cached_market_wait(p, cfg, db) <= 600
    at = (datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    db.conn.execute('UPDATE market_snapshots SET fetched_at=?', (at,)); db.conn.commit()
    assert cached_market_wait(p, cfg, db) == 0


@pytest.mark.parametrize('outcome', ['error', 'profitable'])
def test_errors_and_profitable_routes_keep_their_existing_fast_cadence(cold, outcome):
    cfg, db, p, store = cold
    goat = ObservedGoat(LiveAliasPacket(), db, cfg.goat)
    if outcome == 'profitable':
        from types import SimpleNamespace
        opp = SimpleNamespace(sizeless=False, size_label='42', size_system='EU', retail=p)
    async def evaluated(*args, **kwargs):
        goat.observed_status = 'unavailable' if outcome == 'error' else 'available'
        goat.observed_error = 'UNKNOWN provider result' if outcome == 'error' else None
        return ([opp] if outcome == 'profitable' else []), False
    with patch('arb.inventory.create_scraper', return_value=AsyncMock()), \
            patch('arb.scanner._evaluate_product', side_effect=evaluated), \
            patch('arb.scanner._maybe_alert', new=AsyncMock()):
        asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat,
                                    AsyncMock(), ['ballzy'], once=True))
    state = store.state(p.retailer, p.url)
    wait = (datetime.fromisoformat(state['next_bid_at'])-datetime.now(timezone.utc)).total_seconds()
    expected = (cfg.inventory.retry_minutes if outcome == 'error' else cfg.inventory.hot_bid_minutes)*60
    assert expected-10 < wait <= expected


def test_stock_refresh_schedules_cold_but_catalog_changes_wake_it(cold):
    cfg, db, p, store = cold
    db.conn.execute("UPDATE inventory_state SET next_stock_at=''"); db.conn.commit()
    scraper = AsyncMock()
    scraper.enrich_many.return_value = [(p, p)]
    assert asyncio.run(refresh_stock('ballzy', cfg, store, scraper)) == 1
    state = store.state(p.retailer, p.url)
    remaining = (datetime.fromisoformat(state['next_stock_at'])-datetime.now(timezone.utc)).total_seconds()
    assert 21590 < remaining <= 21600
    store.catalog(p.model_copy(update={'price': p.price-10}))
    state = store.state(p.retailer, p.url)
    assert state['next_bid_at'] == state['next_stock_at'] == ''


def test_success_waits_for_market_expiry_and_stale_stock_gate_remains_one_hour(cold):
    cfg, db, p, store = cold
    goat = ObservedGoat(LiveAliasPacket(), db, cfg.goat)
    async def evaluated(*args, **kwargs):
        goat.observed_status = 'no_offer'
        return [], False
    with patch('arb.inventory.create_scraper', return_value=AsyncMock()), \
            patch('arb.scanner._evaluate_product', side_effect=evaluated):
        asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat,
                                    AsyncMock(), ['ballzy'], once=True))
    state = store.state(p.retailer, p.url)
    assert (datetime.fromisoformat(state['next_bid_at'])-datetime.now(timezone.utc)).total_seconds() > 86380
    # A new assessment with old stock still requests source work, even though
    # the cold background stock schedule is six hours. No paid reads allowed.
    old = (datetime.now(timezone.utc)-timedelta(minutes=61)).isoformat()
    db.conn.execute("UPDATE inventory_state SET next_bid_at='',stock_checked_at=?", (old,)); db.conn.commit()
    evaluator = AsyncMock(return_value=([], False))
    with patch('arb.inventory.create_scraper', return_value=AsyncMock()), \
            patch('arb.scanner._evaluate_product', evaluator):
        asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat,
                                    AsyncMock(), ['ballzy'], once=True))
    assert evaluator.call_args.kwargs['goat'] is None
    assert evaluator.call_args.args[6] is False
    assert store.state(p.retailer, p.url)['goat_status'] == 'stock_pending'


def test_fee_policy_change_wakes_assessments_without_fabricating_stock(cold):
    cfg, db, p, store = cold
    sync_pricing_policy(cfg, store)
    db.conn.execute("UPDATE inventory_state SET next_bid_at='2999-01-01'"); db.conn.commit()
    before = dict(store.state(p.retailer, p.url))
    sync_pricing_policy(cfg, store)
    assert store.state(p.retailer, p.url)['next_bid_at'] == '2999-01-01'
    cfg.retailers['ballzy'].discount_pct = 10
    sync_pricing_policy(cfg, store)
    after = dict(store.state(p.retailer, p.url))
    assert after['next_bid_at'] == ''
    assert {k:v for k,v in before.items() if k != 'next_bid_at'} == {k:v for k,v in after.items() if k != 'next_bid_at'}
