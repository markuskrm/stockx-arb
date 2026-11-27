"""False retail confirmations, venue isolation, shared pacing and quota reserves."""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, GoatConfig, RetailerConfig, StockXConfig
from arb.db import Database
from arb.goat.client import PacketClient, PacketDiscoveryDeferred
from arb.models import MarketData, RetailSize
from arb.retailers.base import PoliteFetcher
from arb.retailers.sportland import SportlandScraper
from arb.retailers.teamsport import TeamsportScraper
from arb.scanner import _build_opportunity, _stockx_or_alias_only
from arb.stockx.client import StockXClient
from arb.stockx.market import StockXOfficialProvider


@pytest.mark.parametrize('change', ['missing_price', 'wrong_sku', 'missing_currency', 'nan', 'valid'])
def test_sportland_requires_current_price_and_same_identity(change):
    async def scenario():
        scraper = SportlandScraper(RetailerConfig())
        p = fixtures.retail_products()[0].model_copy(deep=True)
        p.style_code = 'HQ2010-005'
        item = {'sku': 'HQ2010_005', 'stock_status': 'IN_STOCK',
                'price_range': {'minimum_price': {'final_price': {'value': 89, 'currency': 'EUR'}}}}
        if change == 'missing_price':
            item['price_range'] = {}
        elif change == 'wrong_sku':
            item['sku'] = 'OTHER_999'
        elif change == 'missing_currency':
            item['price_range']['minimum_price']['final_price'].pop('currency')
        elif change == 'nan':
            item['price_range']['minimum_price']['final_price']['value'] = float('nan')
        scraper._graphql = AsyncMock(return_value={'products': {'items': [item]}})
        try:
            result = await scraper.enrich(p)
            if change == 'valid':
                assert result.price_verified and result.price == 89
            else:
                assert result is None
        finally:
            await scraper.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('config', [None, {'attributes': {'93': {'code': 'size', 'options': []}}},
    {'attributes': {'93': {'code': 'size', 'options': [{'label': '8.5', 'products': ['1']}] }},
     'salable': {}}])
def test_teamsport_cannot_reuse_previous_stock(config):
    async def scenario():
        scraper = TeamsportScraper(RetailerConfig())
        p = fixtures.retail_products()[0].model_copy(deep=True)
        p.sizes = [RetailSize(label='8.5', system='US', in_stock=True)]
        html = '<div class="product-info-main"><span data-price-amount="79"></span></div>'
        if config is not None:
            html += '<script>{"jsonConfig":' + json.dumps(config) + '}</script>'
        scraper.fetcher.get = AsyncMock(return_value=html)
        try:
            result = await scraper.enrich(p)
            assert result is None or (not result.in_stock and result.sizes == [])
        finally:
            await scraper.close()
    asyncio.run(scenario())


def test_known_crawl_delay_is_preserved_for_new_processes(tmp_path):
    path = tmp_path / 'host.db'
    first, second = Database(path), Database(path)
    try:
        first.goat_api_credits_last_24h()  # housekeeping must leave no open transaction
        assert first.retailer_host_turn('crawl.test', 10, 1000) == 0
        assert second.retailer_host_turn('crawl.test', 1, 1002) == 8
    finally:
        first.close()
        second.close()


def test_real_stockx_503_keeps_alias_fallback(monkeypatch):
    async def scenario():
        db = Database(':memory:')
        fixtures.seed_catalog(db)
        cfg = AppConfig()
        cfg.goat.enabled = True
        tokens = SimpleNamespace(secrets=SimpleNamespace(stockx_api_key='test'),
                                 get_access_token=AsyncMock(return_value='test'))
        client = StockXClient(tokens, db, StockXConfig())
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.stockx.com',
            transport=httpx.MockTransport(lambda r: httpx.Response(503)))
        client._throttle = AsyncMock()
        monkeypatch.setattr('arb.stockx.client.MAX_RETRIES', 0)
        sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID)
        variants = db.get_variants(sx.product_id)
        try:
            data, failed = await _stockx_or_alias_only(
                StockXOfficialProvider(client, db, cfg.stockx), sx, variants,
                SimpleNamespace(active=True), cfg)
            assert failed and data and all(m.highest_bid is None for m in data.values())
        finally:
            await client.close()
            db.close()
    asyncio.run(scenario())


def test_zero_profit_never_creates_a_buy_candidate():
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.filters.min_profit_eur = 0
    try:
        sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID)
        v = db.get_variants(sx.product_id)[0]
        p = fixtures.retail_products()[0].model_copy(update={'price': 125})
        assert _build_opportunity(p, '42', '8.5', sx, v,
            MarketData(variant_id=v.variant_id, highest_bid=150), 1, cfg) is None
    finally:
        db.close()


def test_host_pacing_and_cooldown_survive_new_fetchers(tmp_path):
    async def scenario():
        path = tmp_path / 'state.db'
        dbs = [Database(path), Database(path)]
        arrivals = []
        limited = False
        def respond(request):
            if request.url.path == '/robots.txt':
                return httpx.Response(200, text='User-agent: *\nAllow: /\n')
            arrivals.append(time.time())
            return httpx.Response(429 if limited else 200, text='ok', headers={'Retry-After': '7200'})
        fetchers = [PoliteFetcher(.04, db) for db in dbs]
        try:
            for f in fetchers:
                await f._http.aclose()
                f._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
            await asyncio.gather(*(f.get('https://paced.test/product') for f in fetchers))
            assert arrivals[1] - arrivals[0] >= .04
            limited = True
            assert await fetchers[0].get('https://paced.test/product') is None
            count = len(arrivals)
            assert await fetchers[1].get('https://paced.test/product') is None
            assert len(arrivals) == count  # no immediate retry or other instance bypass
            assert dbs[1].retailer_host_cooldown('paced.test') >= time.time() + 7190
        finally:
            for f in fetchers:
                await f.close()
            for db in dbs:
                db.close()
    asyncio.run(scenario())


def test_discovery_cannot_consume_confirmation_reserve():
    async def scenario():
        db = Database(':memory:')
        cfg = GoatConfig(daily_credit_budget=100)
        client = PacketClient('test', db, cfg)
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh',
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
        client._throttle.wait_turn = AsyncMock()
        try:
            for _ in range(3):  # hourly discovery cap is 80/24 credits
                await client.get('/v1/alias/prices')
            with pytest.raises(PacketDiscoveryDeferred):
                await client.get('/v1/alias/prices')
            with client.confirmation():
                await client.get('/v1/alias/prices')
            assert db.goat_api_credits_last_24h() == 4
            assert db.kv_get('packet:pause_until') is None
        finally:
            await client.close()
            db.close()
    asyncio.run(scenario())
