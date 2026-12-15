"""Paper execution tests use frozen observations, no marketplaces or notifications."""
import asyncio
import json
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from arb import ghost_inventory
from arb.ghost_account import read_listings
from arb.ghost_pilot_market import snapshot
from arb.ghost_pricing import Inputs, minimum, net
from arb.ghost_shadow import simulate, watch_keys
from arb.ghost_sources import physical_stores, rademar_stock
from arb.models import utcnow
from test_ghost_inventory import AT, PAIR, PRICING
from test_sourcing import setup


def time(minutes):
    return AT + timedelta(minutes=minutes)


def pair(minutes=0, **kwargs):
    at = time(minutes).isoformat()
    value = dict(PAIR, key="sportland:v", system="EU", retailer="sportland", slug="pair",
                 stockx_id="v", market=dict(currency="EUR", highest_bid=145, lowest_ask=159,
                 variant_id="v", fetched_at=at))
    return dict(value, **kwargs)


def run(minutes, previous=None, *, prices=99, stores=None, stock_at=None, p=None, listed=None,
        inputs=None, account=None, cfg=None, extra=()):
    now = time(minutes)
    p = p or pair(minutes)
    market = dict(ghost=cfg or {}, pricing=PRICING, fx_at=AT.isoformat(),
                  account=account or dict(status="verified", at=now.isoformat(), items=[]))
    source = (stock_at or now.isoformat(), {"42": {"Viru": 2} if stores is None else stores},
              {"42": prices})
    candidates = {c["key"]: c for c in [p, *extra]}
    observations = {c["retailer"]: {"pair": source} for c in candidates.values()}
    data, report = simulate(market, candidates, observations, previous or {}, listed or {}, now, inputs)
    return json.loads(json.dumps(data)), json.loads(json.dumps(report))


@pytest.mark.parametrize("venue", ["StockX", "Alias"])
def test_net_floor_currency_and_fees(venue):
    spec = dict(PRICING, costs=10, floor=12)
    target = minimum(spec, venue, 99)
    assert net(spec, venue, target, 99) >= 12 > net(spec, venue, target - 1, 99)
    assert net(spec, venue, target, 99) == pytest.approx(net(dict(spec, costs=0), venue, target, 99)-10)


def test_one_paper_listing_per_size_despite_multiple_sources_and_no_count_from_replays():
    state, report = run(0, extra=[pair(key="outlet_ee:v", retailer="outlet_ee")])
    assert len(state["open"]) == 1
    assert {r["reason"] for r in report["rows"]} == {"Alternative", "Paper ask"}
    assert report["rows"][0]["quote"]["sales_72h"] is None
    assert state["open"]["v"]["ask"] == 158
    repeat, _ = run(5, state, p=pair())
    assert len(repeat["log"]) == 1 and not repeat["hits"]
    assert repeat["open"]["v"]["opened"] == AT.isoformat()
    assert state["checks"]["sportland:v"]["retail"] == 99


def test_crossing_at_original_price_then_timed_stock_and_profit_checks():
    s, _ = run(0)
    p = pair(5, stockx_ask=None)
    p["market"]["highest_bid"] = 160
    s, report = run(5, s, p=p)
    assert not s["open"] and report["summary"]["matches"] == 1
    assert "sportland:v" in watch_keys(s, {}, time(70))
    assert s["hits"][0]["ask"] == 158
    s, _ = run(35, s, stores={"Viru": 1})
    s, _ = run(65, s, prices=200)
    s, report = run(185, s, stores={})
    c = report["summary"]["checkpoints"]
    assert c["30"]["status"] == {"Available": 1} and c["30"]["net"] > 0
    assert c["60"]["status"] == {"Below floor": 1} and c["60"]["net"] == 0
    assert c["180"]["status"] == {"Lost": 1}
    _, out = run(20166, s)
    assert not out["hits"]


def test_stale_stock_price_change_and_account_failure_pause_instead_of_trading():
    s, _ = run(0)
    for kwargs in (dict(prices=300), dict(stock_at=AT.isoformat()), dict(account={"status": "unknown"}),
                   dict(listed={"sportland:v":{"StockX": 75}})):
        result, report = run(7, s, **kwargs)
        assert not result["open"] and result["log"][-1]["action"] == "Pause"
    assert report["controls"][0]["status"] == "Reprice or delist"
    result, report = run(5, s, stores={}, listed={"sportland:v":{"StockX": 170}})
    assert report["controls"][0]["status"] == "Delist"
    own = dict(status="verified", at=time(5).isoformat(), items=[dict(status="ACTIVE", variant="v", amount=110)])
    result, report = run(5, s, account=own)
    assert not result["open"] and report["controls"][0]["net"] < 0


