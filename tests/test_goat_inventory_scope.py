"""Universal eligible-stock coverage must retain the original spending bound."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.goat.operations import PacketOperations, PilotDeferred
from arb.inventory import ObservedGoat, price_inventory
from arb.inventory_store import InventoryStore
from test_alias_sell_now import LiveAliasPacket
from test_pilot_queue_fairness import seed


def policy(db, *, phase='pilot', scope='eligible_inventory', elapsed=1, credits=2):
    at = datetime.now(timezone.utc)-timedelta(days=elapsed)
    value = {'phase': phase, 'scope': scope, 'started_at': at.isoformat(),
        'ends_at': (at+timedelta(hours=48)).isoformat(), 'credit_limit': credits,
        'codes': ['MEASURED', 'WIDENED'], 'measurement_codes': ['MEASURED']}
    db.kv_set('packet:pilot', json.dumps(value))
    return value


def test_new_stock_outside_old_allowlist_is_allowed_but_pending_calls_still_cap():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); before = policy(db)
        assert ops.allowed(['BRAND-NEW'])
        ops.begin('/v1/alias/search', 'discovery', 'new', 1)
        ops.begin('/v1/alias/prices', 'refresh', 'new', 1)
        with pytest.raises(PilotDeferred, match='allowance'):
            ops.begin('/v1/alias/prices', 'refresh', 'another', 1)
        assert json.loads(db.kv_get('packet:pilot')) == before
    finally:
        db.close()


def test_expansion_phase_cannot_remove_an_existing_cumulative_cap():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); policy(db, phase='expanded')
        ops.begin('/v1/alias/prices', 'refresh', 'one', 2)
        with pytest.raises(PilotDeferred, match='allowance'):
            ops.begin('/v1/alias/prices', 'refresh', 'two', 1)
    finally:
        db.close()


def test_inventory_operation_continues_after_measurement_end_without_resetting_history():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); before = policy(db, elapsed=3)
        ops.begin('/v1/alias/prices', 'refresh', 'one', 1)
        assert json.loads(db.kv_get('packet:pilot')) == before
    finally:
        db.close()


def test_inventory_scope_without_a_spending_bound_cannot_make_paid_requests():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db)
        db.kv_set('packet:pilot', json.dumps({'phase': 'pilot', 'scope': 'eligible_inventory'}))
        with pytest.raises(PilotDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'one', 1)
    finally:
        db.close()


@pytest.mark.parametrize('credits,elapsed', [(None, 1), (float('nan'), 1), (2, 91)])
def test_invalid_or_retention_expired_bounds_fail_closed(credits, elapsed):
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); policy(db, phase='expanded', credits=credits, elapsed=elapsed)
        with pytest.raises(PilotDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'one', 1)
        assert db.conn.execute('SELECT count(*) FROM packet_usage').fetchone()[0] == 0
    finally:
        db.close()


def test_inventory_scope_routes_new_product_through_goat_without_synthetic_prices():
    db = Database(':memory:')
    try:
        store = InventoryStore(db); p = seed(store, 'BRAND-NEW')
        store.detail(p, 3600)
        PacketOperations(db); policy(db)
        cfg = AppConfig(retailers={'ballzy': RetailerConfig()}); cfg.goat.enabled = True
        goat = ObservedGoat(LiveAliasPacket(), db, cfg.goat)
        evaluator = AsyncMock(return_value=([], False))
        with patch('arb.inventory.create_scraper', return_value=AsyncMock()), patch('arb.scanner._evaluate_product', evaluator):
            asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat, AsyncMock(), ['ballzy'], once=True))
        assert evaluator.await_count == 1
        assert evaluator.call_args.kwargs['goat'] is goat
    finally:
        db.close()


def test_sampling_preference_does_not_use_the_whole_widened_catchup_list():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        for code in ('MEASURED', 'WIDENED'):
            p = seed(store, code); store.detail(p, 3600)
        db.conn.execute("UPDATE inventory_state SET next_bid_at='2000-01-01' WHERE product_key='WIDENED'")
        db.conn.execute("UPDATE inventory_state SET next_bid_at='2001-01-01' WHERE product_key='MEASURED'")
        db.conn.commit()
        PacketOperations(db); policy(db)
        cfg = AppConfig(retailers={'ballzy': RetailerConfig()}); cfg.goat.enabled = True
        goat = ObservedGoat(LiveAliasPacket(), db, cfg.goat)
        selected = []
        async def evaluate(p, *args, **kwargs):
            selected.append(p.style_code)
            raise asyncio.CancelledError()
        with patch('arb.inventory.create_scraper', return_value=AsyncMock()), patch('arb.scanner._evaluate_product', side_effect=evaluate):
            try:
                asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat, AsyncMock(), ['ballzy']))
            except asyncio.CancelledError:
                pass
        assert selected == ['MEASURED']
    finally:
        db.close()
