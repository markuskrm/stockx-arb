"""Observed public EE payloads; a block/error must never mean no offer."""
import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import cli
from arb.goat.public import PublicOfferClient, PublicOfferError, parse_public_offers


NIKE = [{"size": 12, "offerAmountCents": {
    "currency": "EUR", "amount": 12600, "amountUsdCents": 13800}}]


def test_observed_ee_offer_is_138_usd_not_display_eur_or_packet_675():
    [offer] = parse_public_offers(NIKE)
    assert offer.size == "12" and offer.amount_usd_cents == 13800


def test_confirmed_empty_romaleos_response_is_no_offers():
    assert parse_public_offers([]) == ()


@pytest.mark.parametrize("body", [None, {}, {"offers": []}, {"error": "blocked"},
    [None], [{"size": True, "offerAmountCents": NIKE[0]["offerAmountCents"]}],
    [{"size": 12, "lastSoldPriceCents": {"amountUsdCents": 104000}}],
    [{"size": 12, "offerAmountCents": {"currency": "EUR", "amount": 12600}}],
    [{"size": 12, "offerAmountCents": {"currency": "USD", "amountUsdCents": True}}],
    [{"size": 12, "offerAmountCents": {"currency": "USD", "amountUsdCents": 0}}],
    NIKE + NIKE])
def test_unreadable_or_ambiguous_data_is_unknown(body):
    with pytest.raises(PublicOfferError):
        parse_public_offers(body)


def client_for(handler, monkeypatch):
    factory = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw:
        factory(transport=httpx.MockTransport(handler), **kw))
    client = PublicOfferClient()
    client._throttle.wait_turn = AsyncMock()
    return client


def test_live_request_is_exact_product_ee_without_account_and_uses_source_date(monkeypatch):
    def handler(req):
        assert req.url.host == 'www.goat.com'
        assert req.url.path == '/web-api/v1/highest_offers'
        assert dict(req.url.params) == {'productTemplateId': '1715592', 'countryCode': 'EE'}
        assert 'authorization' not in req.headers and 'cookie' not in req.headers
        return httpx.Response(200, json=NIKE, headers={
            'Date': format_datetime(datetime.now(timezone.utc), usegmt=True)})
    client = client_for(handler, monkeypatch)
    async def run():
        try:
            result = await client.fetch('1715592')
            assert result.currency == 'USD' and result.country_code == 'EE'
            assert result.offers[0].amount_usd_cents == 13800
        finally:
            await client.close()
    asyncio.run(run())


@pytest.mark.parametrize('status', [301, 403, 404, 429, 500])
def test_http_failure_is_unknown_and_not_retried_or_followed(monkeypatch, status):
    calls = []
    def handler(req):
        calls.append(req)
        return httpx.Response(status, headers={'Location': 'https://example.test/other'})
    client = client_for(handler, monkeypatch)
    async def run():
        try:
            with pytest.raises(PublicOfferError, match=f'HTTP {status}'):
                await client.fetch('658296')
        finally:
            await client.close()
    asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize('headers', [{}, {'Date': 'invalid'},
    {'Date': format_datetime(datetime.now(timezone.utc) - timedelta(hours=1), usegmt=True)},
    {'Date': format_datetime(datetime.now(timezone.utc), usegmt=True), 'Age': '3600'}])
def test_missing_or_stale_freshness_cannot_confirm_even_an_empty_response(monkeypatch, headers):
    client = client_for(lambda req: httpx.Response(200, json=[], headers=headers), monkeypatch)
    async def run():
        try:
            with pytest.raises(PublicOfferError):
                await client.fetch('658296')
        finally:
            await client.close()
    asyncio.run(run())


def test_paused_diagnostic_does_not_need_secrets_or_build_trading_clients(monkeypatch, capsys):
    monkeypatch.setattr(cli, 'Secrets', lambda *a, **kw: pytest.fail('No credentials needed'))
    monkeypatch.setattr(cli, '_build_goat', lambda *a, **kw: pytest.fail('No automatic GOAT'))
    monkeypatch.setattr(PublicOfferClient, 'fetch',
                        AsyncMock(side_effect=PublicOfferError('GOAT HTTP 403; offers UNKNOWN')))
    assert asyncio.run(cli._cmd_goat_public(SimpleNamespace(product_id='658296'))) == 2
    text = capsys.readouterr().out
    assert '"status": "unknown"' in text and 'HTTP 403' in text
    assert '"status": "no_offers"' not in text
