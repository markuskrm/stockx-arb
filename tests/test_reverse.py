"""All transports are local fakes. Never post scanner tests to Discord."""
import asyncio
from dataclasses import replace
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from arb import fixtures, reverse
from arb.goat.market import packet_snapshot_key, parse_alias_sell_now
from arb.models import GoatProduct, RetailSize, utcnow
from arb.reverse_discord import CARD, payload, sync
from arb.reverse_market import depth, refresh
from arb.reverse_plan import Offer, additional, allocate
from arb.reverse_public import kickz, kickz_product, marketplace, private_match
from arb.reverse_search import Search, catalog, pickup, sportland
from arb.retailers.sportland import SportlandScraper
from arb.ghost_stores import SPORTLAND
from arb.reverse_supply import freight, supplies
from arb.scanner import ScanStats, _alias_opportunity, _build_opportunity, _maybe_alert
from arb.sourcing_plan import Depth, Inputs, Level, Quote
from test_alias_sell_now import packet_body
from test_sourcing import lot, setup


def sx_origin(cfg, db, label="42"):
    shoe = fixtures.retail_products()[0]
    sx, _ = db.get_resolution(shoe.style_code, 1)
    v = next(v for v in db.get_variants(sx.product_id) if v.conversions["eu"] == label)
    md = db.get_market_snapshot(v.variant_id, 3)
    return _build_opportunity(shoe, label, v.size, sx, v, md, 1, cfg)


def air_max(cfg, db):
    shoe = fixtures.retail_products()[0]
    shoe.style_code, shoe.name, shoe.price = "DM0032-109", "Nike Air Max Plus", 149
    shoe.url = "https://ballzy.eu/en/product/nike-air-max-plus-dm0032-109-10-cnf"
    size = RetailSize(system="EU", label="45", us_size="11", in_stock=True)
    shoe.sizes = [size]
    gp = GoatProduct(product_id="1949741", sku="DM0032 109", name=shoe.name,
                     slug="air-max-plus-white-blue", gender="men")
    raw = packet_body({"availability":[dict(variant=dict(id=gp.slug, size=11, region_id="2",
        product_condition="PRODUCT_CONDITION_NEW", packaging_condition="PACKAGING_CONDITION_GOOD_CONDITION"),
        highest_offer_cents="25300", lowest_price_cents="27000")]}, gp.slug)
    [q] = parse_alias_sell_now(raw, .9, 0)
    db.put_goat_snapshot(packet_snapshot_key(gp.product_id), [q], raw)
    return _alias_opportunity(shoe, size, gp, q, cfg)


def book(q, *levels):
    return Depth(key=q.key, region="EE", currency=q.currency, observed_at=utcnow(),
                 bids=[Level(price=price, quantity=n) for price, n in levels])


def fake_discord():
    webhook = "123456789012345678"
    http = AsyncMock()
    http.post.return_value = http.patch.return_value = httpx.Response(200, json=dict(
        id="400000000000000000", webhook_id=webhook))
    http.delete.return_value = httpx.Response(204)
    return SimpleNamespace(webhook_url=f"https://discord.com/api/webhooks/{webhook}/mock", _http=http)


def test_one_depth_for_all_stores_conservative_floors_and_minimum(setup):
    cfg, db, _ = setup
    q = Quote("StockX:v", utcnow(), 160, "https://stockx.com/shoe")
    original = Offer("ballzy", "Ballzy", None, 79, 1, utcnow())
    cheap = Offer("wholesale", "Lot", None, 65, 2, utcnow(), minimum=2)
    extra = Offer("kickz", "KICKZ", None, 104, 1, utcnow())
    offers = [original, cheap, extra]
    reserved = {"ballzy": 1}

    def plan(depth=None):
        return allocate(cfg, offers, [q, q], {q.key:depth}, utcnow(), reserved)

    assert not plan()  # two copies of the quote are still one buyer
    b = book(q, (160, 1), (150, 1), (105, 2), (45, 50))
    units = plan(b)
    assert [u.offer for u in units] == [extra, cheap, cheap]
    best = allocate(cfg, [extra, replace(cheap, quantity=3)], [q], {q.key:b}, utcnow(), reserved)
    assert len(best) == 3 and all(u.offer.source == "Lot" for u in best)
    assert all(u.profit >= 10 and u.offer.cost <= u.ceiling for u in units)
    assert not plan(book(q, (160, 1), (105, 1)))  # not enough exits to buy the lot
    assert not plan(book(q, (155, 20)))
    b.observed_at -= timedelta(minutes=6)
    assert not plan(b)
    cfg.filters.min_profit_eur = 100
    assert not plan(book(q, (160, 5)))


