"""Existing StockX workflow: confirmation, stock, quota and failure recovery."""
import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, Secrets, StockXConfig
from arb.dashboard import collect_stats
from arb.db import Database
from arb.models import Product, RetailSize
from arb.retailers.apollo import ApolloScraper, SITEMAP_INDEX, set_number_from_name
from arb.retailers.base import PoliteFetcher, ScrapeError
from arb.retailers.overkill import OverkillScraper
from arb.scanner import (_evaluate_product, _maybe_alert, _product_from_row,
                         run_scan, run_watch_refresh, ScanStats)
from arb.stockx.auth import TokenManager
from arb.stockx.catalog import CatalogResolver
from arb.stockx.client import BudgetExhausted, StockXClient
from arb.stockx.market import FixtureProvider


@pytest.fixture
def pipeline():
    db = Database(":memory:")
    fixtures.seed_catalog(db)
    cfg = AppConfig(retailers={"ballzy": RetailerConfig(), "weekend": RetailerConfig()})
    try:
        yield cfg, db, CatalogResolver(None, db, 3), FixtureProvider(fixtures.market_data())
    finally:
        db.close()


def test_failed_delivery_retries_and_then_deduplicates(pipeline):
    cfg, db, resolver, provider = pipeline
    scraper, notifier = AsyncMock(), AsyncMock()
    scraper.scan.return_value = [fixtures.retail_products()[0]]
    notifier.send.side_effect = [False, True]
    async def scenario():
        with patch("arb.scanner.create_scraper", return_value=scraper):
            first = await run_scan("ballzy", cfg, db, resolver, provider, notifier)
            assert first.alerts_sent == 0
            assert first.status == "partial"
            assert db.kv_get("scanner_heartbeat") is None
            assert db.conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 0
            second = await run_scan("ballzy", cfg, db, resolver, provider, notifier)
            third = await run_scan("ballzy", cfg, db, resolver, provider, notifier)
        assert (second.alerts_sent, third.alerts_sent) == (1, 0)
        assert notifier.send.await_count == 2
    asyncio.run(scenario())


def test_preview_does_not_change_real_alert_stock_state(pipeline):
    cfg, db, resolver, provider = pipeline
    product = fixtures.retail_products()[0]
    scraper, notifier = AsyncMock(), AsyncMock()
    scraper.scan.return_value = [product]
    notifier.send.return_value = True
    async def scenario():
        with patch("arb.scanner.create_scraper", return_value=scraper):
            await run_scan("ballzy", cfg, db, resolver, provider, notifier)
            gone = product.model_copy(deep=True)
            gone.sizes[0].in_stock = False
            scraper.scan.return_value = [gone]
            await run_scan("ballzy", cfg, db, resolver, provider, notifier, dry_run=True)
        row = db.conn.execute("SELECT was_in_stock FROM opportunities").fetchone()
        assert row[0] == 1
    asyncio.run(scenario())


@pytest.mark.parametrize("price,currency", [(0, "EUR"), (-1, "EUR"),
                                            (float("nan"), "EUR"), (600, "EUR"), (79, "USD")])
def test_invalid_confirmed_prices_cannot_alert(pipeline, price, currency):
    cfg, db, resolver, provider = pipeline
    p = fixtures.retail_products()[0]
    p.price_verified = False
    scraper = AsyncMock()
    scraper.enrich.return_value = p.model_copy(update={"price": price, "currency": currency,
                                                       "price_verified": True})
    opps, _ = asyncio.run(_evaluate_product(p, cfg, db, resolver, provider, scraper, True))
    assert opps == []


def test_changed_product_identity_cannot_alert(pipeline):
    cfg, db, resolver, provider = pipeline
    p = fixtures.retail_products()[0]
    p.price_verified = False
    scraper = AsyncMock()
    scraper.enrich.return_value = p.model_copy(update={"style_code": "OTHER-100",
                                                       "price_verified": True})
    opps, _ = asyncio.run(_evaluate_product(p, cfg, db, resolver, provider, scraper, True))
    assert opps == []
    assert db.list_reviews()[0]["reason"] == "confirmed_identity_changed"


