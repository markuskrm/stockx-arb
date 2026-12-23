"""Real WAL contention must not turn a temporary lock into a scanner exit."""
import asyncio
from contextlib import closing
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
import arb.inventory as inventory


def test_cooldown_read_does_not_claim_the_wal_writer_lock(tmp_path):
    path = tmp_path / "state.db"
    db = Database(path)
    try:
        db.retailer_host_cooldown("ballzy.eu", 12345)
        db.conn.execute("PRAGMA busy_timeout=10")
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("BEGIN IMMEDIATE")
            try:
                assert db.retailer_host_cooldown("ballzy.eu") == 12345
            finally:
                writer.rollback()
    finally:
        db.close()


@pytest.mark.parametrize("worker", ["stock", "price"])
def test_transient_contention_retries_worker_without_closing_the_shared_db(monkeypatch, worker):
    async def scenario():
        db = Database(":memory:")
        store = SimpleNamespace(db=db, seed=lambda names:None, update_market_keys=lambda names:None,
                                track_missing=lambda names:None, prune=lambda days:None)
        cfg = AppConfig(retailers={"ballzy":RetailerConfig()})
        cfg.inventory.idle_seconds = 0.01
        client = AsyncMock()
        monkeypatch.setattr(inventory, "InventoryStore", lambda db:store)
        monkeypatch.setattr(inventory, "inventory_summary", lambda conn:[])
        monkeypatch.setattr("arb.config.Secrets", lambda:SimpleNamespace(packet_configured=False))
        monkeypatch.setattr("arb.cli._build_stockx", lambda *args:(client, object(), object()))
        never = asyncio.Event()
        retried = asyncio.Event()
        async def catalogs(*args):
            await never.wait()
        monkeypatch.setattr(inventory, "sync_catalog", catalogs)
        calls = {"host":0, "price":0}
        def wait(*args):
            calls["host"] += 1
            if worker == "stock" and calls["host"] == 2:
                raise sqlite3.OperationalError("database is locked")
            return 0
        monkeypatch.setattr(inventory, "host_wait", wait)
        async def stocks(*args, **kwargs):
            if worker == "stock":
                retried.set()
            await never.wait()
        async def prices(*args, **kwargs):
            calls["price"] += 1
            if worker == "price" and calls["price"] == 1:
                raise sqlite3.OperationalError("database is locked")
            if worker == "price":
                retried.set()
            await never.wait()
        monkeypatch.setattr(inventory, "refresh_stock", stocks)
        monkeypatch.setattr(inventory, "create_scraper", lambda *args: AsyncMock())
        monkeypatch.setattr(inventory, "price_inventory", prices)
        task = asyncio.create_task(inventory.run_inventory_loop(cfg, db, AsyncMock()))
        try:
            await asyncio.wait_for(retried.wait(), timeout=1)
            assert not task.done()
            assert db.conn.execute("SELECT 1").fetchone()[0] == 1
            client.close.assert_not_awaited()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            db.close()
    asyncio.run(scenario())
