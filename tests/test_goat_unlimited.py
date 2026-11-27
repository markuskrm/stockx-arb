"""No implicit daily/hourly GOAT credit cap; actual provider refusals still apply."""
import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from arb.config import AppConfig, GoatConfig
from arb.dashboard import collect_stats
from arb.db import Database
from arb.goat.client import PacketClient, PacketProviderCreditsExhausted
from arb.goat.market import GoatMarket


def test_unlimited_scanner_ignores_old_local_cooldown_and_keeps_accounting():
    async def scenario():
        db = Database(':memory:')
        cfg = GoatConfig()
        assert cfg.daily_credit_budget is None
        db.reserve_goat_api_request(2000, None)
        db.kv_set('packet:pause_until', (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat())
        client = PacketClient('test', db, cfg)
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh',
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={'hits': []})))
        client._throttle = AsyncMock()
        market = GoatMarket(client, db, cfg)
        try:
            assert market.active
            for _ in range(5):
                assert await client.alias_search('sku') == []
            assert db.goat_api_credits_last_24h() == 2005
            assert client._throttle.wait_turn.await_count == 5
        finally:
            await client.close()
            db.close()
    asyncio.run(scenario())


def test_unlimited_still_respects_actual_packet_credit_refusal():
    async def scenario():
        db = Database(':memory:')
        cfg = GoatConfig()
        client = PacketClient('test', db, cfg)
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh',
            transport=httpx.MockTransport(lambda r: httpx.Response(426, json={'message': 'Out of credits'})))
        client._throttle = AsyncMock()
        try:
            with pytest.raises(PacketProviderCreditsExhausted):
                await client.alias_search('sku')
            assert db.goat_api_credits_last_24h() == 0
            assert db.kv_get('packet:provider_pause_until') is not None
            assert not GoatMarket(client, db, cfg).active
            with pytest.raises(PacketProviderCreditsExhausted):
                await client.alias_search('another-sku')
            assert client._throttle.wait_turn.await_count == 1
        finally:
            await client.close()
            db.close()
    asyncio.run(scenario())


def test_unlimited_usage_is_reported_without_a_percentage(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / 'state.db'))
    db = Database(cfg.db_file)
    try:
        db.reserve_goat_api_request(2000, None)
        stats = collect_stats(cfg)
        assert stats['goat']['budget'] is None
        assert stats['goat']['percent'] is None
        assert stats['goat']['credits_24h'] == 2000
    finally:
        db.close()