def test_confirmation_does_not_treat_common_style_prefix_as_identity():
    from arb.retail import same_identity
    p = fixtures.retail_products()[0]
    p.style_code = "HQ2010_005_8"
    other = p.model_copy(update={"style_code": "HQ2010_006_8"})
    assert same_identity(p, other) is False


def test_ended_sale_is_not_restored_from_old_grid(pipeline):
    cfg, db, resolver, provider = pipeline
    p = fixtures.retail_products()[0]
    p.price, p.price_verified, p.on_sale, p.sale_discount_pct = 140, False, True, .30
    scraper = AsyncMock()
    scraper.enrich.return_value = p.model_copy(update={"on_sale": False, "price_verified": True})
    opps, _ = asyncio.run(_evaluate_product(p, cfg, db, resolver, provider, scraper, True))
    assert opps == []


def test_overkill_preserves_each_available_size_price():
    node = {"@type": "Product", "name": "Nike", "brand": "Nike", "sku": "123456",
            "offers": [
                {"sku": "123456-42", "price": 79, "priceCurrency": "EUR",
                 "availability": "https://schema.org/InStock"},
                {"sku": "123456-44", "price": 199, "priceCurrency": "EUR",
                 "availability": "https://schema.org/InStock"}]}
    s = OverkillScraper(RetailerConfig())
    s.fetcher.get = AsyncMock(return_value='Manufacturer-#: HQ2010-005 <script type="application/ld+json">'
                                          + json.dumps(node) + '</script>')
    async def scenario():
        try:
            p = await s._fetch_product("nike-shoe")
            p.discount_pct, p.extra_cost_eur = .10, 13
            assert p.for_size(p.sizes[0]).landed_cost == pytest.approx(84.1)
            assert p.for_size(p.sizes[1]).landed_cost == pytest.approx(192.1)
        finally:
            await s.close()
    asyncio.run(scenario())


def test_no_page_does_not_rearm_previous_alert(pipeline):
    _, db, resolver, provider = pipeline
    p = fixtures.retail_products()[0]
    cfg = pipeline[0]
    scraper, notifier = AsyncMock(), AsyncMock()
    scraper.scan.return_value = [p]
    notifier.send.return_value = True
    async def scenario():
        await run_scan("ballzy", cfg, db, resolver, provider, notifier, scraper=scraper)
        scraper.scan.return_value = []
        result = await run_scan("ballzy", cfg, db, resolver, provider, notifier, scraper=scraper)
        assert result.status == "empty"
        assert db.conn.execute("SELECT was_in_stock FROM opportunities").fetchone()[0] == 1
    asyncio.run(scenario())


def test_watch_preserves_metadata_and_checks_weekend_by_real_sku(pipeline):
    cfg, db, resolver, provider = pipeline
    p = fixtures.retail_products()[0]
    p.retailer, p.retailer_sku = "weekend", "NIHQ2010-005"
    p.category = "sneakers"
    db.upsert_retail_product(p)
    old = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    db.put_watch(fixtures.FIX_PRODUCT_ID, 40, p.retailer, p.url, old)
    scraper, notifier = AsyncMock(), AsyncMock()
    scraper.enrich.side_effect = lambda product: product.model_copy(update={"price_verified": True})
    notifier.send.return_value = True
    async def scenario():
        with patch("arb.scanner.create_scraper", return_value=scraper):
            result = await run_watch_refresh(cfg, db, resolver, provider, notifier, once=True)
        assert result.alerts_sent == 1
        assert scraper.enrich.call_args.args[0].retailer_sku == "NIHQ2010-005"
        assert scraper.enrich.call_args.args[0].category == "sneakers"
    asyncio.run(scenario())


def test_barcode_only_products_join_watch_and_roundtrip(pipeline):
    _, db, _, _ = pipeline
    p = fixtures.retail_products()[3]
    db.upsert_retail_product(p)
    rows = db.retail_rows_for_product(fixtures.FIX_PRODUCT_ID_4)
    assert len(rows) == 1
    back = _product_from_row(rows[0])
    assert back.ean == fixtures.FIX_PS5_EAN
    assert back.category == "electronics"


