"""Exercise sourcing decisions offline, with no external notifications or transactions."""
import asyncio
import csv
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, load_config
from arb.db import Database
from arb.goat.market import GoatMarket
from arb.inventory_store import InventoryStore
from arb.models import MarketData, RetailSize, utcnow
from arb.retailers.sportland_store import parse_pickup
from arb.scanner import _evaluate_product
from arb.sourcing import check_pickups, prepare
from arb.sourcing_market import eu_label
from arb.sourcing_plan import Inputs, Promotion, Quote, Supply, categories, plan_units
from arb.sourcing_worker import (board_path, cycle, export_csv, last_report, market_queue,
                                 refresh_markets, save_report)
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket


@pytest.fixture
def setup(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / "source.db"), retailers={
        n: RetailerConfig() for n in ("sportland", "ballzy", "teamsport", "reede")})
    cfg.profit.shipping_to_stockx_eur = 10
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    db = Database(cfg.db_file)
    fixtures.seed_catalog(db)
    for pid, md in fixtures.market_data().items():
        for m in md.values():
            db.put_market_data(pid, m)
    try:
        yield cfg, db, InventoryStore(db)
    finally:
        db.close()


def lot(**kw):
    data = dict(lot="supplier-1", source="wholesale", sku="HQ2010-005", size="42", system="EU",
        landed_eur=79, quantity=3, observed_at=utcnow(), expires_at=utcnow()+timedelta(days=1),
        condition="new_good_box")
    return Supply(**{**data, **kw})


def promo(**kw):
    data = dict(name="member", retailer="ballzy", scope="all", kind="coupon",
                fraction=.2, starts=utcnow()-timedelta(minutes=1), ends=utcnow()+timedelta(days=1))
    return Promotion(**{**data, **kw})


def by_size(report, eu):
    return next(row for row in report["rows"] if row["eu"] == eu and row["sku"] == "HQ2010-005")


def test_no_temporary_sportland_discount():
    cfg = load_config()
    assert cfg.retailers["sportland"].discount_pct == cfg.retailers["sportland"].sale_discount_pct == 0
    assert Inputs().promotions == []
    assert cfg.sourcing.enabled and set(cfg.sourcing.discovery_retailers) == {"rademar", "overkill"}


@pytest.mark.parametrize("price", [42, 55, 55.56, 111, 130.13])
@pytest.mark.parametrize("vat", [False, True])
def test_max_cost_is_last_safe_cent(setup, price, vat):
    cfg, *_ = setup
    cfg.vat.enabled = cfg.vat.input_vat_reclaimable = cfg.vat.output_vat_on_sale = vat
    for quote in (Quote("StockX:abc", utcnow(), price, ""), Quote("Alias:123:9", utcnow(), price, "", .9211)):
        max_cost = quote.ceiling(cfg)
        assert quote.pnl(cfg, max_cost).profit >= 10 - 1e-8
        assert quote.pnl(cfg, max_cost + .01).profit < 10
    if price == 111 and not vat:
        assert Quote("StockX:abc", utcnow(), price, "").ceiling(cfg) == 77.68


def test_reverse_index_starts_from_demand_and_preserves_no_stock(setup):
    cfg, db, store = setup
    raw = prepare(cfg, Inputs()).report()
    assert len(raw["rows"]) == 3 and all(r["kind"] == "target" for r in raw["rows"])
    p = fixtures.retail_products()[0]
    store.catalog(p.model_copy(update={"price_verified": False}))
    assert not by_size(prepare(cfg, Inputs()).report(), "42")["offers"]
    store.detail(p, 60)
    board = prepare(cfg, Inputs())
    report = board.report(raw)
    assert report["estimate"] == {"units": 1, "profit": 38.6, "capital": 79}
    assert report["fresh_web"]["units"] == 1
    assert by_size(report, "42")["change"] == "Now within target"
    assert by_size(report, "45")["references"][0]["status"] == "out"
    assert board.pickups and not db.conn.execute("SELECT * FROM opportunities").fetchone()
    store.stock_failed(p.retailer, p.url, "failed", 900)
    assert prepare(cfg, Inputs()).report()["estimate"]["units"] == 0