def test_alias_unknown_queue_is_not_a_fill_and_recent_sales_are_deduplicated():
    def alias(minute, sold):
        return pair(minute, stockx_id=None, stockx_ask=None, alias_id="42:9", alias_ask=180,
                    alias_low=180, alias_at=time(minute).isoformat(), alias_last=180,
                    alias_last_at=time(sold).isoformat(), alias_bid=170)
    s, _ = run(0, p=alias(0, -1), prices=60, cfg={"min_net_eur":58})
    assert s["open"]["42:9"]["ahead"] is None
    s, report = run(5, s, p=alias(5, 3), prices=60)
    assert report["summary"]["possible"] == 1 and not report["summary"]["matches"]
    s, report = run(10, s, p=alias(10, 3), prices=60)
    assert len(s["hits"]) == 1 and report["rows"][0]["quote"]["sales_72h"] == 2


def test_evidence_queue_and_late_dated_trades():
    def evidence(at, sales):
        return Inputs(markets={"StockX:v":dict(at=time(at), currency="EUR", ask=158, ahead=1,
            sales=[dict(at=time(t), price=159) for t in sales])})
    s, _ = run(0, inputs=evidence(0, []))
    s, _ = run(5, s)
    s, _ = run(10, s, inputs=evidence(10, [2]))
    assert s["open"]["v"]["ahead"] == 0 and not s["hits"]
    s, _ = run(15, s, inputs=evidence(15, [2]))
    assert not s["hits"]
    s, r = run(20, s, inputs=evidence(20, [2, 17]))
    assert r["summary"]["matches"] == 1
    s, r = run(70, s)
    assert s["hits"][0]["checks"]["30"]["status"] == "Missed"


def test_web_size_requires_exact_current_branch_confirmation():
    p = pair(retailer="reede", key="reede:v", web_at=AT.isoformat(), web_price=99, system="US")
    s, r = run(0, p=p)
    assert not s["open"] and r["rows"][0]["reason"] == "Verify branch"
    confirmation = dict(at=AT, sku=p["sku"], size="42", system="US", quantity=1, price=95, branch="Reede")
    for system, count in (("EU", 0), ("US", 1)):
        s, _ = run(0, p=p, inputs=Inputs(pickups={p["key"]:dict(confirmation, system=system)}))
        assert len(s["open"]) == count


def test_rademar_requires_named_physical_stores_and_complete_negatives():
    shops = physical_stores([dict(id=i, title=str(i), city="Tallinn", enabled=1, is_physical_store=i < 3)
                             for i in (1, 2, 3)])
    v = dict(type="size", id=55, value="42", enabled=1)
    product = dict(product_code="ABC-123", variations=[v], prices=[dict(type="sale", value=79)])
    row = dict(shop_id=1, variation=v, quantity=0)
    def parse(rows):
        return rademar_stock("ABC-123", product, rows, shops)[0]
    assert parse([row, dict(row, shop_id=3, quantity=4)]) == {}
    assert parse([row, dict(row, shop_id=2)]) == {"42": {}}
    assert parse([dict(row, quantity=2)]) == {"42": {"Rademar Tallinn · 1": 2}}
    with pytest.raises(ValueError):
        parse([row, row])


def test_live_adapter_is_get_only_and_rejects_partial_or_duplicate_pages():
    class Client:
        async def get(self, path, params):
            assert path == "/selling/listings"
            i = params["pageNumber"]
            return dict(pageNumber=i, hasNextPage=i==1, listings=[dict(listingId="one",
                        status="ACTIVE", variant=dict(variantId="v"), amount="155", currencyCode="EUR")])
    with pytest.raises(ValueError):
        asyncio.run(read_listings(Client()))
    client = AsyncMock()
    client.get.return_value = dict(pageNumber=1, hasNextPage=False, listings=[])
    assert asyncio.run(read_listings(client))["status"] == "verified"


