import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import arb.ghost_inventory as ghost_inventory
from arb.config import AliasConfig, ProfitConfig, VatConfig
from arb.ghost_inventory import evolve
from arb.retailers.sportland_store import parse_pickup
from arb.ghost_pilot_market import anchored_ask


AT = datetime(2026, 11, 30, 10, tzinfo=timezone.utc)
PAIR = dict(key="ballzy:a", pair="Test pair", sku="ABC-123", size="42",
            market={"fetched_at": AT.isoformat(), "highest_bid":145}, stockx_ask=159, alias_ask=None,
            url="https://ballzy.eu/et/product/test-pair", stockx_url="https://stockx.com/test-pair")
PRICING = dict(profit=ProfitConfig().model_dump(), vat=VatConfig().model_dump(),
               alias=AliasConfig().model_dump(), minimum_profit=20, net_fx=.88)
AVAILABLE = {"ballzy-lab": set(), "ballzy-ulemiste": {"42"}, "ballzy-ice-viru": set()}
SOLD_OUT = {name: set() for name in AVAILABLE}


def roll(old, when, price, branches, listed=None):
    return evolve(PAIR, old, (when.isoformat(), branches, price), listed or {}, PRICING, when)


def test_stock_loss_alerts_only_after_confirmed_out_and_is_independent_of_price():
    row, state, events = roll({}, AT, 99, AVAILABLE)
    assert row[0] == "LIST StockX" and not events
    row, state, events = roll(state, AT + timedelta(minutes=5), 99, {})
    assert row[0] == "VERIFY STOCK" and not events
    row, state, events = roll(state, AT + timedelta(minutes=10), None, SOLD_OUT, {"StockX": 159})
    assert row[0] == "DELIST" and [x["cells"][4] for x in events] == ["STOCK LOST"]
    assert events[0]["notify"]
    _, _, events = roll(state, AT + timedelta(minutes=15), None, SOLD_OUT)
    assert not events


def test_price_rise_evaluates_the_real_active_ask_and_is_logged_and_alerted():
    _, state, _ = roll({}, AT, 99, AVAILABLE, {"StockX": 159})
    row, state, events = roll(state, AT + timedelta(minutes=5), 150, AVAILABLE, {"StockX": 159})
    assert row[0] == "REPRICE / DELIST"
    assert row[5:7] == [150, 99]
    assert [(x["cells"][4], x["notify"]) for x in events] == [
        ("RETAIL PRICE", False), ("PRICE RISK", True)]
    assert "-€" not in events[1]["cells"][5] and "€-" in events[1]["cells"][5]
    _, _, events = roll(state, AT + timedelta(minutes=10), 150, AVAILABLE, {"StockX": 159})
    assert not events


def test_market_ask_does_not_follow_an_unsupported_extreme():
    assert anchored_ask(800, 200) == 230
    assert anchored_ask(220, 200) == 220
    assert anchored_ask(800, None) is None


def test_both_markets_requires_two_source_units():
    pair = dict(PAIR, retailer="sportland", alias_ask=190, alias_at=AT.isoformat())
    row, _, _ = evolve(pair, {}, (AT.isoformat(), {"42": {"Sportland Viru": 2}}, 99),
                       {}, PRICING, AT)
    assert row[0] == "LIST BOTH"
    assert row[-2:] == ["Sportland", "BOTH"]
    row, _, _ = evolve(pair, {}, (AT.isoformat(), {"42": {"Sportland Viru": 1}}, 99),
                       {}, PRICING, AT)
    assert row[0] != "LIST BOTH" and "Choose one" in row[16]


def test_sportland_uses_pickup_sources_and_the_displayed_price():
    price = {"amount": {"value": 108, "currency": "EUR"}}
    source = dict(source_code="1169", name="Sportland Ülemiste", city="Tallinn",
                  status="1", available_qty=2)
    variants = [
        {"product": {"footwear_size": "1", "stock_status": "IN_STOCK",
                     "assigned_sources": [source, dict(source, source_code="default", available_qty=999)]}},
        {"product": {"footwear_size": "2", "stock_status": "IN_STOCK", "assigned_sources": None}},
    ]
    product = dict(sku="ABC_123", url_key="the-pair",
                   price={"maximalPrice": price}, variants=variants,
                   configurable_options=[{"attribute_code": "footwear_size", "values": [
                       {"value_index": 1, "label": "41"}, {"value_index": 2, "label": "42"}
                   ]}])
    branches, retail = parse_pickup({"data": {"products": {"items": [product]}}},
                                    "the-pair", "ABC-123")
    assert branches == {"41": {"Sportland Ülemiste": 2}}
    assert retail == {"41": 108, "42": 108}


