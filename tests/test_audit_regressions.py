"""Acceptance regressions from the 2026-10-26 audit; no external requests."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, StockXConfig
from arb.db import Database
from arb.models import Product
from arb.scanner import _evaluate_product, _product_from_row, run_scan
from arb.stockx.catalog import CatalogResolver
from arb.stockx.client import BudgetExhausted, StockXClient
from arb.stockx.market import FixtureProvider


@pytest.fixture
def pipeline():
    db = Database(":memory:")
    fixtures.seed_catalog(db)
    cfg = AppConfig(retailers={"ballzy": RetailerConfig()})
    resolver = CatalogResolver(None, db, 3)
    provider = FixtureProvider(fixtures.market_data())
    try:
        yield cfg, db, resolver, provider
    finally:
        db.close()


def evaluate(pipeline, product, scraper=None):
    cfg, db, resolver, provider = pipeline
    return asyncio.run(_evaluate_product(
        product, cfg, db, resolver, provider, scraper, allow_market_call=True))


def test_scan_delivery_and_dedup_end_to_end(pipeline):
    cfg, db, resolver, provider = pipeline
    scraper = AsyncMock()
    scraper.scan.return_value = [fixtures.retail_products()[0]]
    notifier = AsyncMock()
    notifier.send.return_value = True

    async def scenario():
        with patch("arb.scanner.create_scraper", return_value=scraper):
            first = await run_scan("ballzy", cfg, db, resolver, provider, notifier)
            second = await run_scan("ballzy", cfg, db, resolver, provider, notifier)
        assert first.alerts_sent == 1
        assert second.alerts_sent == 0
        assert db.conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 1
        assert db.conn.execute("SELECT count(*) FROM scan_log").fetchone()[0] == 2
    asyncio.run(scenario())


def test_enriched_implausible_price_is_blocked(pipeline):
    product = fixtures.retail_products()[0]
    product.price_verified = False
    confirmed = product.model_copy(update={"price": 1.0, "price_verified": True})
    scraper = AsyncMock()
    scraper.enrich.return_value = confirmed
    opps, _ = evaluate(pipeline, product, scraper)
    assert opps == []


def test_enriched_foreign_currency_is_blocked(pipeline):
    product = fixtures.retail_products()[0]
    product.price_verified = False
    confirmed = product.model_copy(update={"currency": "USD", "price_verified": True})
    scraper = AsyncMock()
    scraper.enrich.return_value = confirmed
    opps, _ = evaluate(pipeline, product, scraper)
    assert opps == []


def test_ballzy_missing_variant_stock_cannot_be_verified(pipeline):
    from arb.retailers.ballzy import BallzyScraper

    product = fixtures.retail_products()[0]
    product.price_verified = False
    scraper = BallzyScraper(RetailerConfig())
    scraper.fetcher.get = AsyncMock(return_value='<script type="application/ld+json">'
        '{"@type":"Product","offers":{"price":79,"priceCurrency":"EUR",'
        '"availability":"https://schema.org/InStock"}}</script>')

    async def scenario():
        try:
            cfg, db, resolver, provider = pipeline
            opps, _ = await _evaluate_product(product, cfg, db, resolver, provider,
                                              scraper, allow_market_call=True)
            assert not opps or all(o.retail.size_stock_unverified for o in opps)
        finally:
            await scraper.close()
    asyncio.run(scenario())


def test_sns_does_not_apply_unavailable_size_price_to_available_size(pipeline):
    from arb.retailers.sns import SnsScraper

    node = {"@type": "Product", "name": "Air Jordan 1 Low", "brand": "Jordan",
            "sku": "HQ2010-005", "offers": [
                {"sku": "HQ2010-005-7", "price": 20, "priceCurrency": "EUR",
                 "availability": "https://schema.org/OutOfStock"},
                {"sku": "HQ2010-005-8.5", "price": 200, "priceCurrency": "EUR",
                 "availability": "https://schema.org/InStock"}]}
    scraper = SnsScraper(RetailerConfig())
    scraper.fetcher.get = AsyncMock(return_value='<script type="application/ld+json">'
                                   + json.dumps(node) + '</script>')

    async def scenario():
        try:
            product = await scraper._fetch_product("nike-hq2010-005")
            cfg, db, resolver, provider = pipeline
            opps, _ = await _evaluate_product(product, cfg, db, resolver, provider,
                                              scraper, allow_market_call=True)
            assert opps == []  # EUR 145 bid cannot cover EUR 200 actual size price
        finally:
            await scraper.close()
    asyncio.run(scenario())


def test_scan_realerts_when_the_same_size_restocks(pipeline):
    cfg, db, resolver, provider = pipeline
    product = fixtures.retail_products()[0]
    gone = product.model_copy(deep=True)
    gone.sizes[0].in_stock = False
    scraper = AsyncMock()
    scraper.scan.side_effect = [[product], [gone], [product]]
    notifier = AsyncMock()
    notifier.send.return_value = True

    async def scenario():
        with patch("arb.scanner.create_scraper", return_value=scraper):
            for _ in range(3):
                await run_scan("ballzy", cfg, db, resolver, provider, notifier)
        assert notifier.send.await_count == 2
    asyncio.run(scenario())


def test_expensive_listing_does_not_hide_profitable_listing_from_watch(pipeline):
    _, db, _, _ = pipeline
    cheap = fixtures.retail_products()[0]
    evaluate(pipeline, cheap)
    expensive = cheap.model_copy(update={"retailer": "other", "price": 400.0})
    evaluate(pipeline, expensive)
    assert db.get_watch(fixtures.FIX_PRODUCT_ID)["best_profit"] >= 25


def test_weekend_watch_roundtrip_preserves_retailer_sku(pipeline):
    _, db, _, _ = pipeline
    product = Product(retailer="weekend", name="Nike", style_code="DM0113-100",
                      retailer_sku="NIDM0113-100", price=50, url="https://www.weekend.ee/p.html")
    db.upsert_retail_product(product)
    row = dict(db.conn.execute("SELECT * FROM retail_products").fetchone())
    assert _product_from_row(row).retailer_sku == "NIDM0113-100"


def test_api_retry_cannot_exceed_daily_budget(pipeline, monkeypatch):
    _, db, _, _ = pipeline
    tokens = AsyncMock()
    tokens.get_access_token.return_value = "fake"
    tokens.secrets.stockx_api_key = "fake"
    client = StockXClient(tokens, db, StockXConfig(daily_request_budget=1))
    client._throttle = AsyncMock()
    original_http = client._http
    client._http = httpx.AsyncClient(base_url="https://stockx.test", transport=httpx.MockTransport(
        lambda req: httpx.Response(500, json={"errorMessage": "temporary"})))
    monkeypatch.setattr("arb.stockx.client.asyncio.sleep", AsyncMock())

    async def scenario():
        try:
            try:
                await client.get("/catalog/search")
            except (BudgetExhausted, httpx.HTTPStatusError):
                pass
            assert db.api_requests_last_24h() <= 1
        finally:
            await client.close()
            await original_http.aclose()
    asyncio.run(scenario())


def test_budget_abort_does_not_stamp_success_heartbeat(pipeline):
    cfg, db, resolver, provider = pipeline
    scraper = AsyncMock()
    scraper.scan.return_value = [fixtures.retail_products()[0]]
    provider.get_market_data = AsyncMock(side_effect=BudgetExhausted("exhausted"))

    async def scenario():
        with patch("arb.scanner.create_scraper", return_value=scraper):
            await run_scan("ballzy", cfg, db, resolver, provider, AsyncMock())
        assert db.kv_get("scanner_heartbeat") is None
    asyncio.run(scenario())


def test_selftest_ps5_actually_reaches_region_guard(pipeline):
    _, db, _, _ = pipeline
    evaluate(pipeline, fixtures.retail_products()[3])
    assert "region_marker_unconfirmed" in [r["reason"] for r in db.list_reviews()]


def test_live_report_reprices_with_current_retailer_policy(pipeline, tmp_path, capsys):
    from types import SimpleNamespace
    from arb import cli

    cfg, _, _, _ = pipeline
    cfg.filters.min_profit_eur = 0
    product = fixtures.retail_products()[0]
    product.price = 140
    product.discount_pct = 0.20  # old promotion; current config has no discount
    opps, _ = evaluate(pipeline, product)
    assert opps
    cfg.db_path = str(tmp_path / "report.db")
    db = Database(cfg.db_file)
    try:
        db.upsert_retail_product(product)
        db.record_alert(opps[0].key, opps[0].sell_now.profit, True, opps[0].model_dump_json())
    finally:
        db.close()
    provider = pipeline[3]
    scraper = AsyncMock()
    scraper.enrich.return_value = product.model_copy(deep=True)
    with patch.object(cli, "load_config", return_value=cfg), \
         patch.object(cli, "Secrets", return_value=SimpleNamespace(stockx_configured=True)), \
         patch.object(cli, "StockXClient", return_value=AsyncMock()), \
         patch.object(cli, "StockXOfficialProvider", return_value=provider), \
         patch("arb.retailers.create_scraper", return_value=scraper):
        asyncio.run(cli._cmd_report(SimpleNamespace(config=None, no_verify=False, limit=25)))
    assert "LIVE SELL-NOW OPPORTUNITIES: 0" in capsys.readouterr().out


def test_dry_run_cannot_suppress_the_next_real_notification(pipeline, tmp_path):
    from types import SimpleNamespace
    from arb import cli
    from arb.notify import ConsoleNotifier

    cfg = pipeline[0]
    cfg.db_path = str(tmp_path / "dry-run.db")
    seed = Database(cfg.db_file)
    fixtures.seed_catalog(seed)
    seed.close()
    scraper = AsyncMock()
    scraper.scan.return_value = [fixtures.retail_products()[0]]
    real_notifier = AsyncMock()
    real_notifier.send.return_value = True
    args = SimpleNamespace(config=None, provider="official", dry_run=True,
                           once=True, retailer="ballzy", limit=None, backfill=False,
                           force_fresh=False)

    def build_stockx(cfg, secrets, db):
        return AsyncMock(), CatalogResolver(None, db, 3), FixtureProvider(fixtures.market_data())

    async def scenario():
        with patch.object(cli, "load_config", return_value=cfg), \
             patch.object(cli, "Secrets", return_value=SimpleNamespace(stockx_configured=True)), \
             patch.object(cli, "_build_stockx", side_effect=build_stockx), \
             patch.object(cli, "_build_notifier", side_effect=lambda cfg, secrets, dry:
                          ConsoleNotifier() if dry else real_notifier), \
             patch("arb.scanner.create_scraper", return_value=scraper):
            assert await cli._cmd_scan(args) == 0
            args.dry_run = False
            assert await cli._cmd_scan(args) == 0
        assert real_notifier.send.await_count == 1
    asyncio.run(scenario())


def test_goat_listing_price_is_not_a_sell_now_offer():
    # A14, re-pointed at the shipped parser: the KicksDB key-guessing parser
    # it was written against was replaced by Packet's documented
    # /v1/alias/prices body, where only highest_offer_cents is an offer.
    market = pytest.importorskip("arb.goat.market")
    listing_only = {"availability": [{
        "lowest_price_cents": "15000", "last_sold_price_cents": "14800",
        "variant": {"size": 8.5, "product_condition": "PRODUCT_CONDITION_NEW",
                    "packaging_condition": "PACKAGING_CONDITION_GOOD_CONDITION"}}]}
    assert market.parse_alias_prices(listing_only, 0.9, 0.02) == []
    old_shape = {"data": {"listings": [{"size": "8.5", "price": 150,
                                        "currency": "EUR"}]}}
    assert market.parse_alias_prices(old_shape, 0.9, 0.02) == []
