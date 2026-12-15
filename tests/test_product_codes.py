"""Marketplace code regressions. Offline only."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from arb import fixtures
from arb.inventory_store import InventoryStore
from arb.goat.market import GoatMarket
from arb.inventory import cached_goat_absence
from arb.models import GoatProduct, StockXProduct
from arb.product_codes import (alternate_listing, brand_consistent, code_for, market_code,
                               stockx_codes, stockx_matches, team_code)
from arb.retailers.sportland import SportlandScraper
from arb.retailers.ballzy import BallzyScraper
from arb.reverse_search import catalog
from arb.scanner import _evaluate_product
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket
from test_goat_credit_efficiency import setup


@pytest.mark.parametrize("shop,code,brand,name,expected", [
    ("weekend", "NI819352-001", "Nike", "", "819352-001"),
    ("weekend", "ADGZ377-9", "adidas", "", "GZ3779"),
    ("weekend", "ADIF4568-BLACK", "Adidas", "", "IF4568"),
    ("weekend", "HK1155131-BWHT", "Hoka", "", "1155131-BWHT"),
    ("weekend", "AI1012B755-400", "Asics", "", "1012B755-400"),
    ("weekend", "CC10001-100", "Crocs", "", "10001-100"),
    ("weekend", "PU402638-08", "Puma", "", "402638-08"),
    ("weekend", "VAVN000EYE-BKA1", "Vans", "", "VN000EYEBKA1"),
    ("ballzy", "VN000EYEBWW1-040", "Vans", "", "VN000EYEBWW1"),
    ("ballzy", "14573601-040", "Dr. Martens", "", "14573601"),
    ("ballzy_lv", "TB1100617131-085", "Timberland", "", "TB1100617131"),
    ("ballzy", "NF0A83MT-ROE-090", "The North Face", "", "NF0A83MT-ROE"),
    ("ballzy", "FN4173-010-MISC", "Nike", "", "FN4173-010"),
    ("sns", "DD1503-101-W10", "Nike", "", "DD1503-101"),
    ("ballzy", "HQ2010_005_8.5_CNF", "Nike", "", "HQ2010-005"),
    ("ballzy", "IF0889_010", "Jordan", "", "IF0889-010"),
    ("other", "IF0889 010", "Jordan", "", "IF0889-010"),
    ("sportland", "MR530SG-WBL", None, "New Balance 530 Sneakers", "MR530SG"),
    ("outlet_lt", "U9060BPM-BLA", None, "New Balance 9060 Shoes", "U9060BPM"),
    ("sportland_lv", "U740BO2-BKC", None, "New Balance 740 Sneakers", "U740BO2"),
])
def test_known_encodings(shop, code, brand, name, expected):
    assert market_code(shop, code, brand, name) == expected
    assert market_code(shop, expected, brand, name) == expected


@pytest.mark.parametrize("shop,code,brand,name", [
    ("ballzy", "IF0889-010", "Jordan", "Tee"),
    ("teamsport", "HV0949-451", None, "Windrunner"),
    ("sportland", "MT41908-AHH", None, "New Balance Tee"),
    ("sportland", "M990GL6", None, "New Balance 990v6 Sneakers"),
    ("sportland", "MR530SG-D", None, "New Balance 530 Sneakers"),
    ("ballzy", "M1000BM", "New Balance", ""),
    ("weekend", "NI819352-001", "Adidas", ""),
    ("other", "CC10001-100", "Crocs", ""),
    ("ballzy", "NF0A83MT-ROE", "The North Face", ""),
    ("ballzy", "VN000EYEBWW1-651", "Vans", ""),
    ("ballzy", "162050C-001", "Converse", ""),
])
def test_never_trim_real_color_width_or_version(shop, code, brand, name):
    assert market_code(shop, code, brand, name) == code


def test_restore_short_color_from_parent():
    p = fixtures.retail_products()[0]
    p.name, p.brand, p.retailer = "Puma Nitro", None, "sportland"
    p.style_code, p.retailer_sku = "311521", "311521_01"
    assert code_for(p) == "311521-01"
    assert not brand_consistent(p, StockXProduct(product_id="x", brand="Jordan"))
    assert code_for(p.model_copy(update={"retailer_sku": "311522_01"})) == "311521"
    for name, sku in [("Puma Nitro", "311521_01"), ("Saucony Shadow", "S70747_3")]:
        item = {"sku": sku, "name": name, "url_key": "product", "stock_status": "IN_STOCK",
                "price_range": {"minimum_price": {"final_price": {"value": 55, "currency": "EUR"}}}}
        scraper = object.__new__(SportlandScraper)
        shoe = scraper._product_from_item(item)
        assert shoe.style_code == sku.replace("_", "-")
        assert shoe.retailer_sku == sku


def test_team_code_only_uses_repeated_product_identifiers():
    assert team_code("https://www.teamsport.ee/ee/weightlifting-singlet-652863-010") == "652863-010"
    assert team_code("https://www.teamsport.ee/ee/waistpack-n1012419-410-n1012419-410") == "N1012419-410"
    assert team_code("https://www.teamsport.ee/ee/set-nj0595-r78-nj0595-r78-cnf") == "NJ0595-R78"
    assert team_code("https://www.teamsport.ee/ee/set-nj0595-r78-nj0595-a9y") is None


def test_venue_specific_crosswalk_validates_id_brand_and_color():
    code = "NF0A83MT-ROE"
    style, pid = alternate_listing(code)
    p = StockXProduct(product_id=pid, title="The North Face Verto Alpine", style_id=style)
    assert stockx_matches(code, p) and code in stockx_codes(p)
    assert not stockx_matches("NF0A83MT-KX7", p)
    assert not stockx_matches(code, p.model_copy(update={"product_id": "other"}))
    assert not stockx_matches(code, p.model_copy(update={"title": "Wrong maker"}))
    assert not stockx_matches(code, p.model_copy(update={"style_id": "NF0A83MTKX71"}))
    assert not alternate_listing("NF0A9999-ROE")


def test_stockx_alias_stays_out_of_packet_query(setup):
    db, cfg, _ = setup
    code = "NF0A83MT-ROE"
    full, pid = alternate_listing(code)
    db.put_resolution(code, None, 0)
    sx = SimpleNamespace(search=AsyncMock(return_value={"products": [
        dict(productId=pid, styleId=full, title="The North Face Verto Alpine")]}))
    resolver = CatalogResolver(sx, db, 3)
    p, score = asyncio.run(resolver.resolve([code]))
    assert p.product_id == pid and score == 1
    assert asyncio.run(resolver.resolve([code]))[0] == p and sx.search.await_count == 1
    client = SimpleNamespace(alias_search=AsyncMock(return_value=[]))
    assert asyncio.run(GoatMarket(client, db, cfg.goat).resolve(p, [code])) is None
    client.alias_search.assert_awaited_once_with("NF0A83MT ROE")


def test_cross_key_cache_reuse_requires_unique_exact_market_identity(setup):
    db, cfg, _ = setup
    code = "DD1391-100"
    db.put_resolution(code, None, 0)
    db.put_goat_product("sku:"+code, None)
    a = StockXProduct(product_id="s1", style_id="DD1391 100", title="Nike Dunk")
    b = GoatProduct(product_id="g1", sku="DD1391100", slug="nike-dunk")
    db.put_resolution("DD1391100", a, .95)
    db.put_goat_product("s1", b)
    assert db.get_resolution(code, 1) == (a, .95)
    assert db.get_goat_product("sku:"+code, 1)[0] == b
    assert db.get_goat_product("sku:DD1391-101", 1) is None
    db.put_resolution("second", a.model_copy(update={"product_id": "s2"}), 1)
    db.put_goat_product("s2", b.model_copy(update={"product_id": "g2"}))
    assert db.get_resolution(code, 1)[0] is None
    assert db.get_goat_product("sku:"+code, 1)[0] is None


def test_stockx_search_never_chooses_between_two_exact_products(setup):
    db, _, _ = setup
    sx = SimpleNamespace(search=AsyncMock(return_value={"products": [
        dict(productId="a", styleId="IF0889-010", title="Jordan"),
        dict(productId="b", styleId="IF0889 010", title="Jordan reissue")]}))
    resolver = CatalogResolver(sx, db, 3)
    assert asyncio.run(resolver.resolve(["IF0889-010"])) == (None, 0)
    sx.search.assert_awaited_once()


def test_decorated_product_keeps_shop_identity_and_reuses_alias_price(setup):
    db, cfg, p = setup
    fake = LiveAliasPacket()
    market = GoatMarket(fake, db, cfg.goat)
    resolver = CatalogResolver(None, db, 3)
    provider = FixtureProvider(fixtures.market_data())
    decorated = p.model_copy(update={"retailer":"weekend", "style_code":"ADKJ1033-GREY"})
    db.put_goat_product("sku:ADKJ1033-GREY", None)
    assert not cached_goat_absence(decorated, cfg, db)
    async def run():
        for product in (p, decorated):
            found, _ = await _evaluate_product(product, cfg, db, resolver, provider, None, True, goat=market)
            assert found[0].goat_sell_now.profit > 0
            assert found[0].retail.style_code == product.style_code
    asyncio.run(run())
    assert fake.searches == fake.price_calls == 1
    db.upsert_retail_product(decorated)
    assert catalog(db, "KJ1033", [])["weekend"][p.url].style_code == decorated.style_code


def test_alternate_spelling_only_at_expiry_and_never_uses_another_color(setup):
    db, cfg, p = setup
    code = "XZ1234-500"
    sx = SimpleNamespace(search=AsyncMock(return_value={"products": []}))
    prices = SimpleNamespace(alias_search=AsyncMock(return_value=[]))
    goat = GoatMarket(prices, db, cfg.goat)
    resolver = CatalogResolver(sx, db, 3)
    async def run():
        for _ in range(2):
            assert await resolver.resolve([code]) == (None, 0)
            assert await goat.resolve(None, [code]) is None
        sx.search.assert_awaited_once_with(code, page_size=10)
        prices.alias_search.assert_awaited_once_with("XZ1234 500")
        with db.conn:
            db.conn.execute("UPDATE stockx_products SET resolved_at='2020-01-01T00:00:00+00:00' WHERE found=0")
            db.conn.execute("UPDATE goat_products SET resolved_at='2020-01-01T00:00:00+00:00' WHERE found=0")
        sx.search.return_value = {"products": [{"styleId": "XZ1234501", "productId": "wrong"}]}
        prices.alias_search.return_value = [{"slug":"right", "sku":"XZ1234500", "id":"right"}]
        assert await resolver.resolve([code]) == (None, 0)
        assert (await goat.resolve(None, [code])).product_id == "right"
        assert sx.search.await_args.args == prices.alias_search.await_args.args == ("XZ1234500",)
        assert sx.search.await_count == prices.alias_search.await_count == 2
    asyncio.run(run())


def test_ballzy_padded_size_variants_stay_in_their_colorway(setup):
    _, _, p = setup
    p.brand, p.style_code = "Vans", "VN000EYEBWW1-040"
    rows = [{"attributes":[{"code":"size","label":label}],
             "product":{"sku":sku,"stock_status":"IN_STOCK"}} for label,sku in
            [("36","VN000EYEBWW1_040"),("42","VN000EYEBWW1_085"),("44","VN000EYEBLK1_100")]]
    flight = json.dumps({"variants":rows}, separators=(",",":"))
    sizes = BallzyScraper._parse_variant_sizes(flight, p.style_code, p)
    assert [(s.label,s.us_size) for s in sizes] == [("36",None),("42",None)]


def test_queue_repair_once_preserves_raw_key_and_stock(setup):
    db, cfg, p = setup
    p.retailer, p.style_code, p.brand, p.name = "sportland", "MR530SG-WBL", None, "New Balance 530 Sneakers"
    store = InventoryStore(db)
    store.detail(p,3600)
    with db.conn:
        db.conn.execute("UPDATE inventory_state SET product_key='MR530SG-WBL',next_bid_at='future'")
    before = store.state(p.retailer,p.url)
    store.update_market_keys(["sportland"])
    row = store.state(p.retailer,p.url)
    assert row["next_bid_at"] == "" and row["product_key"] == "MR530SG"
    assert row["stock_hash"] == before["stock_hash"]
    assert store.product(p.retailer,p.url).style_code == "MR530SG-WBL"
    store.priced(row,"no_offer",None,3600)
    store.update_market_keys(["sportland"])
    assert not store.due_bids("sportland",1)