def test_watch_lookup_does_not_cross_join_the_catalog(pipeline):
    """An unrelated large catalog must not stall the scanner's event loop."""
    _, db, _, _ = pipeline
    target = fixtures.retail_products()[0]
    db.upsert_retail_product(target)
    from arb.models import StockXProduct
    for i in range(300):
        code = f"UNRELATED-{i}"
        db.put_resolution(code, StockXProduct(product_id=f"other-{i}", style_id=code), 1.0)
        db.upsert_retail_product(target.model_copy(update={
            "url": f"https://example.test/{i}", "style_code": code}))
    callbacks = 0
    def budget():
        nonlocal callbacks
        callbacks += 1
        return int(callbacks > 100)
    db.conn.set_progress_handler(budget, 1000)
    try:
        rows = db.retail_rows_for_product(fixtures.FIX_PRODUCT_ID)
    finally:
        db.conn.set_progress_handler(None, 0)
    assert [r["url"] for r in rows] == [target.url]


def test_request_quota_is_atomic_across_database_connections(tmp_path):
    path = tmp_path / "quota.db"
    Database(path).close()
    def reserve(_):
        db = Database(path)
        try:
            return db.reserve_api_request(5)
        finally:
            db.close()
    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(reserve, range(20))) == 5


def test_token_refresh_consumes_budget_before_api_get(pipeline):
    _, db, _, _ = pipeline
    secrets = Secrets(_env_file=None, stockx_client_id="fake", stockx_client_secret="fake",
                      stockx_refresh_token="fake", stockx_api_key="fake")
    manager = TokenManager(secrets, db)
    client = StockXClient(manager, db, StockXConfig(daily_request_budget=1))
    client._throttle = AsyncMock()
    manager.refresh_throttle = AsyncMock()
    calls = []
    transport = httpx.MockTransport(lambda req: (calls.append(req.method) or
                                               httpx.Response(200, json={"access_token": "fake"})))
    real_factory = httpx.AsyncClient
    async def scenario():
        try:
            with patch("arb.stockx.auth.httpx.AsyncClient", side_effect=lambda **kw:
                       real_factory(transport=transport, **kw)):
                with pytest.raises(BudgetExhausted):
                    await client.get("/catalog/search")
            assert calls == ["POST"]
            assert db.api_requests_last_24h() == 1
        finally:
            await client.close()
    asyncio.run(scenario())


def test_empty_or_blocked_scan_does_not_refresh_healthy_heartbeat(pipeline):
    cfg, db, resolver, provider = pipeline
    scraper = AsyncMock()
    scraper.scan.return_value = []
    result = asyncio.run(run_scan("ballzy", cfg, db, resolver, provider, AsyncMock(), scraper=scraper))
    assert result.status == "empty"
    assert db.kv_get("scanner_heartbeat") is None


def test_dashboard_reports_failure_even_with_recent_other_scan(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / "health.db"), retailers={"ballzy": RetailerConfig()})
    db = Database(cfg.db_file)
    db.kv_set("scanner_heartbeat", datetime.now(timezone.utc).isoformat())
    db.kv_set("scan_status:ballzy", "blocked")
    db.kv_set("scan_error:ballzy", "quota reached")
    db.close()
    data = collect_stats(cfg)
    assert data["scanner"]["degraded"] is True
    assert data["retailers"][0]["last_status"] == "blocked"


def test_missing_database_returns_actionable_error(tmp_path):
    data = collect_stats(AppConfig(db_path=str(tmp_path / "missing.db")))
    assert data["scanner"]["up"] is False
    assert "Start the scanner" in data["error"]


def test_history_retention_preserves_sales_alerts_and_current_state(pipeline):
    _, db, _, _ = pipeline
    old = (datetime.now(timezone.utc) - timedelta(days=100)).isoformat()
    db.conn.execute("INSERT INTO market_history VALUES (?,?,?,?)", ("v", old, 10, 9))
    db.conn.execute("INSERT INTO scan_log VALUES (?,?,?,?,?,?)", (old, "ballzy", 1, 1, 1, 1))
    db.record_alert("keep", 20, True, "{}")
    db.record_sale(retailer="ballzy", style_code="X", title="x", size_label="42",
                   variant_id="v", paid_eur=10, bid_eur=20, payout_eur=18, predicted_payout=18)
    db.prune_history(90, 90)
    assert db.conn.execute("SELECT count(*) FROM market_history").fetchone()[0] == 0
    assert db.conn.execute("SELECT count(*) FROM scan_log").fetchone()[0] == 0
    assert db.conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 1
    assert len(db.sales()) == 1


