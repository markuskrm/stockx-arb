"""Exact style coverage is distinct from membership in an enabled shop."""
import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from arb import fixtures, style_watch as watch
from arb.config import RetailerConfig, load_config
from arb.inventory_store import InventoryStore
from arb.models import RetailSize, StockXProduct, StockXVariant, utcnow
from arb.retailers.sns import SnsScraper
from arb.retailers.weekend import WeekendScraper, size_from_variant_sku
from arb.scanner import ScanStats
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket
from test_goat_credit_efficiency import setup


def plan(setup):
    db, cfg, p = setup
    cfg.inventory.enabled = True
    cfg.inventory.style_watch = ["KJ1033"]
    cfg.retailers = {s: RetailerConfig(enabled=s == "ballzy")
                     for s in ("weekend", "sns", "ballzy", "rademar")}
    InventoryStore(db)
    p = p.model_copy(update={"retailer": "weekend", "style_code": "ADKJ1033-GREY",
                             "url": "https://www.weekend.ee/shoe.html",
                             "retailer_sku": "ADKJ1033-GREY"})
    db.upsert_retail_product(p)
    return db, cfg, p


def test_extra_feed_only_for_named_styles_and_legacy_rows(setup):
    db, cfg, p = plan(setup)
    InventoryStore(db).detail(fixtures.retail_products()[1], 600)
    db.upsert_retail_product(p.model_copy(update={"style_code": "ADKJ1034-GREY",
                                                  "url": "https://www.weekend.ee/another.html"}))
    with db.conn:
        db.conn.execute("UPDATE retail_products SET product_json=NULL WHERE retailer='weekend'")
    [(code, (primary, sources))] = watch.index(cfg, db).items()
    assert code == "KJ1033" and primary[0]["retailer"] == "ballzy"
    assert sources["weekend"].retailer_sku == p.retailer_sku
    assert not watch.watches(cfg, "weekend", "KJ1034")
    assert not watch.watches(cfg, "sportland_lv", code)
    cfg.retailers["weekend"].mode = "inventory_only"
    assert not watch.watches(cfg, "weekend", code)
    cfg.execution_country = "LT"
    assert not watch.enabled(cfg)


