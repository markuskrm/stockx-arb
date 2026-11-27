"""EU request scope cannot manufacture EE eligibility or turn errors into absence."""
import asyncio
import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import cli
from arb.config import AppConfig, GoatConfig
from arb.db import Database
from arb.goat.client import PacketClient, PacketResponseError, validate_alias_prices
from arb.goat.market import FX_KV_KEY, GoatMarket, packet_snapshot_key, parse_alias_prices
from arb.models import GoatProduct


SLUG = 'one-piece-x-nike-air-max-plus-ope-ope-iw1282-600'
VALID = {'availability': [{'variant': {'id': SLUG, 'size': 12, 'region_id': '2',
    'product_condition': 'PRODUCT_CONDITION_NEW',
    'packaging_condition': 'PACKAGING_CONDITION_GOOD_CONDITION'},
    'highest_offer_cents': '10800', 'last_sold_price_cents': '30000'}]}


@pytest.mark.parametrize('wrapped', [False, True])
def test_exact_regional_response_remains_unverified(wrapped):
    body = {'response': VALID} if wrapped else VALID
    raw = validate_alias_prices(body, SLUG)
    [quote] = parse_alias_prices(raw, .9, .02)
    assert quote.offer_usd == 108
    assert quote.country_code is None and not quote.execution_verified


@pytest.mark.parametrize('body', [None, {}, [], {'availability': []},
    {'availability': None}, {'availability': 'oops'}, {'availability': [None]},
    {'response': {}}, {'error': 'upstream unavailable'}])
def test_http_success_without_valid_market_is_unknown(body):
    with pytest.raises(PacketResponseError):
        validate_alias_prices(body, SLUG)


@pytest.mark.parametrize('field,value', [('id', 'different-product'), ('id', None),
    ('product_condition', None), ('product_condition', 'PRODUCT_CONDITION_USED'),
    ('packaging_condition', None), ('packaging_condition', 'PACKAGING_CONDITION_NO_ORIGINAL_BOX'),
    ('region_id', None), ('region_id', '1'), ('region_id', 'ALIAS_REGION_EU'),
    ('size', None), ('size', True), ('size', '12'), ('size', float('nan')),
    ('size', float('inf')), ('size', 0)])
def test_wrong_or_missing_row_identity_is_unknown(field, value):
    body = copy.deepcopy(VALID)
    body['availability'][0]['variant'][field] = value
    with pytest.raises(PacketResponseError):
        validate_alias_prices(body, SLUG)


@pytest.mark.parametrize('value', [True, -1, '-1', 10800.5, '10800.5', 'NaN',
                                  'Infinity', '', {}, 10**20])
def test_invalid_bid_is_unknown(value):
    body = copy.deepcopy(VALID)
    body['availability'][0]['highest_offer_cents'] = value
    with pytest.raises(PacketResponseError):
        validate_alias_prices(body, SLUG)


def test_duplicate_size_is_not_resolved_by_taking_larger_bid():
    body = copy.deepcopy(VALID)
    other = copy.deepcopy(body['availability'][0])
    other['variant']['size'] = 12.0
    other['highest_offer_cents'] = '99900'
    body['availability'].append(other)
    with pytest.raises(PacketResponseError):
        validate_alias_prices(body, SLUG)


@pytest.mark.parametrize('value', [None, 0, '0'])
def test_valid_row_without_bid_never_falls_back_to_last_sale(value):
    body = copy.deepcopy(VALID)
    body['availability'][0]['highest_offer_cents'] = value
    assert parse_alias_prices(validate_alias_prices(body, SLUG), .9, .02) == []


@pytest.mark.parametrize('value', ['inf', 'NaN', float('inf')])
def test_legacy_parser_also_rejects_nonfinite_money(value):
    body = copy.deepcopy(VALID)
    body['availability'][0]['highest_offer_cents'] = value
    assert parse_alias_prices(body, .9, .02) == []


@pytest.mark.parametrize('response', [httpx.Response(200, json={}),
    httpx.Response(200, content='not-json'), httpx.Response(404, json={})])
def test_failed_live_check_does_not_overwrite_previous_snapshot(response):
    async def run():
        db = Database(':memory:')
        db.kv_set(FX_KV_KEY, '.9|' + datetime.now(timezone.utc).isoformat())
        old = parse_alias_prices(VALID, .9, .02)
        key = packet_snapshot_key('1715592')
        db.put_goat_snapshot(key, old, VALID)
        client = PacketClient('fake-test-key', db, GoatConfig())
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh',
            transport=httpx.MockTransport(lambda r: response))
        client._throttle = AsyncMock()
        market = GoatMarket(client, db, GoatConfig())
        try:
            quotes, fresh = await market.quotes(GoatProduct(product_id='1715592', slug=SLUG), 0)
            assert quotes is None and not fresh and market.last_error
            assert db.get_goat_snapshot(key, 10) == old
            assert db.goat_api_credits_last_24h() == (1 if response.status_code == 200 else 0)
        finally:
            await market.close()
            db.close()
    asyncio.run(run())


@pytest.mark.parametrize('body', [{}, None, {'hits': None}, {'hits': ['bad']}, []])
def test_failed_catalog_response_cannot_be_negative_cached(body):
    async def run():
        db = Database(':memory:')
        client = PacketClient('fake-test-key', db, GoatConfig())
        client.get = AsyncMock(return_value=body)
        try:
            with pytest.raises(PacketResponseError):
                await client.alias_search('IW1282 600')
        finally:
            await client.close()
            db.close()
    asyncio.run(run())


def test_explicit_packet_diagnostic_works_while_automatic_goat_is_paused(monkeypatch, capsys, tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / 'cli.db'))
    client = SimpleNamespace(alias_search=AsyncMock(return_value=[]), close=AsyncMock())
    monkeypatch.setattr(cli, 'load_config', lambda _: cfg)
    monkeypatch.setattr(cli, 'Secrets', lambda: SimpleNamespace(packet_configured=True, packet_api_key='fake'))
    monkeypatch.setattr('arb.goat.client.PacketClient', lambda *a: client)
    result = asyncio.run(cli._cmd_goat(SimpleNamespace(config=None, code='IW1282-600', compare=False)))
    assert result == 1  # no catalog match, rather than refusing because GOAT is paused
    assert cfg.goat.enabled is False
    assert 'ALIAS_REGION_EU' in capsys.readouterr().out
    client.alias_search.assert_awaited_once()
    client.close.assert_awaited_once()
