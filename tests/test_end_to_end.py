"""Full existing workflow through real clients/parsers, with external HTTP replaced."""
import asyncio
import json
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import cli
from arb.config import AppConfig, RetailerConfig, Secrets
from arb.db import Database


@pytest.mark.parametrize('goat_enabled,stockx_bid,alias_contract', [
    (False, 145, False), (True, 145, False), (True, 95, False),
    (True, 95, True), (True, 145, True)])
def test_retail_oauth_catalog_market_delivery_dedup_and_restock(tmp_path, monkeypatch, goat_enabled, stockx_bid, alias_contract):
    cfg = AppConfig(db_path=str(tmp_path / "e2e.db"), retailers={
        "sns": RetailerConfig(categories=["/collections/sale"], request_delay_seconds=0,
                              max_pages=1, sitemap_slice_per_scan=1)})
    # Exercise the production reservation and transport hook on the same
    # temporary volume as the scanner. All HTTP still uses MockTransport.
    from arb.goat import budget
    from test_packet_daily_operation import policy
    monkeypatch.setenv("ARB_DB_PATH", cfg.db_path)
    monkeypatch.setenv("RAILWAY_SERVICE_ID", "test-service")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "test-environment")
    monkeypatch.setenv("ARB_PACKET_AUTHORITY", "test-service:test-environment")
    monkeypatch.setenv("PACKET_API_KEY", "test-packet")
    monkeypatch.setattr(budget, "LEDGER", cfg.db_file)
    ledger = Database(cfg.db_file)
    try:
        policy(ledger, daily=6000, catalog=1000)
    finally:
        ledger.close()
    cfg.profit.shipping_to_stockx_eur = 10
    cfg.stockx.min_request_interval_s = 0
    cfg.goat.enabled = goat_enabled
    cfg.goat.min_request_interval_s = 0
    secrets = Secrets(_env_file=None, stockx_client_id="test-client",
                      stockx_client_secret="test-secret", stockx_refresh_token="test-refresh",
                      stockx_api_key="test-api", packet_api_key="test-packet", discord_webhook_url=
                      "https://discord.com/api/webhooks/test/test")
    state = {"in_stock": True, "price": 79, "discord_ok": True}
    delivered, requests = [], []
    variant = {"productId": "p1", "variantId": "v1", "variantValue": "8.5",
               "sizeChart": {"availableConversions": [{"type": "eu", "size": "42"}]}}

    def handle(req):
        requests.append((req.method, req.url.host, req.url.path))
        if req.url.host == 'api.pckt.sh':
            assert req.headers['Authorization'] == 'Bearer test-packet'
            if req.url.path == '/v1/alias/search':
                return httpx.Response(200, json={'response': {'hits': [{
                    'product_template_id': 777, 'sku': 'HQ2010 005',
                    'slug': 'jordan-hq2010-005', 'single_gender': 'men'}]}})
            if req.url.path == '/v1/yahoo/fx':
                return httpx.Response(200, json={'chart': {'result': [{'meta': {
                    'symbol': 'USDEUR=X', 'regularMarketPrice': .9}}]}})
            if req.url.path == '/v1/alias/prices':
                return httpx.Response(200, json={'response': {'availability': [{
                    'variant': {'id': 'jordan-hq2010-005', 'region_id': '2',
                                'size': 8.5, 'product_condition': 'PRODUCT_CONDITION_NEW',
                                'packaging_condition': 'PACKAGING_CONDITION_GOOD_CONDITION'},
                    'highest_offer_cents': '26000'}]}}, headers=(
                        {'date': format_datetime(datetime.now(timezone.utc), usegmt=True)}
                        if alias_contract else {}))
        if req.url.host == "www.sneakersnstuff.com":
            if req.url.path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nAllow: /\n")
            if req.url.path == "/collections/sale":
                return httpx.Response(200, text='<a href="/products/jordan-hq2010-005">Jordan</a>')
            if req.url.path == "/sitemap.xml":
                return httpx.Response(200, text='<sitemapindex><sitemap><loc>https://www.sneakersnstuff.com/sitemap_products_1.xml</loc></sitemap></sitemapindex>')
            if req.url.path == "/sitemap_products_1.xml":
                return httpx.Response(200, text='<urlset><url><loc>https://www.sneakersnstuff.com/products/jordan-hq2010-005</loc></url></urlset>')
            if req.url.path == "/products/jordan-hq2010-005":
                node = {"@type": "Product", "sku": "HQ2010-005", "brand": "Jordan",
                        "name": "Jordan 1 Low", "offers": [{"sku": "HQ2010-005-8.5",
                        "gtin13": "1234567890123", "price": state["price"], "priceCurrency": "EUR",
                        "availability": "https://schema.org/" + ("InStock" if state["in_stock"] else "OutOfStock")}]}
                return httpx.Response(200, text='<script type="application/ld+json">'
                                      + json.dumps(node) + '</script>')
        if req.url.host == "accounts.stockx.com":
            assert req.method == "POST"
            return httpx.Response(200, json={"access_token": "test-access"})
        if req.url.host == "api.stockx.com":
            assert req.headers["Authorization"] == "Bearer test-access"
            assert req.headers["x-api-key"] == "test-api"
            if req.url.path == "/v2/catalog/search":
                return httpx.Response(200, json={"products": [{"productId": "p1",
                    "styleId": "HQ2010-005", "title": "Jordan 1 Low", "brand": "Jordan",
                    "urlKey": "jordan-1-low", "productAttributes": {"retailPrice": 140}}]})
            if req.url.path == "/v2/catalog/products/p1/variants":
                return httpx.Response(200, json=[variant])
            if req.url.path == "/v2/catalog/products/variants/gtins/1234567890123":
                return httpx.Response(200, json=variant)
            if req.url.path == "/v2/catalog/products/p1/market-data":
                return httpx.Response(200, json=[{"variantId": "v1", "currencyCode": "EUR",
                    "lowestAskAmount": "165", "highestBidAmount": str(stockx_bid)}])
        if req.url.host == "discord.com":
            if not state["discord_ok"]:
                return httpx.Response(500)
            delivered.append(json.loads(req.content)["content"])
            return httpx.Response(204)
        raise AssertionError(f"Unexpected external request: {req.method} {req.url}")

    factory = httpx.AsyncClient
    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: factory(transport=transport, **kw))
    monkeypatch.setattr(cli, "load_config", lambda path=None: cfg)
    monkeypatch.setattr(cli, "Secrets", lambda: secrets)
    monkeypatch.setattr("arb.stockx.client.StockXClient._throttle", AsyncMock())
    monkeypatch.setattr("arb.stockx.client.CrossProcessThrottle.wait_turn", AsyncMock())
    args = SimpleNamespace(config=None, provider="official", dry_run=False, once=True,
                           retailer="sns", limit=None, backfill=False, force_fresh=False)

    async def scenario():
        if stockx_bid == 95 and not alias_contract:
            # Missing HTTP freshness metadata leaves this profitable-looking
            # Packet response UNKNOWN: do not attempt Discord delivery or cache it.
            for _ in range(2):
                assert await cli._cmd_scan(args) == 0
            assert delivered == []
            assert not any(host == 'discord.com' for _,host,_ in requests)
            db = Database(cfg.db_file)
            assert db.conn.execute('SELECT count(*) FROM opportunities').fetchone()[0] == 0
            assert db.conn.execute('SELECT count(*) FROM goat_snapshots').fetchone()[0] == 0
            db.close()
            return
        # A failed send leaves the opportunity available for the next scan.
        state["discord_ok"] = False
        assert await cli._cmd_scan(args) == 1
        db = Database(cfg.db_file)
        assert db.conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 0
        db.close()
        state["discord_ok"] = True
        assert await cli._cmd_scan(args) == 0
        assert len(delivered) == 1
        assert "US 8.5" in delivered[0] and "HQ2010-005" in delivered[0]
        assert 'SELL NOW on GOAT' not in delivered[0]
        assert 'GOAT sell now (Alias)' not in delivered[0]
        if stockx_bid == 145:
            assert "€+38.60" in delivered[0] and 'Müü StockX:' in delivered[0]
        else:
            assert 'Müü StockX:' not in delivered[0]
        assert ('Müü GOAT:' in delivered[0]) is alias_contract
        if alias_contract and stockx_bid == 145:
            assert 'Suurim kasum: GOAT' in delivered[0]
        assert await cli._cmd_scan(args) == 0
        assert len(delivered) == 1
        state["in_stock"] = False
        assert await cli._cmd_scan(args) == 0
        state["in_stock"] = True
        assert await cli._cmd_scan(args) == 0
        assert len(delivered) == 2 and "[restock]" in delivered[-1]
        # Report must actually revisit the retailer rather than trust its old row.
        state["price"] = 200
        assert await cli._cmd_report(SimpleNamespace(config=None, no_verify=False, limit=25)) == 0
        db = Database(cfg.db_file)
        try:
            assert db.conn.execute("SELECT price FROM retail_products").fetchone()[0] == 200
            assert db.api_requests_last_24h() == len([r for r in requests
                        if r[1] in {"accounts.stockx.com", "api.stockx.com"}])
            assert len([r for r in requests if r[1] == "accounts.stockx.com"]) == 1
            assert db.conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 1
            assert db.goat_api_credits_last_24h() == sum(
                .5 if r[2] == '/v1/yahoo/fx' else 1 for r in requests if r[1] == 'api.pckt.sh')
        finally:
            db.close()
    asyncio.run(scenario())