def test_volume_settings_inherit_watch_without_replacing_policy(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.yaml"
    monkeypatch.setenv("ARB_CONFIG_PATH", str(cfg))
    cfg.write_text("inventory: {enabled: true, bid_refresh_minutes: 17}\nfilters: {min_profit_eur: 13}")
    loaded = load_config()
    assert loaded.filters.min_profit_eur == 13 and loaded.inventory.bid_refresh_minutes == 17
    assert {"1155131-BWHT", "1162011-BWHT"} <= set(loaded.inventory.style_watch)
    cfg.write_text("inventory: {enabled: true, style_watch: []}")
    assert not load_config().inventory.style_watch


@pytest.mark.parametrize("change", [
    {"in_stock": False}, {"price_verified": False}, {"currency": "USD"},
    {"style_code": "ADKJ1034-GREY"}, {"sizes": [RetailSize(label="42", in_stock=None)]},
    {"sizes": [RetailSize(label="42", in_stock=False)]}, {"size_stock_unverified": True},
    {"url": "https://other.example.com/shoe"}, {"country_code":"LV"},
    {"scraped_at": utcnow() - timedelta(minutes=6)},
])
def test_unverified_source_never_enters_paid_queue(setup, change):
    db, cfg, p = plan(setup)
    assert watch.priceable(cfg, p, p.model_copy(update=change), "KJ1033") is None


def test_weekend_fractional_labels_and_real_child_prices(setup):
    db, cfg, p = plan(setup)
    assert size_from_variant_sku("HK1155131-BWHT/37,13") == "37 1/3"
    assert size_from_variant_sku("ADJH6234-X/44,23") == "44 2/3"
    assert size_from_variant_sku("NIOTHER/44,23") == "44.23"
    assert size_from_variant_sku("HK1155131-BWHT/37,5") == "37.5"
    def variant(sku, price):
        return dict(sku=sku, stock_status="IN_STOCK", price_range={
            "minimum_price": {"final_price":{"value":price, "currency":"EUR"}}})
    item = dict(**variant(p.retailer_sku, 31), name="adidas Campus", url_key="shoe",
                variants=[{"product":variant(sku, n)} for sku, n in (
                    (p.retailer_sku + "/42", 43), (p.retailer_sku + "/43", None), ("OTHER/44", 10))])
    s = object.__new__(WeekendScraper)
    s._graphql = AsyncMock(return_value={"items":[item]})
    found = asyncio.run(s.enrich(p))
    [size] = found.sizes
    assert (size.label, size.price) == ("42", 43)
    priced = watch.priceable(cfg, p, found, "KJ1033")
    assert priced.for_size(size).landed_cost == pytest.approx(45.99)


def test_clifton_uses_only_verified_womens_release_and_no_competing_chart(setup):
    _, _, p = plan(setup)
    p.name, p.brand = "Hoka Clifton 10", "Hoka"
    p.retailer_sku = p.style_code = "HK1162031-BRGL"
    p.sizes = [RetailSize(label="37 1/3"), RetailSize(label="39 1/3"), RetailSize(label="37")]
    sx = StockXProduct(product_id="abfbddfb-9e7b-4c23-b9f8-3e27fe942900",
                       gender="women", style_id="1162031-BRGL")
    vs = [StockXVariant(product_id=sx.product_id, variant_id=s, size=s) for s in ("6W", "7.5W")]
    watch.clifton_sizes(p, sx.model_copy(update={"gender":"men"}), vs)
    watch.clifton_sizes(p, sx.model_copy(update={"product_id":"another"}), vs)
    vs[0].conversions["eu"] = "EU 38"
    watch.clifton_sizes(p, sx, vs)
    assert not any(s.us_size for s in p.sizes)
    vs[0].conversions.clear()
    watch.clifton_sizes(p, sx, vs)
    assert [s.us_size for s in p.sizes] == ["6W", "7.5W", None]


def test_sns_womens_size_from_actual_offer():
    scraper = object.__new__(SnsScraper)
    raw = {"@type":"Product", "brand":"Nike", "sku":"DD1503-101-W10", "offers":[
        {"sku":"DD1503-102-W8", "availability":"https://schema.org/InStock",
         "priceCurrency":"EUR", "price":"1"},
        {"sku":"DD1503-101-W7.5", "availability":"https://schema.org/InStock",
         "priceCurrency":"EUR", "price":"69"}]}
    scraper.fetcher = SimpleNamespace(get=AsyncMock(return_value=
        '<script type="application/ld+json">' + json.dumps(raw) + '</script>'))
    found = asyncio.run(scraper._fetch_product("shoe"))
    assert len(found.sizes) == 1 and found.sizes[0].us_size == "7.5W" and found.price == 69


@pytest.mark.parametrize("retail,expected", [
    ("41-42", 1), ("41–42", 1), ("41/42", 1), ("41", 0), ("42", 0),
    ("41-43", 0), ("42-41", 0), ("41.5", 0),
])
def test_paired_eu_size_requires_both_endpoints(retail, expected):
    from arb.matching import _sizes_equal
    from arb.scanner import _match_retail_size
    v = StockXVariant(product_id="crocs", variant_id="8", size="8", conversions={"eu":"EU 41-42"})
    size = RetailSize(label=retail)
    assert _match_retail_size(size, [v])[1] == expected
    assert _sizes_equal("EU 41-42", retail) == bool(expected)
    if expected:
        assert watch.numeric_size(size)
        assert watch.eu_label(retail) == "41-42"


def test_reuse_primary_then_share_one_new_book_for_both_shops(setup):
    db, cfg, p = plan(setup)
    packet = LiveAliasPacket()
    market = watch.SharedBook(packet, db, cfg.goat)
    resolver = CatalogResolver(None, db, 3)
    provider = FixtureProvider(fixtures.market_data())
    stats = ScanStats(False)
    second = p.model_copy(update={"retailer":"rademar", "style_code":"KJ1033",
                                  "url":"https://www.rademar.ee/toode/shoe"})
    primary = [dict(goat_status="available", stock_error=None, stock_checked_at=utcnow(),
                    bid_checked_at=utcnow())]
    notifier = AsyncMock()
    async def run():
        for rows in (primary, [], primary):
            await watch.assess(cfg, db, resolver, provider, market, notifier,
                               "KJ1033", [p, second], rows, stats)
            if rows and not packet.searches:
                assert packet.price_calls == 0
    asyncio.run(run())
    assert (packet.searches, packet.price_calls) == (1, 1)
    assert stats.alerts_sent == 2  # two stores, no repeated alerts on the next pass


def test_no_packet_for_empty_unmapped_or_wrong_size(setup):
    db, cfg, p = plan(setup)
    packet = LiveAliasPacket()
    market = watch.SharedBook(packet, db, cfg.goat)
    bad = p.model_copy(update={"sizes": [RetailSize(label="44")]})
    provider = AsyncMock()
    async def run():
        for products in ([], [bad]):
            await watch.assess(cfg, db, CatalogResolver(None, db, 3), provider, market,
                               None, "KJ1033", products, [], ScanStats(False))
    cfg.stockx.market_calls_per_scan = 0
    asyncio.run(run())
    provider.get_market_data.assert_not_awaited()
    assert packet.price_calls == packet.searches == 0


def test_cycle_keeps_active_only_monitor_and_does_not_refresh_on_restart(setup, monkeypatch):
    db, cfg, p = plan(setup)
    cfg.inventory.style_watch.append("HQ2010-005")
    InventoryStore(db).detail(fixtures.retail_products()[0], 600)
    scraper = AsyncMock()
    async def enrich(old):
        scraper.fetcher.oldest = utcnow()
        return p
    scraper.enrich.side_effect = enrich
    monkeypatch.setattr(watch, "create_scraper", lambda *a: scraper)
    monkeypatch.setattr(watch, "FreshFetcher", lambda *a: SimpleNamespace())
    packet = LiveAliasPacket()
    notifier = AsyncMock()
    async def run():
        for _ in range(2):
            await watch.cycle(cfg, db, CatalogResolver(None, db, 3), FixtureProvider(fixtures.market_data()),
                              watch.SharedBook(packet, db, cfg.goat), notifier)
    asyncio.run(run())
    report = json.loads(db.kv_get(watch.STATE))
    assert report["HQ2010-005"]["primary"] == ["ballzy"]
    assert report["KJ1033"]["linked_sizes"] == {"weekend":1}
    assert report["KJ1033"]["alias_at"]
    scraper.enrich.assert_awaited_once()
    notifier.send.assert_awaited_once()
    assert packet.price_calls == 1