def test_no_double_count_competing_shops_and_no_duplicate_lots(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[0]
    store.detail(p, 3600)
    store.detail(p.model_copy(update={"retailer": "teamsport", "price": 69}), 3600)
    report = prepare(cfg, Inputs(lots=[lot()])).report()
    assert len(by_size(report, "42")["offers"]) == 3
    assert report["estimate"] == {"units": 1, "profit": 48.6, "capital": 69}
    with pytest.raises(ValidationError):
        Inputs(lots=[lot(), lot()])


def test_pricing_on_markdown_is_temporary_and_never_qualifies_as_bid(setup):
    cfg, _, store = setup
    p = fixtures.retail_products()[0]
    p.price, p.list_price, p.on_sale = 125, 160, True
    store.detail(p, 60)
    cfg.retailers["ballzy"].extra_cost_eur = 3
    rules = [promo(scope="sale"), promo(name="full", scope="full", fraction=.8),
             promo(name="old", ends=utcnow()-timedelta(seconds=5)),
             promo(name="exclude", exclude=["HQ2010005"]), promo(name="other", skus=["JQ7849"])]
    report = prepare(cfg, Inputs(promotions=rules)).report()
    row = by_size(report, "42")
    assert row["kind"] == "promotion" and row["offers"][0]["cost"] == 103
    assert len(row["offers"]) == 2 and row["offers"][1]["cost"] == 128
    assert report["estimate"]["units"] == 0 and not row["included"]
    p.discount_pct, p.extra_cost_eur = .1, 3
    assert promo(cap_eur=10).cost(p, "web", utcnow()) == 118
    assert promo(stack_with_policy=True).cost(p, "web", utcnow()) == 93
    assert promo().cost(p, "branch", utcnow()) is None


def test_depth_validation_moq_and_ask_estimate(setup):
    cfg, db, _ = setup
    data = dict(key="StockX:fix-aj1-8.5", currency="EUR", region="EE", observed_at=utcnow(),
                bids=[dict(price=130, quantity=1), dict(price=145, quantity=1), dict(price=80, quantity=5)],
                sales_72h=6, asks_ahead=3)
    for bad in ({"observed_at": utcnow()-timedelta(minutes=7)}, {"currency":"USD"},
                {"bids":[dict(price=150,quantity=3)]}):
        report = prepare(cfg, Inputs(lots=[lot(minimum=2)], depth=[{**data, **bad}])).report()
        assert report["estimate"]["units"] == 0
    result = prepare(cfg, Inputs(lots=[lot(minimum=2)], depth=[data])).report()
    o = by_size(result, "42")["offers"][0]
    assert [u["profit"] for u in o["units"]] == [38.6, 25.4]
    assert o["asks"][0]["remaining"] == 1 and o["asks"][0]["days"] == 2
    assert result["estimate"] == {"units": 2, "capital": 158, "profit": 64.0}
    assert by_size(prepare(cfg, Inputs(lots=[lot()], depth=[])).report(), "42")["offers"][0]["asks"][0]["days"] is None
    with pytest.raises(ValidationError):
        Inputs(depth=[{**data, "bids": data["bids"] * 2}])


def test_two_books_compete_for_real_units(setup):
    cfg, *_ = setup
    now = utcnow()
    prices = [Quote("StockX:abc", now, 145, ""), Quote("Alias:123:9", now, 200, "", .9)]
    one = plan_units(cfg, prices, {}, now, 79, None)
    assert len(one["units"]) == 1 and one["units"][0]["venue"] == "Alias"
    assert len(plan_units(cfg, prices, {}, now, 79, 10)["units"]) == 2
    book = Inputs(depth=[dict(key="Alias:123:9", currency="USD", region="EE", observed_at=now,
        bids=[dict(price=200, quantity=2),dict(price=100, quantity=3)])]).depth[0]
    sold = plan_units(cfg, prices, {book.key: book}, now, 79, 4)
    assert [u["venue"] for u in sold["units"]] == ["Alias", "Alias", "StockX"]


def test_invalid_or_expired_lots_do_not_count(setup):
    cfg, *_ = setup
    for kwargs in (dict(condition="used"), dict(minimum=5), dict(landed_eur=-1),
                   dict(url="javascript:alert(1)"), dict(expires_at="2026-01-01")):
        with pytest.raises(ValidationError):
            lot(**kwargs)
    old = lot(observed_at=utcnow()-timedelta(days=2), expires_at=utcnow()-timedelta(days=1))
    for supplied in (old, lot(size="42-43"), lot(landed_eur=2), lot(size="42",system="US")):
        assert not prepare(cfg, Inputs(lots=[supplied])).report()["estimate"]["units"]


def test_only_fresh_valid_market_observations_can_seed_targets(setup):
    cfg, db, _ = setup
    for change in (dict(currency="USD"), dict(fetched_at=utcnow()-timedelta(days=1)),
                   dict(fetched_at=utcnow()+timedelta(hours=1))):
        db.put_market_data(fixtures.FIX_PRODUCT_ID,MarketData(variant_id="fix-aj1-8.5", highest_bid=145,**change))
        assert not prepare(cfg, Inputs(lots=[lot()])).report()["estimate"]["units"]


def test_branch_signals_never_override_normal_pickup(setup):
    cfg, _, store = setup
    p = fixtures.retail_products()[0].model_copy(update={"retailer":"sportland","sizes":[],"in_stock":False})
    store.detail(p, 60)
    source = dict(name="Sportland City", city="Tallinn", source_code="1234", status=1, available_qty=3)
    item = dict(url_key="abc",sku=p.style_code, variants=[{"product": dict(footwear_size=1,
        stock_status="OUT_OF_STOCK", assigned_sources=[source])}], configurable_options=[
            dict(attribute_code="footwear_size", values=[dict(label="42", value_index=1)])],
        price={"maximalPrice":{"amount":{"value":79,"currency":"EUR"}}})
    data = {"data":{"products":{"items":[item]}}}
    assert parse_pickup(data, "abc", p.style_code)[0] == {"42":{}}
    stock, prices = parse_pickup(data, "abc", p.style_code, include_shelf_signals=True)
    board = prepare(cfg, Inputs())
    entries = next(iter(board.pickups.values()))
    board.branches(entries, (utcnow()-timedelta(minutes=10)).isoformat(), stock, prices)
    assert not by_size(board.report(), "42")["offers"]
    board.branches(entries, utcnow().isoformat(),stock,prices)
    row = by_size(board.report(), "42")
    assert row["offers"][0]["quantity"] == 3 and row["offers"][0]["channel"] == "branch"
    assert len(row["offers"][0]["units"]) == 1 and not store.product("sportland",p.url).in_stock
    assert board.report()["fresh_web"]["units"] == 0


def test_ballzy_grouped_pickup_unknown_quantity_and_missing_price(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[0].model_copy(update={"in_stock":False})
    store.detail(p, 60)
    for price in (None, 79):
        board = prepare(cfg, Inputs())
        with patch("arb.sourcing.observe", new=AsyncMock(return_value=(
                utcnow().isoformat(), {"ballzy-ulemiste":{"42","45"}}, price))) as observe:
            asyncio.run(check_pickups(board, db, 2))
            assert observe.await_count == 1
        report = board.report()
        assert report["estimate"]["units"] == (2 if price else 0)
        if price:
            assert by_size(report, "45")["offers"][0]["quantity"] is None


def test_alias_only_without_stockx_or_guessed_conversion(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[1]
    store.detail(p, 60)
    db.conn.execute("DELETE FROM stockx_products")
    db.conn.commit()
    fake = LiveAliasPacket(offer_eur=200)
    goat = GoatMarket(fake, db, cfg.goat)
    asyncio.run(refresh_markets(cfg, db, None, None, goat, Inputs(watch=["KJ1033"])))
    [row] = prepare(cfg, Inputs()).report()["rows"]
    assert row["markets"][0]["venue"] == "Alias" and row["kind"] == "bid" and row["eu"] is None
    p.sizes[0].us_size = None
    store.detail(p, 60)
    assert prepare(cfg, Inputs()).report()["rows"][0]["kind"] == "target"
    db.conn.execute("UPDATE goat_snapshots SET raw_json='{}'")
    db.conn.commit()
    assert prepare(cfg, Inputs()).report()["rows"] == []


def test_missing_stockx_variant_still_gets_exact_alias_exit(setup):
    cfg, db, _ = setup
    p = fixtures.retail_products()[1]
    p.sizes = [RetailSize(label="43",us_size="9.5",system="EU")]
    fake = LiveAliasPacket(offer_eur=200,size=9.5)
    goat = GoatMarket(fake, db, cfg.goat)
    async def evaluate():
        rows, _ = await _evaluate_product(p,cfg,db,CatalogResolver(None,db,3),
            FixtureProvider(fixtures.market_data()),None,True,goat=goat)
        return rows
    [opp] = asyncio.run(evaluate())
    assert opp.stockx is None and opp.goat_sell_now.profit > 0
    assert fake.price_calls == 1
    p.sizes = [RetailSize(label="42", us_size="9.5", system="EU")]
    assert asyncio.run(evaluate()) == []


def test_ambiguous_eu_mapping_never_joins_lot_or_shelf(setup):
    cfg, db, store = setup
    v = db.get_variants(fixtures.FIX_PRODUCT_ID)[0]
    db.put_variants(fixtures.FIX_PRODUCT_ID,[v.model_copy(update={"variant_id":"other","size":"9",
                                                                "conversions":{"eu":"42"}})])
    store.detail(fixtures.retail_products()[0].model_copy(update={"sizes":[]}), 60)
    board = prepare(cfg,Inputs(lots=[lot()]))
    assert by_size(board.report(),"42")["offers"] == []
    assert all(x[-1] != "42" for group in board.pickups.values() for x in group)


def test_queue_bounds_normalization_and_persistence(setup):
    cfg, db, store = setup
    cfg.sourcing.market_products = 2
    p = fixtures.retail_products()[0].model_copy(update={"in_stock":False})
    store.catalog(p)
    inputs = Inputs(watch=["KJ1033","KJ-1033"])
    now = utcnow()
    assert market_queue(cfg, db, inputs, now) == ["KJ-1033",p.style_code]
    assert not market_queue(cfg, db, inputs, now+timedelta(minutes=1))
    assert len(market_queue(cfg, db, inputs, now+timedelta(minutes=31))) == 1


def test_export_and_realized_results_separate(setup,tmp_path):
    cfg,db,_ = setup
    db.record_sale(retailer="local",style_code=None,title=None,size_label="42",variant_id=None,
                   paid_eur=60,payout_eur=85,bid_eur=None,predicted_payout=None,venue="goat")
    report = asyncio.run(cycle(cfg,inputs=Inputs(lots=[lot(lot="=unsafe")])))
    assert report["today"]["profit"] == 25 and report["today"]["sold"] == 1
    save_report(board_path(cfg),report)
    assert last_report(cfg) == report
    export_csv(tmp_path/"prices.csv",report)
    with (tmp_path/"prices.csv").open(encoding="utf-8-sig") as f:
        assert next(csv.DictReader(f))["Location"] == "'=unsafe"


@pytest.mark.parametrize("name,tag",[("Mercurial FG","Football"),("Adizero Evo","Running"),
    ("Timberland 6","Winter"),("Calm Slide","Slides & sandals"),("Crocs","Slides & sandals")])
def test_categories(name,tag):
    assert set(categories(name,"women","47")) >= {tag,"Women","Extended sizes"}
    assert eu_label("EU 42⅔") == "42 2/3"


def test_conditional_savings_never_change_alert_prices_or_regular_counts(setup):
    cfg, db, store = setup
    cfg.sourcing.stockx_bulk_eur = 11
    p = fixtures.retail_products()[0]
    store.detail(p, 60)
    cheaper = fixtures.retail_products()[1]
    cheaper.price = 67.0  # payout 73.60, would earn 11.10 if shipped together
    store.detail(cheaper, 60)
    report = prepare(cfg, Inputs(discontinued=["KJ1033"])).report()
    assert report["bulk"]["additional"] == 1
    assert report["bulk"]["savings"] == 9
    assert report["estimate"]["units"] == 1
    assert cfg.profit.shipping_to_stockx_eur == 10
    [candidate] = [r for r in report["rows"] if r["sku"] == "KJ1033"]
    assert {"Discontinued","Bulk scenario"} <= set(candidate["tags"])
    p.retailer = "sportland"
    gift = promo(kind="gift_card", retailer="sportland", channel="both")
    assert gift.cost(p, "web", utcnow()) is None
    assert gift.cost(p, "branch", utcnow()) == 63.2


def test_web_sources_use_landed_cost_and_only_verified_stock(setup):
    cfg, db, _ = setup
    cfg.sourcing.discovery_retailers = ["overkill"]
    cfg.retailers["overkill"] = RetailerConfig(enabled=False, extra_cost_eur=13)
    p = fixtures.retail_products()[0]
    p.retailer = "overkill"
    p.sizes[0].price = 89
    db.upsert_retail_product(p)
    report = prepare(cfg, Inputs()).report()
    assert report["estimate"] == {"units": 1, "profit": 15.6, "capital": 102}
    p.price_verified = False
    db.upsert_retail_product(p)
    assert prepare(cfg, Inputs()).report()["estimate"]["units"] == 0


def test_unpriced_grid_can_reach_alias_only_page_without_fabricated_sizes(setup):
    cfg, db, _ = setup
    db.conn.execute("DELETE FROM stockx_products")
    db.conn.commit()
    p = fixtures.retail_products()[1]
    grid = p.model_copy(update={"price_verified":False, "sizes":[RetailSize(label="42")]})
    scraper = AsyncMock()
    scraper.enrich.return_value = p
    fake = LiveAliasPacket(offer_eur=200)
    rows, _ = asyncio.run(_evaluate_product(grid,cfg,db,CatalogResolver(None,db,3),
        FixtureProvider({}),scraper,True,goat=GoatMarket(fake,db,cfg.goat)))
    assert len(rows) == 1 and rows[0].stockx is None
    scraper.enrich.assert_awaited_once()


def test_dashboard_and_cache_omit_ambiguous_or_unvalidated_alias(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[1]
    store.detail(p, 60)
    goat = GoatMarket(LiveAliasPacket(offer_eur=200),db,cfg.goat)
    asyncio.run(refresh_markets(cfg,db,CatalogResolver(None,db,3),
        FixtureProvider({}),goat,Inputs(watch=["KJ1033"])))
    report = prepare(cfg, Inputs()).report()
    assert report["counts"]["dual"] == 1 and report["estimate"]["units"] == 1
    first = report["rows"][0]
    assert first["offers"][0]["units"][0]["venue"] == "Alias"
    db.conn.execute("UPDATE goat_snapshots SET quotes_json='[]'")
    db.conn.commit()
    assert not prepare(cfg, Inputs()).report()["estimate"]["units"]


def test_rademar_fails_closed_when_quantities_cannot_be_confirmed():
    from arb.retailers.rademar import RademarScraper
    async def run():
        s = RademarScraper(RetailerConfig())
        try:
            p = fixtures.retail_products()[0]
            s.fetcher.get = AsyncMock(return_value=None)
            assert await s.confirm_quantities(p) is None
            s.fetcher.get.return_value = '[{"variation":{"value":"42","type":"size"},"quantity":1}]'
            verified = await s.confirm_quantities(p)
            assert [size.in_stock for size in verified.sizes] == [True, None, False]
            assert verified.units_by_size == {"42": 1}
        finally:
            await s.close()
    asyncio.run(run())


def test_targeted_overkill_handles_have_hard_request_bound_and_no_sitemaps():
    from arb.retailers.overkill import OverkillScraper
    async def run():
        s = OverkillScraper(RetailerConfig(categories=["/collections/sale"]))
        try:
            s.fetcher.get = AsyncMock(return_value=(
                '<a href="/products/other-shoe">x</a><a href="/products/nike-iv3471-001-black">x</a>'
                '<a href="/products/third-style">third</a>'))
            s._fetch_product = AsyncMock(return_value=fixtures.retail_products()[0])
            assert len([p async for p in s.sale_targets({"IV3471001"}, 1)]) == 1
            s.fetcher.get.assert_awaited_once_with("https://www.overkillshop.com/collections/sale")
            s._fetch_product.assert_awaited_once_with("nike-iv3471-001-black")
        finally:
            await s.close()
    asyncio.run(run())


def test_barcode_conflict_excludes_wrong_web_size(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[0]
    p.sizes[0].ean = "0123456789012"
    db.put_gtin(p.sizes[0].ean, db.get_variants(fixtures.FIX_PRODUCT_ID_2)[0])
    store.detail(p,60)
    board = prepare(cfg,Inputs())
    report = board.report()
    assert report["counts"]["barcode_conflicts"] == 1
    assert not by_size(report,"42")["offers"]
    assert all(x[-1] != "42" for group in board.pickups.values() for x in group)


def test_worker_one_publication_no_market_auth_or_external_messaging(setup):
    from arb.sourcing_worker import run_sourcing
    cfg, db, store = setup
    cfg.sourcing.market_products = cfg.sourcing.pickup_products = 0
    store.detail(fixtures.retail_products()[0],3600)
    async def stop(_):
        raise asyncio.CancelledError
    with patch("arb.sourcing_worker.asyncio.sleep", stop), pytest.raises(asyncio.CancelledError):
        asyncio.run(run_sourcing(cfg,db,None,None,None))
    assert last_report(cfg)["estimate"]["units"] == 1
    assert not db.conn.execute("SELECT * FROM opportunities").fetchone()
