"""Cross-worker regressions. All Discord transports are mocks."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from arb import fixtures
from arb.goat.market import packet_snapshot_key, parse_alias_sell_now
from arb.models import GoatProduct, RetailSize, utcnow
from arb.scanner import ScanStats, _alias_opportunity, _maybe_alert
from arb.sourcing import prepare
from arb.sourcing_alerts import LEDGER, deliver, opportunities, queue_live_checks
from arb.sourcing_plan import Inputs
from test_alias_sell_now import packet_body
from test_sourcing import setup


@pytest.mark.parametrize("sourcing_first", [False, True])
def test_ballzy_air_max_single_live_delivery_even_when_cached(sourcing_first, setup):
    cfg, db, store = setup
    cfg.sourcing.discord = True
    shoe = fixtures.retail_products()[0]
    shoe.style_code, shoe.name, shoe.price = "DM0032-109", "Nike Air Max Plus", 149
    shoe.url = "https://ballzy.eu/en/product/nike-air-max-plus-dm0032-109-10-cnf"
    size = RetailSize(system="EU", label="45", us_size="11", in_stock=True)
    shoe.sizes = [size]
    store.detail(shoe, 3600)
    gp = GoatProduct(product_id="1949741", sku="DM0032 109", name=shoe.name,
                     slug="air-max-plus-white-blue", gender="men")
    db.put_goat_product("sku:"+shoe.style_code, gp)
    raw = packet_body({"availability":[dict(variant=dict(id=gp.slug, size=11, region_id="2",
        product_condition="PRODUCT_CONDITION_NEW", packaging_condition="PACKAGING_CONDITION_GOOD_CONDITION"),
        highest_offer_cents="25300", lowest_price_cents="27000")]}, gp.slug)
    [quote] = parse_alias_sell_now(raw, .9, 0)
    db.put_goat_snapshot(packet_snapshot_key(gp.product_id), [quote], raw)
    opp = _alias_opportunity(shoe, size, gp, quote, cfg)
    assert opp.key == "ballzy|goat:1949741|11"
    monitor, planning = AsyncMock(), AsyncMock()
    monitor.send.return_value = planning.send.return_value = True

    async def run():
        stats = ScanStats(False)
        report = prepare(cfg,Inputs()).report()
        row = next(r for r in report["rows"] if r["key"]=="Alias:1949741:11")
        assert row["us"] == "11" and row["eu"] is None
        assert row["offers"][0]["units"][0]["price"] == 253
        if sourcing_first:
            assert await deliver(cfg,db,report,planning) == 0
        await _maybe_alert(opp, None, cfg, db, monitor, stats)
        assert await deliver(cfg,db,report,planning) == 0
        # The alert used to be reclassified as a sourcing lead when only
        # the stock was refreshed after three hours.
        row["markets"][0]["at"] = (utcnow()-timedelta(hours=3)).isoformat()
        assert await deliver(cfg,db,report,planning) == 0
        await _maybe_alert(opp, None, cfg, db, monitor, stats)
        monitor.send.assert_awaited_once()
        planning.send.assert_not_awaited()
        assert not db.kv_get(LEDGER)
        db.mark_out_of_stock(opp.key)
        await _maybe_alert(opp, None, cfg, db, monitor, stats)
        assert monitor.send.await_count == 2 and "restock" in monitor.send.await_args.args[0]
    asyncio.run(run())


def test_separate_shops_promotions_and_extra_units_still_reach_sourcing(setup):
    cfg, db, store = setup
    cfg.sourcing.discord = True
    store.detail(fixtures.retail_products()[0],3600)
    report = prepare(cfg,Inputs()).report()
    row = next(r for r in report["rows"] if r["offers"])
    [web] = row["offers"]
    row["offers"].extend([
        dict(web, channel="branch", location="Ballzy Ice", units=web["units"]*2, quantity=2),
        dict(web, promotion="member sale", cost=web["cost"]-5),
        dict(web, shop="rademar",live_bid_at=None),
    ])
    notify = AsyncMock()
    notify.send.return_value = True
    assert asyncio.run(deliver(cfg,db,report,notify)) == 3
    assert any("Ballzy Ice" in call.args[0] for call in notify.send.await_args_list)
    assert any("member sale" in call.args[0] for call in notify.send.await_args_list)
    assert any("rademar" in call.args[0] for call in notify.send.await_args_list)
    for m in row["markets"]:
        m["at"] = (utcnow()-timedelta(minutes=12)).isoformat()
    assert not asyncio.run(deliver(cfg,db,report,notify))


def test_ask_only_when_bid_cannot_already_be_sold_at_live_floor(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[0]
    p.price = 115  # €2.60 bid profit is below the sourcing target but still sellable
    store.detail(p,3600)
    report = prepare(cfg,Inputs()).report()
    [o] = next(r["offers"] for r in report["rows"] if r["offers"])
    assert o["asks"] and not o["units"] and o["live_bid_at"]
    assert not list(opportunities(report,utcnow(),cfg))
    p.price = 120
    store.detail(p,3600)
    report = prepare(cfg,Inputs()).report()
    [item] = opportunities(report,utcnow(),cfg)
    assert item[1][0] == "Ask opportunity"


def test_new_bid_only_wakes_live_queue_once_and_respects_errors(setup):
    cfg, db, store = setup
    p = fixtures.retail_products()[0]
    store.detail(p, 3600)
    report = prepare(cfg, Inputs()).report()
    item = store.state(p.retailer, p.url)
    store.priced(item,"available",None,3600)
    assert not queue_live_checks(cfg, db, report)
    old = (utcnow()-timedelta(hours=1)).isoformat()
    with db.conn:
        db.conn.execute("UPDATE inventory_state SET bid_checked_at=?,bid_error='deferred'",(old,))
    assert not queue_live_checks(cfg, db, report)
    with db.conn:
        db.conn.execute("UPDATE inventory_state SET bid_error=NULL")
    assert queue_live_checks(cfg, db, report) == 1
    assert not queue_live_checks(cfg, db, report)
    assert store.state(p.retailer, p.url)["next_bid_at"] == ""
    assert db.conn.execute("SELECT COUNT(*) FROM opportunities").fetchone()[0] == 0
