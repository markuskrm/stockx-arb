"""Malformed product responses stay unknown without repeated paid requests."""
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from arb.config import GoatConfig
from arb.db import Database
from arb.goat.client import PacketClient, PacketResponseError
from test_packet_contract import SLUG, VALID


async def make_client(db, calls, body):
    client = PacketClient('fake-test-key', db, GoatConfig())
    await client._http.aclose()
    def response(request):
        calls.append(request.url.params.get('slug'))
        return httpx.Response(200, json=body, headers={
            'Date': format_datetime(datetime.now(timezone.utc), usegmt=True)})
    client._http = httpx.AsyncClient(base_url='https://api.pckt.sh',
                                    transport=httpx.MockTransport(response))
    client._throttle = AsyncMock()
    return client


def test_unknown_cooldown_survives_new_client_and_is_product_specific():
    async def run():
        db = Database(':memory:'); calls = []
        first = await make_client(db, calls, {})
        second = await make_client(db, calls, VALID)
        try:
            with pytest.raises(PacketResponseError, match='missing availability'):
                await first.alias_prices('unsupported-product')
            with pytest.raises(PacketResponseError, match='remains UNKNOWN'):
                await second.alias_prices('unsupported-product')
            assert (await second.alias_prices(SLUG))['availability']
            assert calls == ['unsupported-product', SLUG]
            assert db.conn.execute('SELECT count(*) FROM packet_usage').fetchone()[0] == 2
            state = json.loads(db.kv_get(first._unknown_price_key('unsupported-product')))
            assert state['reason'] == 'missing_availability'
            delay = datetime.fromisoformat(state['retry_at'])-datetime.fromisoformat(state['observed_at'])
            assert delay == timedelta(hours=6)
        finally:
            await first.close(); await second.close(); db.close()
    asyncio.run(run())


def test_unknown_response_is_retried_after_expiry_and_valid_result_clears_it():
    async def run():
        db = Database(':memory:'); calls = []
        client = await make_client(db, calls, VALID)
        try:
            key = client._unknown_price_key(SLUG)
            db.kv_set(key, json.dumps({'retry_at': (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()}))
            assert (await client.alias_prices(SLUG))['availability']
            assert calls == [SLUG] and db.kv_get(key) == ''
        finally:
            await client.close(); db.close()
    asyncio.run(run())


def test_missing_availability_backs_off_only_repeated_failures():
    async def run():
        db = Database(':memory:')
        body, calls = {}, []
        client = await make_client(db, calls, body)
        key = client._unknown_price_key(SLUG)
        try:
            for hours in (6, 12, 24, 24):
                with pytest.raises(PacketResponseError, match='missing availability'):
                    await client.alias_prices(SLUG)
                state = json.loads(db.kv_get(key))
                observed = datetime.fromisoformat(state['observed_at'])
                assert datetime.fromisoformat(state['retry_at']) - observed == timedelta(hours=hours)
                assert datetime.fromisoformat(state['confirmation_retry_at']) - observed == timedelta(hours=6)
                state['retry_at'] = observed.isoformat()
                db.kv_set(key, json.dumps(state))
            state['retry_at'] = (observed + timedelta(hours=24)).isoformat()
            state['confirmation_retry_at'] = observed.isoformat()
            db.kv_set(key, json.dumps(state))
            body.update(copy.deepcopy(VALID))
            with pytest.raises(PacketResponseError, match='remains UNKNOWN'):
                await client.alias_prices(SLUG)
            assert len(calls) == 4
            assert (await client.alias_prices(SLUG, stock_changed=True))['availability']
            assert db.kv_get(key) == ''
            body.clear()
            for _ in range(2):
                with pytest.raises(PacketResponseError, match='missing availability'):
                    await client.alias_prices(SLUG)
                state = json.loads(db.kv_get(key))
                assert state['failures'] == 1
                state['retry_at'] = observed.isoformat()
                db.kv_set(key, json.dumps(state))
        finally:
            await client.close()
            db.close()
    asyncio.run(run())


def test_valid_no_bid_is_not_an_unknown_response():
    async def run():
        db = Database(':memory:'); calls = []
        body = copy.deepcopy(VALID)
        body['availability'][0].pop('highest_offer_cents')
        client = await make_client(db, calls, body)
        try:
            result = await client.alias_prices(SLUG)
            assert 'highest_offer_cents' not in result['availability'][0]
            assert not db.kv_get(client._unknown_price_key(SLUG))
        finally:
            await client.close(); db.close()
    asyncio.run(run())


def test_region_mismatch_stays_unknown_with_shorter_recovery_window():
    async def run():
        db = Database(':memory:'); calls = []
        body = copy.deepcopy(VALID); body['availability'][0]['variant']['region_id'] = '1'
        client = await make_client(db, calls, body)
        try:
            with pytest.raises(PacketResponseError, match='mismatch'):
                await client.alias_prices(SLUG)
            with pytest.raises(PacketResponseError, match='UNKNOWN'):
                await client.alias_prices(SLUG)
            state = json.loads(db.kv_get(client._unknown_price_key(SLUG)))
            assert datetime.fromisoformat(state['retry_at'])-datetime.fromisoformat(state['observed_at']) == timedelta(minutes=15)
            assert calls == [SLUG]
        finally:
            await client.close(); db.close()
    asyncio.run(run())