def test_no_shared_web_branch_or_mirror_units(setup):
    now = utcnow()
    offers = [Offer("sportland", name, None, cost, qty, now)
              for name, cost, qty in (("web", 50, 1), ("Viru", 60, 3), ("mirror", 60, 3))]
    remaining = additional(offers, {"sportland": 1}, now)
    assert len(remaining) == 1 and remaining[0].quantity == 2
    assert not additional(offers[:1], {"sportland": 1}, now)
    assert not additional([replace(offers[1], at=now-timedelta(minutes=6))], {}, now)
    branch = replace(offers[1], source="Sportland Viru", note="pickup")
    other = replace(branch, source="Sportland Keila", quantity=1)
    known = additional([offers[0], branch, replace(branch, url="https://outlet.sportland.ee"), other],
                       {"sportland": 1}, now)
    assert sum(o.quantity for o in known) == 3
    assert all(o.note == "pickup" for o in known)


def test_two_fresh_venues_one_additional_exit_and_staleness(setup):
    cfg, _, _ = setup
    now = utcnow()
    offers = [Offer("kickz", "KICKZ", None, 80, 5, now)]
    a = Quote("Alias:1:11", now, 253, "https://www.goat.com/sneakers/shoe", .90)
    sx = Quote("StockX:v", now, 150, "https://stockx.com/shoe")
    assert [u.bid for u in allocate(cfg, offers, [a,sx], {}, now, {"ballzy":1})] == [sx]
    assert not allocate(cfg, offers, [a,sx], {}, now, {"ballzy":1,"teamsport":1})
    assert not allocate(cfg, offers, [replace(a,at=now-timedelta(minutes=6)),sx], {}, now, {"ballzy":1})


def test_air_max_single_bid_then_grouped_extras_edit_dedup_and_retire(setup, monkeypatch):
    cfg, db, _ = setup
    cfg.sourcing.enabled = cfg.sourcing.discord = True
    opp = air_max(cfg, db)
    monitor = AsyncMock()
    monitor.send.return_value = True
    ghost = fake_discord()
    f = ghost._http
    second = opp.retail.model_copy(update=dict(retailer="kickz", price=119, sizes=[RetailSize(label="45")],
                                               url="https://www.kickz.com/en/Shoe/p/DM0032-109"))
    third = second.model_copy(update=dict(retailer="overkill", price=115,
                                         url="https://www.overkillshop.com/products/dm0032-109"))
    search = AsyncMock(return_value=Search(products=[opp.retail, second, third]))
    monkeypatch.setattr(reverse, "search", search)
    inputs = Inputs()
    monkeypatch.setattr(reverse, "load_inputs", lambda cfg: inputs)

    def check():
        asyncio.run(reverse.step(cfg, db, None, None, None, ghost))

    def wake():
        reverse.enqueue(cfg, db, opp, delivered=True)
        check()

    asyncio.run(_maybe_alert(opp, None, cfg, db, monitor, ScanStats(False)))
    monitor.send.assert_awaited_once()
    check()
    f.post.assert_not_awaited()
    assert search.await_args.args[-1] == {"45"}
    row = reverse.summaries(db, utcnow())["DM0032109"]
    assert row["active"] and row["extra"] == 0 and row["sizes"][0]["ceiling"] > 150
    q = Quote("Alias:1949741:11", utcnow(), 253, "https://www.goat.com/sneakers/shoe", .9)
    inputs.depth = [book(q, (253,1), (245,2))]
    wake()
    f.post.assert_awaited_once()
    message = f.post.await_args.kwargs["json"]
    assert message["allowed_mentions"]["parse"] == []
    embed = message["embeds"][0]
    assert "2 additional" in embed["title"] and len(embed["fields"]) == 1
    text = embed["fields"][0]["value"]
    assert "US 11" in embed["fields"][0]["name"] and "EU 45" in embed["fields"][0]["name"]
    assert "ballzy" not in text and "149.00" not in text and "$253" not in text
    assert "kickz" in text and "overkill" in text and text.count("$245") == 2
    assert "€126.95" in text and "€128.00" in text
    # A subsequent live scan of a source already shown on this card must stay quiet.
    reported = reverse.summaries(db, utcnow())
    reported["DM0032109"]["sizes"][0]["allocated"].append("teamsport")
    db.kv_set(reverse.REPORT, json.dumps(reported))
    sibling = opp.model_copy(deep=True)
    sibling.retail.retailer = "teamsport"
    assert reverse.on_card(cfg, db, sibling)
    asyncio.run(_maybe_alert(sibling, None, cfg, db, monitor, ScanStats(False)))
    monitor.send.assert_awaited_once()
    sibling.goat.quote.size = "12"
    assert not reverse.on_card(cfg, db, sibling)
    wake()
    f.patch.assert_not_awaited()
    third.in_stock = False
    wake()
    assert "1 additional pair" in f.patch.await_args.kwargs["json"]["embeds"][0]["title"]
    db.put_goat_snapshot(packet_snapshot_key(opp.goat.product.product_id), [], {})
    wake()
    f.delete.assert_awaited_once()
    assert json.loads(db.kv_get(reverse.QUEUE)) == {}
    reverse.resume(cfg,db)
    assert json.loads(db.kv_get(reverse.QUEUE)) == {}
    monitor.send.assert_awaited_once()
    f.post.assert_awaited_once()


