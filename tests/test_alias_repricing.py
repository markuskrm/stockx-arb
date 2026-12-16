"""Use mock provider responses and an isolated ledger during the Railway build."""
import asyncio
import copy
from datetime import datetime, timedelta
import json
import threading

import pytest

from arb import alias_repricing as job
from arb.config import AppConfig
from arb.db import Database
from arb.goat.market import FX_KV_KEY
from arb.models import GoatProduct, utcnow
from test_packet_contract import SLUG, VALID
from test_packet_daily_operation import policy
from test_packet_unknown_cooldown import make_client


@pytest.fixture
def shared():
    db = Database(":memory:")
    policy(db, daily=6000, catalog=1000)
    cfg = AppConfig()
    db.kv_set("packet:remaining", json.dumps(dict(credits=17000, observed_at=utcnow().isoformat())))
    db.kv_set(FX_KV_KEY, "0.91|" + utcnow().isoformat())
    gp = GoatProduct(product_id="777", sku="IW1282600", slug=SLUG, gender="youth")
    db.put_goat_product("sku:" + gp.sku, gp)
    try:
        yield cfg, db, gp
    finally:
        db.close()


def test_hold_and_budget_reserve(shared, monkeypatch):
    cfg, db, gp = shared
    monkeypatch.setattr(job, "RELEASE", utcnow() + timedelta(hours=1))
    assert job.room(db.conn, utcnow())["available"] == 0
    monkeypatch.setattr(job, "RELEASE", utcnow() - timedelta(hours=1))
    assert job.room(db.conn, utcnow())["available"] == 5850
    with db.conn:
        db.conn.execute("INSERT INTO packet_usage(started_at,endpoint,purpose,estimated_credits) "
                        "VALUES (?,?,?,?)", (utcnow().isoformat(), "/v1/alias/prices", "refresh", 5849))
    assert job.room(db.conn, utcnow())["available"] == 1
    db.kv_set("packet:remaining", json.dumps(dict(credits=150, observed_at=utcnow().isoformat())))
    assert job.room(db.conn, utcnow())["available"] == 0
    db.kv_set("packet:remaining", "")
    assert job.room(db.conn, utcnow())["available"] == 0
    with pytest.raises(ValueError):
        job.cohort({f"ARB_ALIAS_PASS_{n}": "1:X:abc12345:1" for n in range(1, 9)})


