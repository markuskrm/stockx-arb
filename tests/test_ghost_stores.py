"""Offline checks for approved pickup locations and Discord separation."""
import asyncio
from datetime import timedelta
from unittest.mock import AsyncMock

from arb import fixtures, ghost_inventory as ghost
from arb.config import Secrets
from arb.ghost_sheets import map_requests
from arb.ghost_stores import (STORES, SPORTLAND, approved_source, branch_sizes,
                              recent_map, update_map)
from arb.sourcing import prepare
from arb.sourcing_alerts import deliver
from arb.sourcing_plan import Inputs
from test_ghost_inventory import AT, PAIR, PRICING
from test_sourcing import setup


def test_exact_store_codes_and_names():
    assert len(set(STORES)) == 13
    for code, name in SPORTLAND.items():
        assert approved_source(code, name.replace("Sportland Outlet", "Outlet")) == name
    assert not approved_source("3763", "Sportland Kurna")
    assert not approved_source("3763", "Outlet Kurna")
    assert not approved_source("3922", "Sportland Kurna")
    assert not approved_source("1160", "Outlet Eeden")
    assert branch_sizes("ballzy", {"ballzy-lab":{"42"}, "online":{"42"}}) == {}
    assert ghost.exact_stock("42", {"ballzy-lab":{"42"}}, AT.isoformat(), AT) == ("unknown", [])
    assert ghost.exact_stock("42", {"ballzy-lab":{"42"}, "ballzy-ulemiste":set(),
        "ballzy-ice-viru":set()}, AT.isoformat(), AT) == ("out", [])


def test_one_pair_at_approved_store_cannot_use_another_store_to_list_both():
    p = dict(PAIR, retailer="sportland", alias_ask=190, alias_at=AT.isoformat(), alias_bid=171)
    stock = {"42":{"Sportland Viru":1, "Sportland Kurna":5, "Outlet Eeden":3}}
    row, _, _ = ghost.evolve(p, {}, (AT.isoformat(), stock, 99), {}, PRICING, AT)
    assert row[0] != "LIST BOTH" and row[4] == "Sportland Viru"


def test_kk3075_maps_all_reported_sizes_but_only_recommends_supported_sizes(monkeypatch):
    sizes = {"ballzy-ulemiste":{"42","44","44.5","46"}, "ballzy-ice-viru":{"43.5","44"},
             "ballzy-lab":{"45.5"}, "online":{"47.5"}}
    pairs = [dict(PAIR, key="ballzy:"+label, slug="sl-72-pro", sku="KK3075", size=label,
                  stockx_ask=None, alias_ask=180, alias_at=AT.isoformat(), alias_last=180,
                  alias_last_at=(AT-timedelta(days=days)).isoformat()) for label, days in
             [("44.5",14), ("44",1), ("45.5",1)]]
    monkeypatch.setattr(ghost,"utcnow",lambda:AT)
    mock = AsyncMock(return_value=(AT.isoformat(), sizes, 99))
    monkeypatch.setattr(ghost, "observe", mock)
    def run(prev):
        return asyncio.run(ghost.refresh(dict(candidates=pairs,pricing=PRICING),prev,[]))
    state, report = run({})
    assert mock.await_count == 1
    assert [r[3] for r in report["rows"]] == ["44","44.5"]
    assert report["stores"][0]["products"][0]["sizes"] == "42, 44, 44.5, 46"
    assert report["stores"][0]["products"][0]["picks"] == ["44","44.5"]
    assert report["stores"][1]["products"][0]["picks"] == ["44"]
    assert len(report["stores"]) == 13
    assert "42, 44, 44.5, 46" in report["pending"][0]["cells"][5]
    assert len(report["pending"]) == 2
    for e in state["changes"]:
        e["delivered"] = True
    assert not run(state)[1]["pending"]
    mock.return_value = (None, {}, None)
    _, unknown = run(state)
    assert not unknown["rows"] and not unknown["pending"]
    assert unknown["stores"][0]["products"][0]["sizes"] == "42, 44, 44.5, 46"
    assert not recent_map(state,AT+timedelta(days=2))
    requests = map_requests(report["stores"],0)
    assert requests[0]["addSheet"]["properties"]["sheetId"] == 104
    assert all(r["updateCells"]["range"]["sheetId"]==104 for r in requests if "updateCells" in r)
    assert not any("addSheet" in req for req in map_requests(report["stores"],100))


def test_outlet_missing_data_and_confirmed_removal():
    data = {}
    p = dict(PAIR, retailer="outlet_ee")
    update_map(data,p,AT.isoformat(),{"42":{"Sportland Outlet Kurna":2, "Sportland Kurna":4}},
               {"42":90})
    update_map(data,p,AT.isoformat(),{"43":{}},{})
    assert list(data[p["url"]]["shops"]) == ["Sportland Outlet Kurna"]
    update_map(data,p,AT.isoformat(),{"42":{}},{})
    assert not data


def test_dedicated_destination_cannot_reuse_monitor():
    main = "https://discord.com/api/webhooks/100/token"
    for other in ("",main,main+"2","http://discord.com/api/webhooks/200/token"):
        assert not Secrets(discord_webhook_url=main, discord_ghost_webhook_url=other).ghost_destination()
    url = "https://discord.com/api/webhooks/200/second"
    s = Secrets(discord_webhook_url=main, discord_ghost_webhook_url=url)
    assert s.ghost_destination().discord_webhook_url == url and s.discord_webhook_url == main


def test_sell_now_and_planning_destinations_are_distinct(setup):
    cfg, db, store = setup
    cfg.sourcing.discord = True
    store.detail(fixtures.retail_products()[0],60)
    report = prepare(cfg, Inputs()).report()
    main, planning = AsyncMock(), AsyncMock()
    main.send.return_value = planning.send.return_value = True
    assert asyncio.run(deliver(cfg,db,report,planning,monitor=main))
    assert main.send.await_count and not planning.send.await_count
    assert all("Sell now" in c.args[0] and "Possible ask" not in c.args[0] for c in main.send.await_args_list)
    n = main.send.await_count
    for row in report["rows"]:
        for o in row["offers"]:
            o.update(channel="branch", location="Ballzy Ice")
    assert not asyncio.run(deliver(cfg,db,report,None,monitor=main))
    assert asyncio.run(deliver(cfg,db,report,planning,monitor=main))
    assert planning.send.await_count > 0 and main.send.await_count == n