def test_size_identity_price_barcode_and_policy(setup):
    cfg, db, _ = setup
    opp = sx_origin(cfg, db)
    demand = asyncio.run(refresh(cfg, db, None, None, None, [opp]))
    p = opp.retail.model_copy(deep=True)
    p.retailer = "sportland"
    p.sale_discount_pct, p.on_sale = .4, True
    p.sizes[0].price = 74
    result = Search(products=[p])

    def offers():
        return list(supplies(cfg, db, demand, result, Inputs(), utcnow()))

    assert offers()[0].cost == 76.99
    p.sizes[0].us_size = "11"
    assert not offers()
    p.sizes[0].us_size = "8.5"
    p.sizes[0].in_stock = None
    assert not offers()
    p.sizes[0].in_stock = True
    p.sizes[0].ean = "1234567890123"
    db.put_gtin(p.sizes[0].ean, next(v for v in db.get_variants(opp.stockx.product_id) if v.size == "10"))
    assert not offers()
    p.sizes[0].ean = None
    p.sizes.append(p.sizes[0])
    assert not offers()
    p.sizes.pop()
    p.style_code = "HQ2010-006"
    assert not offers()
    assert freight("outlet_lv", 75) is None
    assert freight("sportland", 79) == 0
    assert freight("kickz", 90) == 7.95
    assert freight("teamsport", 79) == 2.95


def test_lot_and_source_expiry_and_exact_sizes(setup):
    cfg, db, _ = setup
    opp = sx_origin(cfg, db)
    demand = asyncio.run(refresh(cfg, db, None, None, None, [opp]))
    inputs = Inputs(lots=[lot(lot="valid",minimum=2), lot(lot="wrong",size="44"),
                        lot(lot="old", observed_at=utcnow()-timedelta(days=1),
                            expires_at=utcnow()-timedelta(seconds=1))])
    [offer] = supplies(cfg, db, demand, Search(), inputs, utcnow())
    assert offer.source == "valid" and offer.quantity == 3 and offer.minimum == 2


def test_live_delivery_failure_dry_run_and_profile_do_not_enqueue(setup):
    cfg, db, _ = setup
    cfg.sourcing.enabled = True
    monitor = AsyncMock()
    monitor.send.return_value = False
    opp = sx_origin(cfg, db)
    asyncio.run(_maybe_alert(opp, None, cfg, db, monitor, ScanStats(False)))
    monitor.send.return_value = True
    asyncio.run(_maybe_alert(opp, None, cfg, db, monitor, ScanStats(True)))
    cfg.operator_profile_id = "other"
    reverse.enqueue(cfg, db, opp)
    assert db.kv_get(reverse.QUEUE) is None
    cfg.operator_profile_id = None
    db.record_alert(opp.key, 20, True, opp.model_dump_json())
    reverse.resume(cfg,db)
    assert list(json.loads(db.kv_get(reverse.QUEUE))) == ["HQ2010005"]