@pytest.mark.parametrize("outcome", ["bid", "no_bid", "unusable_response"])
def test_restart_only_charges_one_refresh(shared, monkeypatch, tmp_path, outcome):
    cfg, db, gp = shared
    now = utcnow()
    monkeypatch.setattr(job, "SINCE", (now - timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(job, "RELEASE", now - timedelta(minutes=1))
    records = {gp.product_id: (gp.sku, job.checksum(gp.slug + "|youth"), True)}
    body = copy.deepcopy(VALID)
    if outcome == "no_bid":
        del body["availability"][0]["highest_offer_cents"]
    if outcome == "unusable_response":
        body = {}
    calls = []

    async def run():
        client = await make_client(db, calls, body)
        market = job.PriceMarket(client, db, cfg.goat)
        try:
            for _ in range(2):
                assert await job.cycle(cfg, tmp_path, threading.Event(), records, db.conn, lambda: market, {})
        finally:
            await market.close()

    asyncio.run(run())
    assert calls == [SLUG]
    state = job.read_state(tmp_path)
    assert state["summary"]["job_credits"] == 1
    assert state["summary"]["checked"] == int(outcome != "unusable_response")
    row = state["rows"]["777"]
    assert row["status"] == outcome
    assert row["gender"] == "youth"
    assert db.conn.execute("SELECT purpose FROM packet_usage WHERE job=?", (job.JOB,)).fetchone()[0] == "refresh"
    assert outcome in job.report(tmp_path, True)[0].decode()
    assert json.loads(job.report(tmp_path, False)[0])["pending"] == 0


def test_native_reuse_ttl_and_identity():
    now = job.RELEASE + timedelta(hours=1)
    records = {str(n): ("ABC1", job.checksum("shoe|women"), True) for n in range(10)}
    books = {pid: dict(identity=["ABC1", "shoe", "women"], book=None) for pid in records}
    books["0"]["book"] = dict(at=now.isoformat(), bids={"9": [110, 82]}, sizes=1)
    books["1"]["book"] = dict(at=(now-timedelta(hours=13)).isoformat(), bids={}, sizes=2)
    books["2"]["identity"][2] = "men"
    books["3"]["retry"] = (now + timedelta(minutes=20)).isoformat()
    info = dict(at=now.isoformat(), books=books, empty_minutes=1440,
                budget={"available": 40, "pass_limit": 4}, charged=0)
    state, batch = job.reconcile(records, info, {})
    assert state["summary"]["checked"] == state["summary"]["with_bids"] == 1
    assert state["summary"]["review"] == 1
    assert state["rows"]["1"]["status"] == "empty_book_wait"
    assert state["rows"]["2"]["status"] == "identity_review"
    assert state["rows"]["3"]["status"] == "cooldown"
    assert len(batch) == 4 and not set(batch).intersection({"0", "1", "2", "3"})
    books["0"]["book"] = None
    info["budget"]["available"] = 0
    second, batch = job.reconcile(records, info, state["rows"])
    assert second["rows"]["0"]["status"] == "bid" and not batch


def test_wait_is_read_only_and_resumes_without_a_market(shared, monkeypatch, tmp_path):
    cfg, db, gp = shared
    now = utcnow()
    monkeypatch.setattr(job, "SINCE", (now - timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(job, "RELEASE", now + timedelta(hours=1))
    records = {gp.product_id: (gp.sku, job.checksum(gp.slug + "|youth"), True)}
    db.conn.execute("PRAGMA query_only=ON")
    memo = {}
    for _ in range(2):
        done = asyncio.run(job.cycle(cfg, tmp_path, threading.Event(), records, db.conn,
                                    lambda: pytest.fail("No paid client while waiting"), memo))
        assert not done
        summary = job.read_state(tmp_path)["summary"]
        assert summary["pending"] == 1
        assert summary["job_credits"] == 0 and summary["budget"]["available"] == 0


def test_railway_loop_can_reopen_volume_while_scanner_is_writing(shared, monkeypatch, tmp_path):
    cfg, db, gp = shared
    path = tmp_path / "state.db"
    monkeypatch.setenv("ARB_DB_PATH", str(path))
    cfg.goat.enabled = True
    cfg.alias.enabled = True
    cfg.execution_country = "EE"
    monkeypatch.setattr(job, "SINCE", (utcnow() - timedelta(minutes=5)).isoformat())
    monkeypatch.setattr(job, "RELEASE", utcnow() + timedelta(hours=1))
    records = {gp.product_id: (gp.sku, job.checksum(gp.slug + "|youth"), True)}
    monkeypatch.setattr(job, "cohort", lambda env: records)
    writer = Database(path)
    try:
        db.conn.backup(writer.conn)
        writer.conn.execute("PRAGMA journal_mode=WAL")
        writer.conn.execute("BEGIN IMMEDIATE")

        class Tick:
            def is_set(self):
                return False

            def wait(self, interval):
                return True

        asyncio.run(job.run(cfg, tmp_path, Tick()))
        assert job.read_state(tmp_path)["summary"]["counts"] == {"ready": 1}
    finally:
        writer.close()


def test_idle_slots_never_queue_or_stamp_a_scanner_turn(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    import time
    from arb.stockx.client import CrossProcessThrottle

    path = tmp_path / ".packet_ratelimit"
    path.write_text("0")
    idle = job.IdleTurns(CrossProcessThrottle(str(path), 1.05))
    with path.open("a+b") as live:
        fcntl.flock(live, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not idle.idle()
        with pytest.raises(job.LiveTurn):
            asyncio.run(idle.wait_turn())
        assert path.read_text() == "0"
    assert idle.idle()
    assert path.read_text() == "0"
    asyncio.run(idle.wait_turn())
    stamp = path.read_text()
    assert abs(float(stamp) - time.time()) < 2
    with pytest.raises(job.LiveTurn):
        asyncio.run(idle.wait_turn())
    assert path.read_text() == stamp


def test_new_pass_selects_only_spare_turns_and_never_takes_the_live_reserve(shared, monkeypatch):
    cfg, db, gp = shared
    at = utcnow()
    monkeypatch.setattr(job, "RELEASE", at - timedelta(days=1))
    records = {str(n): ("ABC1", job.checksum("shoe|women"), True) for n in range(24)}
    books = {pid: dict(identity=["ABC1", "shoe", "women"], book=None) for pid in records}
    quota = job.room(db.conn, at)
    assert quota["pass_limit"] == 12 and quota["live_reserve"] == 1500
    info = dict(at=max(at, datetime.fromisoformat(job.SINCE)).isoformat(),
                books=books, empty_minutes=1440, budget=quota, charged=0)
    state, batch = job.reconcile(records, info, {})
    assert len(batch) == 12
    with db.conn:
        db.conn.execute("""INSERT INTO packet_usage
            (started_at,completed_at,endpoint,purpose,estimated_credits,job)
            VALUES (?,?,'/v1/alias/prices','refresh',300,'Live inventory')""",
            (at.isoformat(), at.isoformat()))
    assert job.room(db.conn, at)["live_reserve"] == 1800
    db.kv_set("packet:remaining", json.dumps(dict(credits=1952, observed_at=at.isoformat())))
    assert job.room(db.conn, at)["pass_limit"] == 2
    db.kv_set("packet:remaining", json.dumps(dict(credits=1950, observed_at=at.isoformat())))
    assert job.room(db.conn, at)["pass_limit"] == 0


def test_lease_collision_preserves_product_for_live_scanner(shared):
    from arb.goat.market import packet_snapshot_key
    from arb.goat.operations import PacketOperations
    cfg, db, gp = shared
    ops = PacketOperations(db)
    owner = ops.acquire(packet_snapshot_key(gp.product_id))
    assert owner
    assert not job.eligible(db.conn, cfg, gp, utcnow()-timedelta(days=1), utcnow(), job.JOB)
    ops.release(packet_snapshot_key(gp.product_id), owner)
    assert job.eligible(db.conn, cfg, gp, utcnow()-timedelta(days=1), utcnow(), job.JOB)
