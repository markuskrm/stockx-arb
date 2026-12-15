"""Offline contracts for the live sourcing worker and its Discord workflow."""
import asyncio
from datetime import timedelta
from email.utils import format_datetime
import json
from unittest.mock import AsyncMock

import pytest

from arb import fixtures
from arb.config import load_config
from arb.goat.client import PacketResponse
from arb.models import utcnow
from arb.sourcing import prepare
from arb.sourcing_alerts import deliver
from arb.sourcing_depth import parse_book, fetch_book
from arb.sourcing_feeds import WATCH, catalog_links, parse_listing
from arb.sourcing_plan import Inputs, Quote
from arb.sourcing_regional import parse_group, delivery, sportpoint_shoe
from test_sourcing import setup, lot, by_size


def test_volume_preserves_seller_policy(tmp_path, monkeypatch):
    cfg = tmp_path / "imported.yaml"
    cfg.write_text("filters:\n  min_profit_eur: 3\nretailers:\n  reede:\n    enabled: false\n")
    monkeypatch.setenv("ARB_CONFIG_PATH", str(cfg))
    c = load_config()
    assert c.filters.min_profit_eur == 3 and not c.retailers["reede"].enabled
    assert c.sourcing.discord and c.sourcing.enabled and c.sourcing.regional
    cfg.write_text("sourcing:\n  enabled: false\n")
    assert not load_config().sourcing.enabled


@pytest.mark.parametrize("venue", ["StockX", "Alias"])
def test_fetch_confirmed_regional_depth_and_ignore_stale_or_disagreeing_top(venue):
    now = utcnow()
    client = AsyncMock()
    if venue == "Alias":
        q = Quote("Alias:id:9.5", now, 95, "https://www.goat.com/sneakers/some-shoe")
        raw = {"product_offer_counts": [{"price_cents": "9500", "count": "1"},
                                        {"price_cents": "6100", "count": "2"}]}
    else:
        q = Quote("StockX:vid", now, 95, "https://stockx.com/some-shoe")
        edges = [{"node": {"amount": amount, "count": n}} for amount, n in (("95", 1), ("61", 2))]
        raw = {"data": {"product": {"variants": [
            {"id":"vid", "hidden":False, "market":{"priceLevels":{"edges": edges}}}]}}}
    response = PacketResponse(raw, now, format_datetime(now), "0")
    client.get.return_value = response
    book = asyncio.run(fetch_book(client, q))
    params = client.get.await_args.args[1]
    if venue == "Alias":
        assert params["region"] == "ALIAS_REGION_EU" and params["size"] == "9.5"
    else:
        assert params["countryCode"] == "EE" and params["type"] == "BID"
    assert q.levels({q.key: book}, now, 4)[0] == [95,61,61]
    assert not parse_book(response, Quote(q.key,now,94,q.url), now)
    assert not parse_book(PacketResponse(raw,now,format_datetime(now),"301"), q, now)
    if venue == "StockX":
        edges.reverse()
    else:
        raw["product_offer_counts"][1]["count"] = "0"
    assert not parse_book(response, q, now)


def listing(url, description, suffix=""):
    offer = dict(url=url, availability="https://schema.org/InStock", priceCurrency="EUR",
                 price="58", itemCondition="https://schema.org/NewCondition")
    product = {"@type":"Product","offers":[offer],"description":description}
    return '<script type="application/ld+json">' + json.dumps(product) + '</script>' + suffix


def test_seller_history_does_not_override_product_availability():
    url = WATCH[3]
    page = listing(url, "Nike Air Max Solo GS, izmers 39 (24 cm)", "40+ Müüdud 10 Jälgijat")
    lead = parse_listing(url, page, utcnow())
    assert lead["sku"] is None and lead["sizes"] == {"EU 39":1}
    assert not parse_listing(url, page + " Müüdud ", utcnow())
    assert not parse_listing(url, page.replace("NewCondition","UsedCondition"), utcnow())