def test_apollo_uses_advertised_sitemap_and_barcode_when_name_omits_set_number():
    s = ApolloScraper(RetailerConfig(max_pages=1, sitemap_slice_per_scan=1, slug_filters=["lego"]))
    page = {"@type": "Product", "name": "LEGO Technic John Deere 1470H harvester",
            "brand": {"name": "LEGO"}, "gtin13": "5702018035016", "category": "Building Toys",
            "offers": {"price": 12.95, "priceCurrency": "EUR",
                       "availability": "https://schema.org/InStock"}}
    child = "https://api.apollo.ee/sitemap/sitemap_en-3-19.xml"
    url = "https://www.apollo.ee/en/lego-john-deere-1470h.html"
    async def fetch(url_arg):
        if url_arg == SITEMAP_INDEX:
            return f'<sitemapindex><sitemap><loc>{child}</loc></sitemap></sitemapindex>'
        if url_arg == child:
            return f'<urlset><url><loc>{url}</loc></url></urlset>'
        if url_arg == url:
            return '<script type="application/ld+json">' + json.dumps(page) + '</script>'
        raise AssertionError(url_arg)
    s.fetcher.get = fetch
    async def scenario():
        try:
            products = await s.scan()
            assert len(products) == 1
            assert products[0].style_code is None
            assert products[0].ean == "5702018035016"
            assert products[0].price == 12.95
            assert products[0].in_stock is True
        finally:
            await s.close()
    asyncio.run(scenario())
    assert set_number_from_name("LEGO Deere 1470H") is None


def test_apollo_html_sitemap_is_failure_not_empty_success():
    s = ApolloScraper(RetailerConfig())
    s.fetcher.get = AsyncMock(return_value="<!DOCTYPE html><html>Application</html>")
    async def scenario():
        try:
            with pytest.raises(ScrapeError):
                await s.scan()
        finally:
            await s.close()
    asyncio.run(scenario())


def test_simultaneous_watch_and_scan_send_only_one_alert(pipeline):
    cfg, db, resolver, provider = pipeline
    notifier = AsyncMock()
    async def deliver(text):
        await asyncio.sleep(0)
        return True
    notifier.send.side_effect = deliver
    async def scenario():
        opps, _ = await _evaluate_product(fixtures.retail_products()[0], cfg, db,
                                         resolver, provider, None, True)
        await asyncio.gather(*(_maybe_alert(opps[0], AsyncMock(), cfg, db,
                                            notifier, ScanStats()) for _ in range(2)))
        assert notifier.send.await_count == 1
    asyncio.run(scenario())


def test_upgrade_recovers_known_weekend_identity_from_old_alert(tmp_path):
    path = tmp_path / "legacy.db"
    db = Database(path)
    p = fixtures.retail_products()[0]
    p.retailer, p.retailer_sku = "weekend", "NIHQ2010-005"
    db.upsert_retail_product(p)
    db.record_alert("weekend|v|42", 30, True, json.dumps({"retail": p.model_dump(mode="json")}))
    db.conn.execute("DROP INDEX idx_retail_ean")
    db.conn.execute("ALTER TABLE retail_products DROP COLUMN product_json")
    db.conn.execute("UPDATE retail_products SET price=89")
    db.conn.commit()
    db.close()
    upgraded = Database(path)
    try:
        row = dict(upgraded.conn.execute("SELECT * FROM retail_products").fetchone())
        restored = _product_from_row(row)
        assert restored.retailer_sku == "NIHQ2010-005"
        assert restored.price == 89
        assert restored.price_verified is False
    finally:
        upgraded.close()


def test_coverage_does_not_include_unrelated_cached_products(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / "coverage.db"))
    db = Database(cfg.db_file)
    fixtures.seed_catalog(db)
    db.upsert_retail_product(fixtures.retail_products()[0])
    db.close()
    data = collect_stats(cfg)
    assert data["coverage"]["percent"] == 100
    assert data["coverage"]["checked_against_stockx"] == 1


@pytest.mark.parametrize("raw", [float("inf"), float("nan"), -1, 0])
def test_invalid_market_amount_is_unknown(raw):
    from arb.stockx.market import _to_float
    assert _to_float(raw) is None
