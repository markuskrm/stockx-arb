import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from arb.config import GoatConfig
from arb.db import Database
from arb.goat import ecb
from arb.goat.client import PacketClient, PacketError
from arb.goat.market import FX_KV_KEY, FX_RETRY_KEY, FX_SOURCE_KEY, GoatMarket


def feed(day="2026-12-11", rate="1.25", currency="USD"):
    return (f'<Envelope xmlns="{ecb.NS[1:-1]}"><Cube><Cube time="{day}">'
            f'<Cube currency="{currency}" rate="{rate}"/></Cube></Cube></Envelope>').encode()


def test_ecb_inverts_usd_per_euro_and_accepts_weekend():
    assert ecb.parse_daily(feed(), date(2026, 12, 14)) == (.8, date(2026, 12, 11))


@pytest.mark.parametrize("data", [feed(rate="nan"), feed(rate="0"), feed(rate="500"),
    feed(currency="GBP"), feed(day="2026-12-15"), feed(day="2026-12-09")])
def test_rejects_bad_rates_and_dates(data):
    with pytest.raises(ValueError):
        ecb.parse_daily(data, date(2026, 12, 14))


@pytest.fixture
def db():
    database = Database(":memory:")
    yield database
    database.close()


def test_real_client_404_falls_back_once_and_refunds_credit(db, monkeypatch):
    today = datetime.now(timezone.utc).date()
    fallback = AsyncMock(return_value=(.8, today))
    monkeypatch.setattr(ecb, "fetch_daily", fallback)

    async def run():
        cfg = GoatConfig()
        client = PacketClient("offline", db, cfg)
        await client.close()
        client._throttle = AsyncMock()
        client._http = httpx.AsyncClient(base_url="https://example.invalid",
            transport=httpx.MockTransport(lambda req: httpx.Response(404)))
        try:
            for _ in range(3):
                assert await GoatMarket(client, db, cfg).usd_to_eur() == .8
            assert db.kv_get(FX_SOURCE_KEY) == f"ecb:{today}"
            assert db.goat_api_credits_last_24h() == 0
            assert db.conn.execute("SELECT count(*) FROM packet_usage").fetchone()[0] == 1
            fallback.assert_awaited_once()
        finally:
            await client.close()
    asyncio.run(run())


def test_failure_cooldown_shared_and_packet_recovers(db, monkeypatch):
    client = AsyncMock()
    client.fx_rate.side_effect = PacketError(0, "timeout", "/v1/yahoo/fx")
    fallback = AsyncMock(side_effect=httpx.ReadTimeout("offline"))
    monkeypatch.setattr(ecb, "fetch_daily", fallback)
    now = datetime.now(timezone.utc)
    db.kv_set(FX_KV_KEY, f".9|{(now-timedelta(hours=7)).isoformat()}")
    def rate():
        return asyncio.run(GoatMarket(client, db, GoatConfig()).usd_to_eur())
    assert rate() == .9
    db.kv_set(FX_KV_KEY, f".9|{(now-timedelta(hours=25)).isoformat()}")
    assert rate() is None
    client.fx_rate.assert_awaited_once()
    fallback.assert_awaited_once()
    db.kv_set(FX_RETRY_KEY, "0")
    client.fx_rate.side_effect = None
    client.fx_rate.return_value = {"chart": {"result": [{"meta": {
        "symbol": "USDEUR=X", "regularMarketPrice": .92}}]}}
    assert rate() == .92
    assert db.kv_get(FX_SOURCE_KEY) == "packet"
    fallback.assert_awaited_once()