def test_sold_lot_or_unrelated_market_link_ignored():
    page = listing(WATCH[0], "SKU: B75806 Available per size: EU 35.5 x13, EU 36 2/3 x7",
                   "Minimal order 3 pairs")
    assert parse_listing(WATCH[0],page,utcnow())["sizes"] == {"EU 35.5":13,"EU 36 2/3":7}
    assert not parse_listing(WATCH[0],page+" Item sold",utcnow())
    assert not parse_listing(WATCH[1],page,utcnow())
    assert catalog_links('<a href="https://merkandi.com/products/nike-shoes/123456"></a>'
                         '<a href="https://other.invalid/products/nike-shoes/123456"></a>'
                         '<a href="https://merkandi.com/products/nike-shoes/123456?next=1"></a>') == [
        "https://merkandi.com/products/nike-shoes/123456"]


def test_sportpoint_prioritizes_footwear_over_energy_gels_and_kit():
    assert all(map(sportpoint_shoe, ["asics-gel-kayano-14-3", "adidas-jumpstar-5",
                                    "nike-kobe-vi-protro", "new-balance-fresh-foam-x-860-v15-w-1"]))
    assert not any(map(sportpoint_shoe, ["maurten-gel-100", "asics-thermal-running-gloves",
                                        "adidas-adizero-logo-running-tank-w","jordan-jumpman-wristbands"]))


def test_sportpoint_requires_exact_system_and_group_and_accounts_for_shipping():
    url = "https://www.sportpoint.lt/adidas-shoe"
    group = {"@type":"ProductGroup", "productGroupID":"123", "url":url, "name":"Test"}
    product = {"@type":"Product","inProductGroupWithID":"123","sku":"IF9406##7,5",
               "offers":{"url":url+"?select%5B4%5D=6", "price":59.25, "priceCurrency":"EUR",
                         "availability":"https://schema.org/InStock"}}
    page = ('<label for="option_name-4">Batų Dydis US:</label><script type="application/ld+json">' +
            json.dumps({"@graph":[group,product]}) + '</script>')
    p = parse_group("sportpoint_lt",url,page)
    assert p.style_code == "IF9406" and p.sizes[0].system == "US" and p.sizes[0].label == "7.5"
    assert not parse_group("sportpoint_lt",url,page.replace("Dydis US","Dydis UK"))
    assert not parse_group("sportpoint_lt",url,page.replace("EUR","USD"))
    assert delivery("sportpoint_lt",p.price) == 5 and delivery("sportpoint_lt",99) == 0
    assert delivery("beamhill_fi",99) == 10


def test_alert_retry_dedup_and_operator_isolation(setup):
    cfg, db, _ = setup
    cfg.sourcing.discord = True
    report = prepare(cfg, Inputs(lots=[lot()])).report()
    notifier = AsyncMock()
    notifier.send.side_effect = [False, True]
    def run():
        return asyncio.run(deliver(cfg, db, report, notifier))
    cfg.operator_profile_id = "non-default"
    assert run() == 0 and not notifier.send.called
    cfg.operator_profile_id = None
    assert run() == 0 and run() == 1 and run() == 0
    assert "Supplier lot" in notifier.send.await_args.args[0]
    assert notifier.send.await_count == 2


def test_cross_border_pickup_not_counted_and_stale_alert_suppressed(setup):
    cfg, db, _ = setup
    cfg.sourcing.regional = cfg.sourcing.discord = True
    p = fixtures.retail_products()[0]
    p.retailer = "outlet_lv"
    db.upsert_retail_product(p)
    report = prepare(cfg, Inputs()).report()
    assert report["estimate"]["units"] == 0
    assert by_size(report,"42")["references"][0]["local"]
    notifier = AsyncMock()
    notifier.send.return_value = True
    at = report["at"]
    report["at"] = (utcnow()-timedelta(minutes=30)).isoformat()
    assert not asyncio.run(deliver(cfg,db,report,notifier))
    report["at"] = at
    assert asyncio.run(deliver(cfg,db,report,notifier))
    assert "regional pickup" in notifier.send.await_args.args[0]


def test_ask_only_messages_are_conditional(setup):
    cfg, db, _ = setup
    cfg.sourcing.discord = True
    board = prepare(cfg, Inputs(lots=[lot()]))
    offer = by_size(board.report(), "42")["offers"][0]
    offer.update(units=[],total=0,capital=0,asks=[
        dict(price=170,currency="EUR",profit=15,venue="StockX")])
    notifier = AsyncMock()
    notifier.send.return_value = True
    assert asyncio.run(deliver(cfg,db,board.report(),notifier)) == 1
    assert "sale not guaranteed" in notifier.send.await_args.args[0]