def test_opportunities_only_show_confirmed_pickup_but_keep_delist_events(monkeypatch):
    pair = dict(PAIR, slug="confirmed")
    unavailable = dict(PAIR, key="ballzy:b", slug="online-only")
    unknown = dict(PAIR, key="ballzy:c", slug="unknown")
    unprofitable = dict(PAIR, key="ballzy:d", slug="unprofitable", stockx_ask=90)
    now = AT
    stock = {"confirmed": AVAILABLE, "online-only": dict(SOLD_OUT, online={"42"}),
             "unknown": {}, "unprofitable": AVAILABLE}

    async def observe(_, slug, sizes=None):
        return now.isoformat(), stock[slug], 99

    async def check(previous):
        return await ghost_inventory.refresh(
            {"candidates": [pair, unavailable, unknown, unprofitable], "pricing": PRICING},
            previous, []
        )

    monkeypatch.setattr(ghost_inventory, "observe", observe)
    monkeypatch.setattr(ghost_inventory, "utcnow", lambda: now)
    state, report = asyncio.run(check({}))
    assert [row[20] for row in report["rows"]] == [pair["key"]]
    assert [e["cells"][4] for e in report["pending"]] == ["LIST StockX"]
    assert "Sale is not guaranteed" in report["pending"][0]["cells"][5]
    state, report = asyncio.run(check(state))
    assert len(report["pending"]) == 1
    assert set(state["tracked"]) == {pair["key"], unavailable["key"], unknown["key"], unprofitable["key"]}
    now += timedelta(minutes=1)
    stock["confirmed"] = SOLD_OUT
    state, report = asyncio.run(check(state))
    assert report["rows"] == []
    assert report["pending"][0]["cells"][4] == "STOCK LOST"
    stock["confirmed"] = AVAILABLE
    state, report = asyncio.run(check(state))
    assert [e["cells"][4] for e in report["pending"]][-2:] == ["STOCK RETURNED", "LIST StockX"]


def test_profitable_alias_opportunity_blanks_the_losing_stockx_quote():
    pair = dict(PAIR, stockx_ask=90, alias_ask=190, alias_at=AT.isoformat(), alias_bid=180)
    row, _, _ = evolve(pair, {}, (AT.isoformat(), AVAILABLE, 99), {}, PRICING, AT)
    assert row[0] == "LIST Alias"
    assert row[7:10] == [None, None, None]
    assert row[11] > 0 and "top bid at 95% of ask" in row[16]


def test_pilot_accepts_positive_profit_below_the_old_roi_threshold():
    assert ghost_inventory.meets_floor(SimpleNamespace(profit=1, roic=.01), 0)
    assert not ghost_inventory.meets_floor(SimpleNamespace(profit=.001, roic=.01), 0)


def test_refresh_checks_every_shortlisted_product(monkeypatch):
    pairs = [dict(PAIR, key=f"ballzy:{i}", sku=f"SKU{i}", slug=f"pair-{i}",
                  url=f"https://ballzy.eu/et/product/pair-{i}") for i in range(15)]

    async def observe(_, slug, sizes=None):
        return AT.isoformat(), AVAILABLE, 99

    monkeypatch.setattr(ghost_inventory, "observe", observe)
    monkeypatch.setattr(ghost_inventory, "utcnow", lambda: AT)
    _, report = asyncio.run(ghost_inventory.refresh(
        {"candidates": pairs, "pricing": PRICING}, {}, []
    ))
    assert len(report["rows"]) == 3  # shortlisted per branch
    assert len(report["stores"][0]["products"]) == 15
    assert report["coverage"]["ballzy"]["pickup_products_checked"] == 15


def test_order_ranks_demand_ahead_of_profit(monkeypatch):
    pairs = [
        dict(PAIR, key="ballzy:slow", sku="SLOW", slug="slow", stockx_ask=210,
             market={"fetched_at": AT.isoformat(), "highest_bid": 185}),
        dict(PAIR, key="ballzy:close", sku="CLOSE", slug="close", stockx_ask=159,
             market={"fetched_at": AT.isoformat(), "highest_bid": 154}),
        dict(PAIR, key="ballzy:sold", sku="SOLD", slug="sold", stockx_ask=159,
             market={"fetched_at": AT.isoformat(), "highest_bid": 145, "sales_72h": 3}),
    ]

    async def observe(_, slug, sizes=None):
        return AT.isoformat(), AVAILABLE, 99

    monkeypatch.setattr(ghost_inventory, "observe", observe)
    monkeypatch.setattr(ghost_inventory, "utcnow", lambda: AT)
    _, report = asyncio.run(ghost_inventory.refresh(
        {"candidates": pairs, "pricing": PRICING}, {}, []
    ))
    assert [row[20] for row in report["rows"]] == [
        "ballzy:sold", "ballzy:close", "ballzy:slow",
    ]
