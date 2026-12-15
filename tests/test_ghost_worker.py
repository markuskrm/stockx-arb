import asyncio
from threading import Event

from arb import ghost_worker
from arb.ghost_inventory import load, save
from arb.ghost_sheets import Sheets


def worker(tmp_path):
    instance = ghost_worker.GhostWorker(tmp_path / 'state.db', tmp_path, tmp_path / 'scanner.enabled', Event())
    instance.directory.mkdir()
    return instance


def test_sheet_clears_old_generated_rows_in_one_write_without_touching_manual(tmp_path):
    requests = []
    tracker = Sheets(tmp_path / 'key.pem')
    with tracker.client:
        tracker.request = lambda method, suffix, **data: requests.append((method, suffix, data))
        tracker.publish({"rows": [], "changes": [], "coverage": {"sportland": {}, "ballzy": {}},
                         "at": "2026-11-30T11:00:00Z"}, 1000, 1000)
    assert len(requests) == 1
    method, suffix, data = requests[0]
    assert (method, suffix) == ("POST", ":batchUpdate")
    updates = [req["updateCells"] for req in data["json"]["requests"]]
    assert [item["range"]["sheetId"] for item in updates] == [0, 102, 103, 103]
    assert updates[0]["rows"] == [{"values": [{}]}]
    assert updates[0]["range"]["endRowIndex"] == 1000
    assert updates[0]["range"]["endColumnIndex"] == 23
    assert updates[2]["rows"][1]["values"][0]["userEnteredValue"] == {
        "stringValue": "30/11/2026, 13:00",
    }


def test_outbox_records_success_and_retries_failed_delivery(tmp_path, monkeypatch):
    instance = worker(tmp_path)
    delivered = []

    class Discord:
        def __init__(self, _):
            pass

        async def send(self, text):
            delivered.append(text)
            return 'STOCK LOST' in text

        async def close(self):
            pass

    events = [{'notify': True, 'delivered': False, 'cells': ['t', 'Pair', 'sku', '42', kind, 'detail']}
              for kind in ('STOCK LOST', 'PRICE RISK')]
    save(instance.state, {'changes': events})
    monkeypatch.setattr(ghost_worker, 'DiscordNotifier', Discord)
    monkeypatch.setenv("DISCORD_GHOST_WEBHOOK_URL", "https://discord.com/api/webhooks/1234/ghost")
    assert asyncio.run(instance.deliver({'changes': events})) == 1
    assert [event['delivered'] for event in load(instance.state, {})['changes']] == [True, False]
    assert asyncio.run(instance.deliver({'changes': events})) == 0
    assert len(delivered) == 3


def test_pickup_retries_only_temporary_contention(tmp_path, monkeypatch):
    import sqlite3
    import pytest
    from unittest.mock import AsyncMock
    instance = worker(tmp_path)
    instance.enabled.touch()
    instance.scanner_marker.touch()
    pause = AsyncMock()
    monkeypatch.setattr(ghost_worker.asyncio, "sleep", pause)
    instance.scan = AsyncMock(side_effect=[sqlite3.OperationalError("database is locked"), None])
    asyncio.run(instance.scan_with_retry())
    assert instance.scan.await_count == 2
    pause.assert_awaited_once_with(10)
    instance.scan = AsyncMock(side_effect=sqlite3.OperationalError("no such table"))
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(instance.scan_with_retry())
    assert instance.scan.await_count == 1