def test_depth_requested_only_for_spare_and_budget_respected(setup, monkeypatch):
    cfg, db, _ = setup
    cfg.sourcing.depth_checks = 1
    opp = sx_origin(cfg, db)
    demand = asyncio.run(refresh(cfg, db, None, None, None, [opp]))
    goat = Mock(active=True)
    goat.operations.allowed.return_value = True
    [q] = demand.target.quotes
    b = book(q,(q.price,2))
    fetch = AsyncMock(return_value=b)
    monkeypatch.setattr("arb.reverse_market.fetch_book", fetch)
    offer = Offer("ballzy","web",None,70,1,utcnow())
    assert not asyncio.run(depth(cfg,goat,demand,[offer],Inputs()))
    fetch.assert_not_awaited()
    spare = replace(offer, pool="kickz")
    assert asyncio.run(depth(cfg,goat,demand,[spare],Inputs())) == {b.key:b}
    fetch.assert_awaited_once()
    db.conn.execute("DELETE FROM market_snapshots")
    cfg.stockx.daily_request_budget = 0
    provider = AsyncMock()
    d = asyncio.run(refresh(cfg, db, None, provider, None, [opp]))
    provider.get_market_data.assert_not_awaited()
    assert d.pending and not d.target.quotes


def test_delivery_failure_wrong_webhook_and_size_grouping(setup):
    cfg, db, _ = setup
    cfg.sourcing.discord = True
    now = utcnow()
    q = Quote("StockX:v", now, 150, "https://stockx.com/shoe")
    o = Offer("rademar", "@everyone", None, 70, 2, now)
    snapshot = book(q, (150, 3))
    # Evaluate at the time the book was observed, including on sub-ms clocks.
    units = allocate(cfg, [o], [q], {q.key: snapshot}, snapshot.observed_at, {"ballzy": 1})
    assert len(units) == 2
    before = snapshot.observed_at - timedelta(microseconds=1)
    assert not allocate(cfg, [o], [q], {q.key: snapshot}, before, {"ballzy": 1})
    body = payload("SKU", "Shoe", {"EU 42": units, "EU 43": units})
    assert len(body["embeds"][0]["fields"]) == 2
    assert "@everyone" not in str(body) and "2×" in str(body)
    assert not payload("SKU", "Shoe", {"EU 42":[]})
    dest = fake_discord()
    dest._http.post.side_effect = [httpx.Response(500),httpx.Response(200,json=dict(
        webhook_id="100000000000000999", id="200000000000000000")), dest._http.post.return_value]
    for _ in range(2):
        assert not asyncio.run(sync(cfg,db,dest,"SKU",body))
        assert not db.kv_get(CARD+"SKU")
    assert asyncio.run(sync(cfg,db,dest,"SKU",body))
    assert db.kv_get(CARD+"SKU")
    assert asyncio.run(sync(cfg,db,dest,"SKU",body))
    assert dest._http.post.await_count == 3


def test_exact_public_search_excludes_used_and_irrelevant_results():
    assert private_match('<meta property="og:description" content="Nike DM0032 109 new">',"DM0032-109")
    for desc in ("DM0032-1090","DM0032-109 kasutatud","replica DM0032-109","sold DM0032-109"):
        assert not private_match(f'<meta property="description" content="{desc}">',"DM0032-109")
    f = AsyncMock()
    f.get.return_value = '<a href="/en/Shoe/p/DM0032-100">similar</a>'
    assert not asyncio.run(kickz(f,"DM0032-109"))
    f.get.return_value = '<a href="https://attacker.invalid/item/foo/123456/">test</a>'
    assert not asyncio.run(marketplace(f,"okidoki","DM0032-109"))
    f.get_response.assert_not_awaited()


