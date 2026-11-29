"""One-time catalog discovery cannot exhaust known-market refresh funding."""
import json
from datetime import datetime, timezone

import pytest

from arb.db import Database
from arb.goat.operations import PacketOperations, PilotDeferred


def bound(db, discovery=1):
    value = {'phase': 'operating', 'scope': 'eligible_inventory',
             'started_at': datetime.now(timezone.utc).isoformat(),
             'credit_limit': 4, 'discovery_credit_limit': discovery}
    db.kv_set('packet:pilot', json.dumps(value))
    return value


def test_pending_catalog_reservations_preserve_price_and_metadata_capacity(tmp_path):
    first = Database(tmp_path / 'state.db')
    second = Database(tmp_path / 'state.db')
    try:
        ops = PacketOperations(first)
        peer = PacketOperations(second)
        policy = bound(first)
        ops.begin('/v1/alias/search', 'discovery', 'first', 1)
        with pytest.raises(PilotDeferred, match='catalog allowance'):
            peer.begin('/v1/alias/search', 'custom-purpose', 'second', 1)
        peer.begin('/v1/alias/prices', 'refresh', 'known', 1)
        ops.begin('/v1/alias/product', 'metadata', 'known', 1)
        ops.begin('/v1/alias/prices', 'confirmation', 'known', 1)
        with pytest.raises(PilotDeferred, match='credit allowance'):
            peer.begin('/v1/alias/prices', 'refresh', 'another', 1)
        assert json.loads(first.kv_get('packet:pilot')) == policy
        assert first.conn.execute('SELECT count(*) FROM packet_usage').fetchone()[0] == 4
    finally:
        first.close()
        second.close()


def test_failed_catalog_call_refunds_only_its_actual_reservation():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db)
        bound(db)
        attempt = ops.begin('/v1/alias/search', 'discovery', 'bad', 1)
        ops.finish(attempt, 0, error_kind='ConnectTimeout')
        paid = ops.begin('/v1/alias/search', 'discovery', 'good', 1)
        ops.finish(paid, 200)
        with pytest.raises(PilotDeferred, match='catalog allowance'):
            ops.begin('/v1/alias/search', 'discovery', 'next', 1)
        assert db.conn.execute('SELECT sum(estimated_credits) FROM packet_usage').fetchone()[0] == 1
    finally:
        db.close()


@pytest.mark.parametrize('limit', [None, 'bad', -1, float('nan'), float('inf')])
def test_invalid_catalog_bound_blocks_search_without_pausing_known_prices(limit):
    db = Database(':memory:')
    try:
        ops = PacketOperations(db)
        bound(db, limit)
        with pytest.raises(PilotDeferred, match='catalog spending bound'):
            ops.begin('/v1/alias/search', 'discovery', 'new', 1)
        ops.begin('/v1/alias/prices', 'refresh', 'known', 1)
    finally:
        db.close()


def test_zero_catalog_bound_allows_cached_known_market_refresh():
    db = Database(':memory:')
    try:
        ops = PacketOperations(db)
        bound(db, 0)
        with pytest.raises(PilotDeferred, match='catalog allowance'):
            ops.begin('/v1/alias/search', 'discovery', 'new', 1)
        ops.begin('/v1/alias/prices', 'refresh', 'known', 1)
    finally:
        db.close()