def test_market_snapshot_and_worker_path(setup, monkeypatch):
    from arb import fixtures
    cfg, db, _ = setup
    p = fixtures.retail_products()[0]
    p.retailer = "rademar"
    p.price = 55
    p.url = "https://www.rademar.ee/toode/nike"
    db.upsert_retail_product(p)
    old = p.model_copy(update={"url": p.url + "-retired", "price": 45})
    db.upsert_retail_product(old)
    with db.conn:
        db.conn.execute("UPDATE retail_products SET last_seen='2025-01-01' WHERE url=?", (old.url,))
    market = snapshot(cfg.db_file)
    assert market["coverage"]["rademar"]["catalog_products"] == 2
    assert market["coverage"]["rademar"]["retired_urls"] == 1
    assert all(c["url"] == p.url for c in market["candidates"])
    assert market["candidates"]
    market["account"] = dict(at=utcnow().isoformat(), status="verified", items=[])
    mock = AsyncMock(return_value={"nike": (utcnow().isoformat(), {"42": {"Shop": 2}}, {"42": 55})})
    monkeypatch.setattr(ghost_inventory, "rademar_batch", mock)
    saved, report = asyncio.run(ghost_inventory.refresh(market, {}, []))
    assert saved["shadow"]["open"] and report["shadow"]["summary"]["open"]
    assert not report["pending"] and not report["rows"]
    json.dumps(saved, allow_nan=False)
    json.dumps(report, allow_nan=False)


def test_prioritize_manual_then_shortlist_over_discovery(monkeypatch):
    pairs = [dict(PAIR, key="ballzy:" + x, slug=x) for x in ("new", "shortlist", "urgent")]
    previous = {"tracked": {p["key"]: dict(candidate=p, attempted_at=AT.isoformat(),
        last_list_action="LIST Alias") for p in pairs[1:]}}
    mock = AsyncMock(return_value=(None, {}, None))
    monkeypatch.setattr(ghost_inventory, "observe", mock)
    asyncio.run(ghost_inventory.refresh(dict(candidates=pairs, pricing=PRICING), previous,
                                       [["ballzy:urgent", "Alias", 140, "LISTED"]]))
    assert [c.args[1] for c in mock.await_args_list] == ["urgent", "shortlist", "new"]


def test_worker_upgrade_retains_old_watch_without_using_expired_ask(monkeypatch):
    p = dict(PAIR, retailer="ballzy", slug="pair")
    old = {"tracked":{p["key"]:dict(candidate=p, last_stock="available", retail=99)}}
    mock = AsyncMock(return_value=(AT.isoformat(), {"ballzy-ulemiste":{"42"}}, 99))
    monkeypatch.setattr(ghost_inventory, "utcnow", lambda: AT)
    monkeypatch.setattr(ghost_inventory, "observe", mock)
    saved, report = asyncio.run(ghost_inventory.refresh(
        dict(ghost={}, pricing=PRICING, candidates=[]), old, []))
    assert saved["tracked"][p["key"]]["stock"] == "available"
    assert not report["shadow"]["rows"] and not report["pending"]


def test_dashboard_renders_each_tab_without_html_injection(tmp_path):
    import shutil
    import subprocess
    from arb.ghost_dashboard import PAGE
    node = shutil.which("node")
    if not node:
        pytest.skip("Node is optional")
    _, report = run(0, p=pair(pair="<img onerror=alert()>", url="javascript:alert()"))
    data = dict(at=AT.isoformat(), coverage={"sportland": {}}, shadow=report)
    script = PAGE.split("<script>")[1].split("</script>")[0]
    script = script.replace("refresh();setInterval(refresh,60000);", "")
    js = tmp_path / "test.cjs"
    js.write_text("""
const assert = require('node:assert/strict');
const elems={}, document={createElement:()=>({setAttribute(){}}),
 getElementById:id=>elems[id]??={value:'',children:[],appendChild(v){this.children.push(v)},replaceChildren(){},add(){}}};
class Option {}
const fetch=async()=>({ok:true,json:async()=>""" + json.dumps([data]) + """[0]});
""" + script + """
refresh().then(()=>{
 assert(elems.grid.innerHTML.includes('&#60;img'));
 assert(!elems.grid.innerHTML.includes('href="javascript:'));
 for(const b of elems.tabs.children)b.onclick();
 assert.equal(elems.tabs.children.length,5);
 assert(elems.checks.innerHTML.includes('180 min'));
});
""", encoding="utf-8")
    subprocess.run([node, str(js)], check=True, timeout=10)
