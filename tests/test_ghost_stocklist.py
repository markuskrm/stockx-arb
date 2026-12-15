from unittest.mock import AsyncMock
from types import SimpleNamespace
import asyncio
import httpx
import json

from arb.ghost_stocklist import stocklist, sync_card
from test_ghost_inventory import AT, AVAILABLE, roll


def report():
    first = roll({}, AT, 99, AVAILABLE)[0]
    second = first.copy()
    second[3] = "44.5"
    return dict(rows=[first,second],at=AT.isoformat(),listed=[])


def test_card_groups_and_uses_recommended_route_only():
    data = report()
    data["rows"][0][10:12] = [165,15]
    payload = stocklist(data)
    msg = payload["embeds"][0]["description"]
    assert msg.count("ABC-123") == 1 and "EU 44.5" in msg and "EU 42" in msg
    assert "StockX €159" in msg and "Alias" not in msg and "1 model · 2 sizes" in msg
    assert "Buy €99" in msg and "All store sizes" in msg
    assert payload["allowed_mentions"]["parse"] == []


def test_stocklist_creates_once_then_edits_and_clears(tmp_path):
    p = tmp_path / "card.json"
    hook = "123456789012345678"
    mid = "123456789012345679"
    api = AsyncMock()
    api.post.return_value = api.patch.return_value = httpx.Response(200,json={"id":mid,"webhook_id":hook})
    client = SimpleNamespace(webhook_url=f"https://discord.com/api/webhooks/{hook}/fake",_http=api)
    blank = dict(rows=[],at=AT.isoformat())
    def send(data):
        return asyncio.run(sync_card(client,p,data))
    assert send(blank) and not api.post.await_count
    assert send(report()) and api.post.await_count == 1
    assert json.loads(p.read_text())["id"] == mid and "fake" not in p.read_text()
    assert send(report()) and api.patch.await_args.args[0].endswith("/messages/"+mid)
    assert send(blank) and api.post.await_count == 1
    assert "No new" in api.patch.await_args.kwargs["json"]["embeds"][0]["description"]
    api.patch.return_value = httpx.Response(500)
    assert not send(report()) and api.post.await_count == 1
    api.patch.return_value = httpx.Response(404,json={"code":10008})
    assert send(report()) and api.post.await_count == 2


def test_large_stocklist_links_to_sheet_within_embed_limits():
    data = report()
    first = data["rows"][0]
    data["rows"] = []
    for i in range(39):
        r = first.copy()
        r[2] = "SKU"+str(i)
        r[4] = "Sportland Ülemiste, Sportland Mustakivi, Sportland Viru"
        data["rows"].append(r)
    embeds = stocklist(data)["embeds"]
    assert all(len(e["description"])<=4096 for e in embeds)
    assert sum(len(e["description"]) for e in embeds)<5890
    assert "remaining sizes" in embeds[-1]["description"]