def test_sitemap_and_cached_row_are_only_lookup_hints(setup):
    _, db, _ = setup
    db.upsert_retail_product(fixtures.retail_products()[0])
    db.kv_set("sitemap:overkill",json.dumps({"slugs":["shoe-hq2010-005-test","wrong-hq2010-006"]}))
    rows = catalog(db,"HQ2010 005",[])
    assert len(rows["ballzy"]) == 1
    [p] = rows["overkill"].values()
    assert not p.price_verified and p.price == 0


@pytest.mark.parametrize("color,stock,price,expected",[
    ("111", "n|1B", "89.95 €", True),
    ("CW2288-111", "n|1", "89.95 €", True),
    ("100", "n|1", "89.95 €", False),
    ("111", "n|0", "89.95 €", False),
    ("111", "bad", "89.95 €", False),
    ("111", "n|1", "75.00 €", False),
])
def test_kickz_requires_own_variant_multiple_price_and_stock_checks(color,stock,price,expected):
    # Compact public storefront table, with references in base 62.
    url = "https://www.kickz.com/en/Shoe/p/CW2288-111"
    values = [
        "stockLevelStatus", "stockLevel", "a|0|1", "inStock", stock, "o|2|3|4",
        "formattedValue", "currencyIso", "priceType", "a|6|7|8", price, "EUR", "BUY", "o|9|A|B|C",
        "size_eu", "size_us", "colorVariantCode", "producerColorCode", "stock", "price",
        "shopComingSoon", "url", "a|E|F|G|H|I|J|K|L",
        "45", "11", "CW2288-111", color, "b|F", "/Shoe/p/CW2288-111?size=45",
        "o|M|N|O|P|Q|5|D|R|S",
    ]
    product = {"@type":"Product","url":url,"name":"Shoe","sku":"CW2288-111","mpn":"CW2288-111",
        "offers":{"price":89.95,"priceCurrency":"EUR","availability":"http://schema.org/InStock"}}
    page = '<script type="application/ld+json">'+json.dumps([product])+'</script>'
    page += '<script>window.__INITIAL_DATA_CACHE__ = '+json.dumps({"data":[values,"T"]})+';</script>'
    p = kickz_product(url,page,"CW2288-111")
    assert bool(p) is expected
    if p:
        assert p.sizes[0].in_stock and p.sizes[0].us_size == "11" and p.sizes[0].label == "45"
    assert not kickz_product(url,page,"CW2288-100")


def test_live_realert_while_fetching_invalidates_old_plan(setup, monkeypatch):
    cfg, db, _ = setup
    same_tick = reverse.utcnow()
    monkeypatch.setattr(reverse, "utcnow", lambda: same_tick)
    cfg.sourcing.enabled = cfg.sourcing.discord = True
    opp = sx_origin(cfg, db)
    db.record_alert(opp.key, 20, True, opp.model_dump_json())
    reverse.enqueue(cfg,db,opp)
    dest = fake_discord()

    async def concurrent(*args):
        reverse.enqueue(cfg,db,opp,delivered=True)
        return [], None, {"embeds":[{}]}

    monkeypatch.setattr(reverse,"evaluate",concurrent)
    assert asyncio.run(reverse.step(cfg,db,None,None,None,dest))
    dest._http.post.assert_not_awaited()
    assert json.loads(db.kv_get(reverse.QUEUE))["HQ2010005"]["due"] == ""


def test_verified_extra_sources_only_one_shared_book_across_real_size_group(setup, monkeypatch):
    cfg, db, _ = setup
    opp = sx_origin(cfg, db)
    p = fixtures.retail_products()[0].model_copy(update={"retailer":"rademar", "units_by_size":{"42":3}})
    monkeypatch.setattr(reverse, "search", AsyncMock(return_value=Search(products=[p])))
    d = asyncio.run(refresh(cfg, db, None, None, None, [opp]))
    [q] = d.target.quotes
    inputs = Inputs(depth=[book(q,(145,2),(135,1))], lots=[lot(minimum=2,landed_eur=66)])
    _, report, card = asyncio.run(reverse.evaluate(cfg,db,None,None,None,[opp],inputs))
    assert report["extra"] == 2 and report["sizes"][0]["books"] == 1
    assert "supplier-1" in str(card) and "rademar" not in str(card)


