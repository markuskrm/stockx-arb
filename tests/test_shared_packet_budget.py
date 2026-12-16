"""The production budget is shared across jobs, connections and restarts."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from threading import Barrier
from unittest.mock import AsyncMock

import httpx
import pytest

from arb.config import GoatConfig
from arb.db import Database
from arb.goat import budget
from arb.goat.client import PacketBudgetExhausted, PacketClient
from arb.goat.operations import (OperatingBudgetDeferred, PacketOperations, PilotDeferred,
                                 packet_job)
from test_packet_daily_operation import policy


PRICE = "/v1/alias/prices"
SEARCH = "/v1/alias/search"


def now():
    return datetime.now(timezone.utc)


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("RAILWAY_SERVICE_ID", "scanner")
    monkeypatch.setenv("RAILWAY_ENVIRONMENT_ID", "prod")
    monkeypatch.setenv("ARB_PACKET_AUTHORITY", "scanner:prod")
    monkeypatch.setenv("PACKET_API_KEY", "fake")
    path = tmp_path / "state.db"
    monkeypatch.setattr(budget, "LEDGER", path)
    monkeypatch.setattr(budget, "SWEEP_START", now() + timedelta(days=1))
    db = Database(path)
    policy(db, daily=6000, catalog=1000)
    try:
        yield db
    finally:
        db.close()


def seed(db, cost, endpoint=PRICE):
    with db.conn:
        db.conn.execute("""INSERT INTO packet_usage
            (started_at,completed_at,status,endpoint,purpose,estimated_credits,job)
            VALUES (?,?,200,?,'refresh',?,'Prior job')""",
            (now().isoformat(), now().isoformat(), endpoint, cost))


def test_a_separate_db_or_policy_reset_cannot_grant_new_credit(ledger):
    other = Database(":memory:")
    try:
        policy(other, daily=6000, catalog=1000)
        with pytest.raises(PilotDeferred, match="shared Railway"):
            PacketOperations(other).begin(PRICE, "confirmation", "alternate", 1)
    finally:
        other.close()
    seed(ledger, 6000)
    policy(ledger, daily=9000, catalog=2000)
    with pytest.raises(OperatingBudgetDeferred):
        PacketOperations(ledger).begin(PRICE, "confirmation", "reset", 1)
    ledger.kv_set("packet:pilot", "{}")
    with pytest.raises(PilotDeferred):
        PacketOperations(ledger).begin(PRICE, "refresh", "missing", 1)


def test_two_workers_race_for_last_credit_then_restart(ledger):
    seed(ledger, 5999)
    barrier = Barrier(2)

    def try_last(name):
        db = Database(budget.LEDGER)
        try:
            ops = PacketOperations(db)
            barrier.wait(timeout=10)
            try:
                ops.begin(PRICE, "confirmation", name, 1)
                return True
            except OperatingBudgetDeferred:
                return False
        finally:
            db.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(try_last, ["manual", "scanner"])) == [False, True]
    state = budget.window(ledger.conn, 6000, 1000, now())
    assert state["pending_credits"] == 1 and state["credits_available"] == 0
    with pytest.raises(OperatingBudgetDeferred):
        PacketOperations(ledger).begin("/v1/yahoo/fx", "fx", "", 0.5)
    assert budget.window(ledger.conn, 6000, 1000, now()+timedelta(days=1, seconds=2))["credits_used"] == 0


def test_prior_sweep_blocks_every_job_and_expires_once(ledger, monkeypatch):
    monkeypatch.setattr(budget, "SWEEP_START", now()-timedelta(hours=1))
    monkeypatch.setattr(budget, "SWEEP_RELEASE", now()+timedelta(minutes=10))
    seed(ledger, 5804.2)
    ops = PacketOperations(ledger)
    for endpoint, purpose in [(PRICE, "refresh"), (PRICE, "confirmation"), (SEARCH, "discovery"),
                              ("/v1/yahoo/fx", "fx"), ("/v1/stockx/asks", "refresh")]:
        with pytest.raises(OperatingBudgetDeferred):
            ops.begin(endpoint, purpose, "", 1)
    state = budget.window(ledger.conn, 6000, 1000, now())
    assert state["credits_used"] == 7919.2 and state["credits_available"] == 0
    later = budget.window(ledger.conn, 6000, 1000, now()+timedelta(minutes=11))
    assert later["credits_used"] == 5804.2 and later["sweep_hold"] == 0


def test_drift_is_held_once_across_clients_and_not_refunded_by_a_top_up(ledger):
    ops = PacketOperations(ledger)
    ops.finish(ops.begin(PRICE, "refresh", "a", 1), 200, remaining=10000)
    first = ops.begin(PRICE, "refresh", "b", 1)
    second = ops.begin(PRICE, "refresh", "c", 1)
    ops.finish(second, 200, remaining=9998)
    ops.finish(first, 200, remaining=9999)
    assert budget.window(ledger.conn, 6000, 1000, now())["balance_hold"] == 0
    ops.finish(ops.begin(PRICE, "refresh", "d", 1), 200, remaining=9900)
    ops.finish(ops.begin(PRICE, "refresh", "e", 1), 200, remaining=9899)
    ops.finish(ops.begin(PRICE, "refresh", "f", 1), 200, remaining=11000)
    state = budget.window(ledger.conn, 6000, 1000, now())
    assert state["balance_hold"] == 97 and state["credits_used"] == 103
    assert budget.window(ledger.conn, 6000, 1000, now()+timedelta(hours=25))["balance_hold"] == 0


def test_ambiguous_timeouts_remain_covered_clear_rejections_release(ledger):
    ops = PacketOperations(ledger)
    bad = ops.begin(PRICE, "refresh", "timeout", 1)
    ops.finish(bad, 0, error_kind="ReadTimeout")
    ops.finish(bad, 0, error_kind="ConnectTimeout")
    ops.finish(ops.begin(PRICE, "refresh", "retry", 1), 503)
    ops.finish(ops.begin(PRICE, "refresh", "valid", 0.01), 200)
    ops.finish(ops.begin("/v1/yahoo/fx", "fx", "", 0.5), 200)
    assert budget.window(ledger.conn, 6000, 1000, now())["credits_used"] == 2.5


def test_catalog_is_a_sublimit_and_not_an_extra_pool(ledger):
    seed(ledger, 1000, SEARCH)
    ops = PacketOperations(ledger)
    with pytest.raises(OperatingBudgetDeferred) as exc:
        ops.begin(SEARCH, "confirmation", "search", 1)
    assert exc.value.catalog_only
    assert ops.begin(PRICE, "refresh", "existing", 1)
    assert budget.window(ledger.conn, 6000, 1000, now())["credits_used"] == 1001


def test_real_transport_hook_requires_reserved_authority(ledger, monkeypatch):
    seed(ledger, 5849)
    calls = []

    async def run():
        client = PacketClient("fake", ledger, GoatConfig())
        hooks = client._http.event_hooks
        await client._http.aclose()
        client._throttle = AsyncMock()
        client._http = httpx.AsyncClient(base_url="https://api.pckt.sh", event_hooks=hooks,
            transport=httpx.MockTransport(lambda req: calls.append(req.url.path) or httpx.Response(200, json={})))
        try:
            with pytest.raises(PacketBudgetExhausted):
                await client._http.get(PRICE)
            await packet_job("Sourcing board")(client.get)(PRICE)
            with pytest.raises(PacketBudgetExhausted):
                await packet_job("Alias repricing")(client.get)(PRICE)
            with client.confirmation():
                await packet_job("Live inventory")(client.get)(PRICE)
            monkeypatch.delenv("RAILWAY_SERVICE_ID")
            monkeypatch.delenv("ARB_PACKET_AUTHORITY")
            with client.confirmation(), pytest.raises(PacketBudgetExhausted, match="Live Packet"):
                await client.get(PRICE)
        finally:
            await client.close()

    asyncio.run(run())
    assert calls == [PRICE, PRICE]


@pytest.mark.parametrize("base, supplied", [
    ("https://api.pckt.sh", "old-file-value"),
    ("https://other.invalid", "fake"),
    ("http://api.pckt.sh", "fake"),
])
def test_other_credential_or_destination_never_reaches_transport(ledger, base, supplied):
    async def run():
        client = PacketClient(supplied, ledger, GoatConfig())
        hooks = client._http.event_hooks
        await client._http.aclose()
        client._throttle = AsyncMock()
        client._http = httpx.AsyncClient(base_url=base, event_hooks=hooks,
            transport=httpx.MockTransport(lambda req: pytest.fail("Unexpected provider request")))
        try:
            with pytest.raises(PacketBudgetExhausted):
                await client.get(PRICE)
        finally:
            await client.close()

    asyncio.run(run())
    assert budget.window(ledger.conn, 6000, 1000, now())["credits_used"] == 0


def test_key_rotation_preserves_charges_and_true_holds(ledger, monkeypatch):
    budget.bind_service_balance(budget.LEDGER)
    ops = PacketOperations(ledger)
    ops.finish(ops.begin(PRICE, "refresh", "first", 1), 200, remaining=19655.8)
    ops.finish(ops.begin(PRICE, "refresh", "second", 1), 200, remaining=19651.8)
    before = budget.window(ledger.conn, 6000, 1000, now())
    assert before["balance_hold"] == 3
    previous = budget._guard(ledger.conn)["scope"]
    budget.bind_service_balance(budget.LEDGER)
    assert budget._guard(ledger.conn)["scope"] == previous
    monkeypatch.setenv("PACKET_API_KEY", "rotated-fake")
    budget.bind_service_balance(budget.LEDGER)
    assert budget._guard(ledger.conn)["scope"] != previous
    assert not ledger.kv_get("packet:remaining")
    ops.finish(ops.begin(SEARCH, "discovery", "third", 1), 200, remaining=6000)
    for remaining in (6000, 6000, 5996):
        ops.finish(ops.begin(PRICE, "refresh", "legit", 1), 200, remaining=remaining)
    budget.bind_service_balance(budget.LEDGER)
    summary = budget.window(ledger.conn, 6000, 1000, now())
    assert summary["balance_hold"] == 3
    assert summary["tracked_credits"] == 6 and summary["credits_used"] == 9
    assert "rotated-fake" not in ledger.kv_get(budget.BALANCE_GUARD)
    seed(ledger, 5991)
    with pytest.raises(OperatingBudgetDeferred):
        ops.begin(PRICE, "confirmation", "hard cap", 1)


@pytest.mark.parametrize("old_remaining, target", [(19651.8, 0), (19650.8, 13650.8)])
def test_rotation_hold_repair_requires_exact_evidence(ledger, monkeypatch, old_remaining, target):
    monkeypatch.setattr(budget, "SWEEP_START", datetime(2099, 1, 1, tzinfo=timezone.utc))
    when = datetime.fromisoformat("2026-12-16T09:20:59.934075+00:00")
    expires = (when + timedelta(hours=24)).isoformat()
    old = "2026-12-15T22:27:11.408912+00:00"
    state = {"holds": [[expires, 13650800], [expires, 2000]], "expected": 6000000}
    ledger.kv_set(budget.BALANCE_GUARD, json.dumps(state))
    with ledger.conn:
        ledger.conn.executemany("""INSERT INTO packet_usage
            (started_at,completed_at,status,endpoint,purpose,estimated_credits,remaining_credits)
            VALUES (?,?,200,?,'discovery',1,?)""",
            [(old, old, PRICE, old_remaining), (when.isoformat(), when.isoformat(), SEARCH, 6000)])
    for _ in range(2):
        budget.bind_service_balance(budget.LEDGER)
        view = budget.window(ledger.conn, 6000, 1000, when + timedelta(hours=1))
        assert view["balance_hold"] == target + 2
        assert view["tracked_credits"] == 2 and view["catalog_credits_used"] == 1
        assert bool(ledger.kv_get("packet:rotation-repair:20261216")) == (target == 0)


def test_pass_rechecks_allowance_after_planning_and_yields_to_pending_live(ledger):
    ops = PacketOperations(ledger)
    ledger.kv_set("packet:remaining", json.dumps(dict(credits=10000, observed_at=now().isoformat())))

    @packet_job(budget.ALIAS_PASS_JOB)
    async def price():
        return ops.begin(PRICE, "refresh", "backfill", 1)

    active = ops.begin(PRICE, "confirmation", "scanner", 1)
    with pytest.raises(OperatingBudgetDeferred) as caught:
        asyncio.run(price())
    assert caught.value.catalog_only
    ops.finish(active, 200, remaining=9999)
    with ledger.conn:
        old = (now()-timedelta(hours=1)).isoformat()
        ledger.conn.execute("""INSERT INTO packet_usage
            (started_at,completed_at,endpoint,purpose,estimated_credits,job)
            VALUES (?,?,?,'refresh',4348,'Live inventory')""", (old, old, PRICE))
    ops.finish(asyncio.run(price()), 200, remaining=9998)
    with pytest.raises(OperatingBudgetDeferred):
        asyncio.run(price())
    assert ops.begin(PRICE, "refresh", "live", 1)
    assert ops.begin(PRICE, "confirmation", "urgent", 1)
    assert ledger.kv_get("packet:provider_pause_until") is None


def test_pass_minute_ceiling_survives_restart_and_leaves_scanner_untouched(ledger):
    ledger.kv_set("packet:remaining", json.dumps(dict(credits=10000, observed_at=now().isoformat())))
    ops = PacketOperations(ledger)

    @packet_job(budget.ALIAS_PASS_JOB)
    async def submit(worker):
        return worker.begin(PRICE, "refresh", "backfill", 1)

    for _ in range(budget.PASS_PER_MINUTE):
        ops.finish(asyncio.run(submit(ops)), 200)
    peer = Database(budget.LEDGER)
    try:
        with pytest.raises(OperatingBudgetDeferred):
            asyncio.run(submit(PacketOperations(peer)))
        assert PacketOperations(peer).begin(PRICE, "refresh", "live", 1)
        later = now() + timedelta(seconds=61)
        account = budget.window(ledger.conn, 6000, 1000, later)
        assert budget.pass_capacity(ledger.conn, later, account, 9900)["pass_limit"] == 12
    finally:
        peer.close()
