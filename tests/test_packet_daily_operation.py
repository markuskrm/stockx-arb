"""Paid operation renews automatically without resetting historical accounting."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from arb.config import GoatConfig
from arb.db import Database
from arb.goat.client import PacketClient, PacketBudgetExhausted, PacketDiscoveryDeferred
from arb.goat.market import GoatMarket
from arb.goat.operations import PacketOperations, OperatingBudgetDeferred, PilotDeferred, usage_summary
from arb.goat.pilot import review
from arb.inventory_store import InventoryStore


def policy(db, *, daily=4, catalog=1, at=None):
    PacketOperations(db)
    at = at or datetime.now(timezone.utc)-timedelta(days=2)
    p = {'phase': 'operating', 'scope': 'eligible_inventory',
         'spending_mode': 'daily_operating',
         'started_at': (at-timedelta(days=180)).isoformat(),
         'ends_at': (at-timedelta(days=178)).isoformat(),
         'credit_limit': 0.5, 'discovery_credit_limit': 0,
         'allowance_changes': [{'from': 1, 'to': 0.5}],
         'operating_budget': {'authorized_at': at.isoformat(),
             'after_request_id': db.conn.execute('SELECT coalesce(max(id),0) FROM packet_usage').fetchone()[0],
             'credits_per_24h': daily, 'catalog_credits_per_24h': catalog}}
    db.kv_set('packet:pilot', json.dumps(p))
    return p


def test_operating_replaces_expired_pilot_limits_without_mutating_history(tmp_path):
    db = Database(tmp_path / 'state.db'); peer = Database(tmp_path / 'state.db')
    try:
        ops = PacketOperations(db); other = PacketOperations(peer); p = policy(db)
        first = ops.begin('/v1/alias/search', 'discovery', 'new', 1)
        with pytest.raises(OperatingBudgetDeferred) as e:
            other.begin('/v1/alias/search', 'different-purpose', 'another', 1)
        assert e.value.catalog_only
        other.begin('/v1/alias/prices', 'refresh', 'known', 1)
        ops.begin('/v1/alias/product', 'metadata', 'known', 1)
        ops.begin('/v1/alias/prices', 'confirmation', 'known', 1)
        with pytest.raises(OperatingBudgetDeferred) as e:
            other.begin('/v1/alias/prices', 'refresh', 'next', 1)
        assert not e.value.catalog_only
        assert json.loads(db.kv_get('packet:pilot')) == p
        assert db.conn.execute('SELECT count(*) FROM packet_usage').fetchone()[0] == 4
        # A real refunded request releases capacity without a manual allowance.
        ops.finish(first, 0, error_kind='ConnectTimeout')
        other.begin('/v1/alias/search', 'discovery', 'replacement', 1)
    finally:
        db.close(); peer.close()


def test_background_catchup_preserves_confirmations_within_existing_cap():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db)
        policy(db, daily=6000, catalog=1000)
        ops.begin('/v1/alias/prices', 'refresh', 'prior', 5850)
        with pytest.raises(OperatingBudgetDeferred) as exc:
            ops.begin('/v1/alias/prices', 'refresh', 'next', 1)
        assert exc.value.catalog_only
        ops.begin('/v1/alias/prices', 'confirmation', 'known', 150)
        with pytest.raises(OperatingBudgetDeferred) as exc:
            ops.begin('/v1/alias/prices', 'confirmation', 'known', 1)
        assert not exc.value.catalog_only
    finally:
        db.close()


def test_low_provider_balance_preserves_confirmations_then_rechecks():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db)
        policy(db, daily=6000, catalog=1000)
        request = ops.begin('/v1/alias/prices', 'refresh', 'prior', 1)
        ops.finish(request, 200, remaining=150)
        with pytest.raises(OperatingBudgetDeferred) as exc:
            ops.begin('/v1/alias/search', 'discovery', 'new', 1)
        assert exc.value.catalog_only
        ops.begin('/v1/alias/prices', 'confirmation', 'known', 1)
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        db.kv_set('packet:remaining', json.dumps({'credits': 149, 'observed_at': old.isoformat()}))
        ops.begin('/v1/alias/prices', 'refresh', 'next', 1)
    finally:
        db.close()


def test_both_budgets_renew_as_requests_leave_rolling_window():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); p = policy(db, daily=1, catalog=0.5)
        ops.begin('/v1/alias/search', 'discovery', 'one', 0.5)
        ops.begin('/v1/alias/prices', 'refresh', 'one', 0.5)
        with pytest.raises(OperatingBudgetDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'two', 0.5)
        future = datetime.now(timezone.utc)+timedelta(hours=24, seconds=1)
        with patch('arb.goat.operations.datetime') as clock:
            clock.now.return_value = future
            clock.fromisoformat.side_effect = datetime.fromisoformat
            ops.begin('/v1/alias/search', 'discovery', 'new-day', 0.5)
            ops.begin('/v1/alias/prices', 'refresh', 'new-day', 0.5)
        assert db.conn.execute('SELECT count(*) FROM packet_usage').fetchone()[0] == 4
        assert json.loads(db.kv_get('packet:pilot')) == p
    finally:
        db.close()


def test_transition_preserves_but_does_not_recharge_startup_spend():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); InventoryStore(db)
        old = ops.begin('/v1/alias/prices', 'refresh', 'pilot', 999)
        p = policy(db, at=datetime.now(timezone.utc))
        ops.begin('/v1/alias/prices', 'refresh', 'operating', 1)
        assert db.conn.execute('SELECT estimated_credits FROM packet_usage WHERE id=?', (old,)).fetchone()[0] == 999
        summary = usage_summary(db.conn)
        assert summary['operating']['credits_used'] == 1
        assert summary['operating']['renews_automatically'] is True
        assert summary['pilot']['credit_limit'] == p['credit_limit']
        assert review(db)['operating']['mode'] == 'daily_operating'
        with pytest.raises(ValueError, match='Already operating'):
            review(db, expand=True)
    finally:
        db.close()


@pytest.mark.parametrize('change', [
    {'spending_mode': 'unknown'}, {'phase': 'expanded'},
    {'operating_budget': None},
    {'operating_budget': {'authorized_at': 'bad'}},
    {'operating_budget': {'authorized_at': datetime.now(timezone.utc).isoformat(), 'credits_per_24h': float('nan'), 'catalog_credits_per_24h': 1}},
    {'operating_budget': {'authorized_at': datetime.now(timezone.utc).isoformat(), 'credits_per_24h': 2, 'catalog_credits_per_24h': 2}},
])
def test_malformed_operating_policy_fails_closed(change):
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); p = policy(db); p.update(change)
        if isinstance(change.get('operating_budget'), dict):
            budget = policy(db)['operating_budget']
            budget.update(change['operating_budget'])
            p['operating_budget'] = budget
        db.kv_set('packet:pilot', json.dumps(p))
        with pytest.raises(PilotDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'one', 1)
        assert db.conn.execute('SELECT count(*) FROM packet_usage').fetchone()[0] == 0
    finally:
        db.close()


@pytest.mark.parametrize('cost', [float('nan'), float('inf'), -1, 0, True])
def test_invalid_physical_request_cost_cannot_bypass_limits(cost):
    db = Database(':memory:')
    try:
        ops = PacketOperations(db); policy(db)
        with pytest.raises(PilotDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'one', cost)
    finally:
        db.close()


def test_client_catalog_deferral_keeps_prices_active_and_budget_resumes_without_network_probe():
    async def run():
        db = Database(':memory:'); policy(db, daily=2, catalog=1)
        client = PacketClient('offline-test-key', db, GoatConfig())
        await client._http.aclose(); calls=[]
        def response(request):
            calls.append(request.url.path)
            return httpx.Response(200, json={'ok': True})
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh', transport=httpx.MockTransport(response))
        client._throttle = AsyncMock(); market = GoatMarket(client, db, GoatConfig())
        try:
            await client.get('/v1/alias/search')
            with pytest.raises(PacketDiscoveryDeferred) as e:
                await client.get('/v1/alias/search')
            market._handle(e.value, 'search'); assert market.active
            await client.get('/v1/alias/prices')
            with pytest.raises(PacketBudgetExhausted) as e:
                await client.get('/v1/alias/prices')
            assert not isinstance(e.value, PacketDiscoveryDeferred)
            assert calls == ['/v1/alias/search','/v1/alias/prices']
            assert db.conn.execute('SELECT count(*) FROM goat_api_requests').fetchone()[0] == 2
            assert db.kv_get('packet:provider_pause_until') is None
            future = datetime.now(timezone.utc)+timedelta(hours=24, seconds=1)
            with patch('arb.goat.operations.datetime') as clock:
                clock.now.return_value = future
                clock.fromisoformat.side_effect = datetime.fromisoformat
                await client.get('/v1/alias/prices')
            assert calls == ['/v1/alias/search','/v1/alias/prices','/v1/alias/prices']
        finally:
            await client.close(); db.close()
    asyncio.run(run())