@pytest.mark.parametrize("market,listing", [
    ("Soov", "https://soov.ee/26240860-nike-shoes/details.html"),
    ("Tori", "https://www.tori.fi/recommerce/forsale/item/51120868"),
    ("Huuto", "https://www.huuto.net/kohteet/nike-shoes/654815087"),
])
def test_public_private_listings_are_exact_review_only(market, listing):
    fetcher = AsyncMock()
    fetcher.get.return_value = f'<a href="{listing}">Shoes</a>' * 2
    r = SimpleNamespace(url=listing, text='<meta property="og:title" content="Nike DM0032-109">')
    fetcher.get_response.return_value = r
    [lead] = asyncio.run(marketplace(fetcher, market, "DM0032-109"))
    assert lead["source"] == market and lead["sku"] == "DM0032-109" and "cost" not in lead
    fetcher.get_response.assert_awaited_once()
    assert "DM0032-109" in fetcher.get.await_args.args[0]
    r.text += '<meta name="description" content="Käytetty">'
    assert not asyncio.run(marketplace(fetcher, market, "DM0032-109"))
    r.text = '<meta name="description" content="DM0032-109"><script type="application/ld+json">' + json.dumps(
        {"@type":"Product","offers":{"availability":"https://schema.org/SoldOut"}}) + '</script>'
    assert not asyncio.run(marketplace(fetcher, market, "DM0032-109"))


def test_eight_branches_and_web_one_request_no_duplicate_allocation(setup):
    cfg, db, _ = setup
    active = list(SPORTLAND.items())[:8]
    sources = [dict(name=name, source_code=key, available_qty=1, status=1, city="Tallinn")
               for key, name in active + [("9999","Sportland Other")]]
    item = dict(sku="HQ2010_005", name="Shoe", url_key="shoe_hq2010_005", stock_status="IN_STOCK",
        price_range={"minimum_price":{"final_price":{"value":75,"currency":"EUR"}}},
        configurable_options=[dict(attribute_code="footwear_size", values=[dict(label="42",value_index=1)])],
        variants=[dict(product=dict(footwear_size=1, stock_status="IN_STOCK",
            price={"maximalPrice":{"amount":{"value":79,"currency":"EUR"}}}, assigned_sources=sources))])
    scraper = SportlandScraper(cfg.retailers["sportland"], db)
    scraper.fetcher.oldest = utcnow()
    scraper._graphql = AsyncMock(return_value={"products":{"items":[item]}})
    result = Search()
    try:
        result.products = asyncio.run(sportland(scraper, "HQ2010-005", [], result.pickups))
    finally:
        asyncio.run(scraper.close())
    scraper._graphql.assert_awaited_once()
    assert "assigned_sources" in scraper._graphql.await_args.args[0]
    opp = sx_origin(cfg, db)
    opp.retail.retailer = "sportland"
    demand = asyncio.run(refresh(cfg,db,None,None,None,[opp]))
    offers = list(supplies(cfg,db,demand,result,Inputs(),utcnow()))
    assert len(offers) == 9 and all(o.cost == 79 for o in offers)
    assert sum(o.quantity for o in additional(offers, demand.reserved, utcnow())) == 7
    [q] = demand.target.quotes
    assert not allocate(cfg, offers, [q], {}, utcnow(), demand.reserved)
    depth = book(q, (145, 3))
    units = allocate(cfg, offers, [q], {q.key:depth}, utcnow(), demand.reserved)
    assert len(units) == 2 and len({u.offer.source for u in units}) == 2


def test_ballzy_uses_exact_checked_price_and_approved_branches(monkeypatch):
    availability = AsyncMock(return_value=(utcnow(), {
        "ballzy-ulemiste":{"42"}, "ballzy-lab":{"42"}, "ballzy-ice-viru":{"44"}}))
    monkeypatch.setattr("arb.reverse_search.branch_availability",availability)
    p = fixtures.retail_products()[0]
    result = Search()
    asyncio.run(pickup(None,p,{"42"},result))
    _, shops, prices = result.pickups[p.url]
    assert shops == {"42":{"Ballzy Ülemiste":1}} and prices == {"42": p.price}
