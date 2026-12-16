"""One Packet allowance for every job using the production Railway volume."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hmac
import json
import os
import secrets
import sqlite3
import tempfile
from pathlib import Path

CAP = 6000
SEARCH_CAP = 1000
ALIAS_PASS_JOB = "Alias repricing a37231e8c344"
PASS_PER_MINUTE = 12
LEDGER = Path("/data/state.db")
BALANCE_GUARD = "packet:balance-guard:v1"
# The pre-migration clearance sweep used a separate ledger. Its final reservation
# was at 09:19:20.385 UTC. Count the entire batch through its latest expiry.
SWEEP_START = datetime.fromisoformat("2026-12-15T08:40:16+00:00")
SWEEP_END = datetime.fromisoformat("2026-12-15T09:19:21+00:00")
SWEEP_RELEASE = SWEEP_END + timedelta(hours=24)
SWEEP_CREDITS = 2115


def configured():
    return bool(os.environ.get("ARB_PACKET_AUTHORITY") or os.environ.get("RAILWAY_SERVICE_ID"))


def is_authority(conn):
    """Match the actual SQLite connection, not a path supplied by a caller."""
    service = os.environ.get("RAILWAY_SERVICE_ID")
    env = os.environ.get("RAILWAY_ENVIRONMENT_ID")
    if not service or not env or os.environ.get("ARB_PACKET_AUTHORITY") != f"{service}:{env}":
        return False
    main = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), None)
    return bool(main and Path(main) == LEDGER and LEDGER.is_file() and not LEDGER.is_symlink())


def _guard(conn):
    row = conn.execute("SELECT v FROM kv WHERE k=?", (BALANCE_GUARD,)).fetchone()
    return json.loads(row[0]) if row else {"holds": []}


def _units(amount):
    value = Decimal(str(amount))
    if not value.is_finite() or value < 0 or value * 1000 != (value * 1000).to_integral_value():
        raise ValueError("Invalid Packet credit quantity")
    return int(value * 1000)


def _key_scope(directory, key):
    """Recognize a rotation on the private Railway volume.

    The random scope ID is independent of the key. Its authentication tag
    stays outside state.db, application recovery archives and diagnostic logs.
    """
    path = directory / ".packet-balance-scope"
    if path.exists():
        nonce, tag = path.read_bytes().split(b":", 1)
        if len(nonce) != 32 or len(tag) != 32:
            raise ValueError("Invalid Packet scope marker")
        if hmac.compare_digest(tag, hmac.digest(key.encode(), nonce, "sha256")):
            return nonce.decode("ascii")
    nonce = secrets.token_hex(16).encode("ascii")
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as marker:
        marker.write(nonce + b":" + hmac.digest(key.encode(), nonce, "sha256"))
        marker.flush()
        os.fsync(marker.fileno())
    os.replace(marker.name, path)
    return nonce.decode("ascii")


def _repair_initial_rotation(conn, state):
    """Reconcile the one known crossover from the account to a capped key.

    Require the original request, both provider readings and the exact hold
    before changing anything. Never modify a packet_usage row.
    """
    stamp = "2026-12-16T09:20:59.934075+00:00"
    until = (datetime.fromisoformat(stamp) + timedelta(hours=24)).isoformat()
    amount = _units(13650.8)
    hold = [until, amount]
    if state["holds"].count(hold) != 1 or state.get("expected") != _units(6000):
        return 0
    row = conn.execute("""SELECT id FROM packet_usage WHERE completed_at=?
        AND endpoint='/v1/alias/search' AND status=200 AND estimated_credits=1
        AND remaining_credits=6000""", (stamp,)).fetchone()
    if not row:
        return 0
    prior = conn.execute("""SELECT remaining_credits,completed_at FROM packet_usage
        WHERE id<? AND remaining_credits IS NOT NULL ORDER BY id DESC LIMIT 1""", (row[0],)).fetchone()
    if (not prior or prior[0] != 19651.8 or not prior[1]
            or not prior[1].startswith("2026-12-15T22:27:11.")):
        return 0
    state["holds"].remove(hold)
    state["expected"] = _units(6000 - 1)  # first header still showed the full key limit
    state["last_reading"] = _units(6000)
    state.pop("higher", None)
    conn.execute("INSERT INTO kv(k,v) VALUES (?,?)",
                 ("packet:rotation-repair:20261216", json.dumps({
                     "request_id": row[0], "completed_at": stamp, "retired_hold": amount / 1000,
                     "reason": "first reading of capped replacement key"})))
    return amount / 1000


def bind_service_balance(db_path):
    """Before startup, bind provider readings to their credential, never the allowance."""
    from ..packet_credentials import service_key
    key = service_key()
    if not key or not db_path.is_file() or not configured():
        return
    with closing(sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, timeout=15)) as conn:
        if not is_authority(conn):
            return
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            state = _guard(conn)
            scope = _key_scope(db_path.parent, key)
            if state.get("scope") == scope:
                return
            repaired = 0
            if "scope" not in state:
                repaired = _repair_initial_rotation(conn, state)
            else:
                # The rolling charges and every active hold span key changes.
                # Only the remaining-balance comparison starts a new series.
                state = {"holds": state["holds"]}
                conn.execute("DELETE FROM kv WHERE k='packet:remaining'")
            state["scope"] = scope
            conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                         (BALANCE_GUARD, json.dumps(state)))
        print("Packet balance scope initialized, prior crossover hold removed "
              + str(repaired), flush=True)


def request_cost(endpoint, cost):
    """Do not let a caller understate a known tariff or bypass the search cap."""
    if not endpoint.startswith("/v1/") or any(c in endpoint for c in ("?", "#", "%", "..", "//")):
        raise ValueError("Invalid Packet endpoint")
    minimum = {"/v1/yahoo/fx": 0.5, "/v1/catalog/goat/prices": 0.4}.get(endpoint, 1)
    return max(_units(cost), _units(minimum)) / 1000


def window(conn, daily, catalog, now):
    """One read model for reservation, dashboards and the repricing queue.

    In a writer this runs after BEGIN IMMEDIATE. No worker, policy epoch,
    request ID, process restart or calendar-day boundary resets the window.
    """
    cutoff = (now - timedelta(hours=24)).isoformat()
    raw, pending, searches, confirmed = conn.execute("""
        SELECT coalesce(sum(round(estimated_credits*1000)),0),
               coalesce(sum(CASE WHEN completed_at IS NULL THEN round(estimated_credits*1000) END),0),
               coalesce(sum(CASE WHEN endpoint='/v1/alias/search' THEN round(estimated_credits*1000) END),0),
               coalesce(sum(CASE WHEN purpose='confirmation' THEN round(estimated_credits*1000) END),0)
          FROM packet_usage WHERE started_at>? AND estimated_credits>0""", (cutoff,)).fetchone()
    sweep = SWEEP_CREDITS if configured() and SWEEP_START <= now < SWEEP_RELEASE else 0
    holds = _guard(conn)["holds"]
    drift = sum(amount for expires, amount in holds if datetime.fromisoformat(expires) > now)
    if not isinstance(drift, int) or drift < 0:
        raise ValueError("Invalid Packet balance hold")
    total = int(raw) + _units(sweep) + drift
    cap = min(CAP * 1000, _units(daily))
    search_cap = min(SEARCH_CAP * 1000, _units(catalog))
    return dict(window_start=cutoff, credits_per_24h=cap / 1000,
                credits_used=total / 1000, credits_available=max(0, cap - total) / 1000,
                tracked_credits=raw / 1000, pending_credits=pending / 1000,
                sweep_hold=sweep, sweep_hold_until=SWEEP_RELEASE.isoformat() if sweep else None,
                balance_hold=drift / 1000, confirmed_credits=confirmed / 1000,
                catalog_credits_used=searches / 1000, catalog_credits_per_24h=search_cap / 1000)


def pass_capacity(conn, now, account, remaining):
    """Keep live capacity inside both the rolling allowance and Packet balance.

    Protect a quarter of the daily allowance or half an hour at the last
    five minutes' non-pass pace, whichever is greater. Confirmation credits
    stay separate. Count physical attempts for pacing, even refunded ones.
    """
    minute = (now - timedelta(seconds=60)).isoformat()
    recent, attempts, in_flight = conn.execute("""
        SELECT coalesce(sum(CASE WHEN job IS NOT ? THEN estimated_credits END),0),
               count(CASE WHEN job=? AND started_at>? THEN 1 END),
               count(CASE WHEN job IS NOT ? AND completed_at IS NULL AND started_at>? THEN 1 END)
          FROM packet_usage WHERE started_at>?""", (
        ALIAS_PASS_JOB, ALIAS_PASS_JOB, minute, ALIAS_PASS_JOB, minute,
        (now - timedelta(minutes=5)).isoformat())).fetchone()
    daily = account["credits_per_24h"]
    confirmations = min(150, int(daily * .025))
    live = min(daily, max(daily * .25, round(recent * 6, 3)))
    upstream = max(0, (remaining or 0) - account["pending_credits"])
    free = max(0, int(min(upstream, account["credits_available"]) - confirmations - live))
    return dict(live_reserve=live, live_5m=round(recent, 3), live_pending=in_flight,
                pass_limit=min(free, max(0, PASS_PER_MINUTE - attempts)))


def reserve(conn, endpoint, cost, daily, catalog, now):
    from .operations import OperatingBudgetDeferred
    state = window(conn, daily, catalog, now)
    if _units(cost) > _units(state["credits_available"]):
        raise OperatingBudgetDeferred("Shared Packet rolling 24-hour limit reached")
    if endpoint == "/v1/alias/search" and (
            _units(state["catalog_credits_used"]) + _units(cost) > _units(state["catalog_credits_per_24h"])):
        raise OperatingBudgetDeferred("Shared Packet catalog allocation used", catalog_only=True)
    return state


def settle_balance(conn, now, charged, remaining):
    """Hold unexplained provider declines for 24 hours, once per decline.

    Run in the same transaction as settlement. Concurrent requests may
    already be reflected in the provider balance before their replies arrive.
    Never turn a later balance increase into additional daily allowance.
    """
    state = _guard(conn)
    holds = [[until, amount] for until, amount in state["holds"] if datetime.fromisoformat(until) > now]
    expected = state.get("expected")
    if expected is None and "scope" not in state:
        row = conn.execute("SELECT v FROM kv WHERE k='packet:remaining'").fetchone()
        if row and row[0]:
            prior = json.loads(row[0])
            if datetime.fromisoformat(prior["observed_at"]) >= SWEEP_END:
                expected = _units(prior["credits"])
    if expected is not None:
        expected = max(0, expected - _units(charged))
    if remaining is not None:
        actual = _units(remaining)
        outstanding = int(conn.execute("""
            SELECT coalesce(sum(round(estimated_credits*1000)),0) FROM packet_usage
             WHERE started_at>? AND completed_at IS NULL""",
            ((now - timedelta(hours=24)).isoformat(),)).fetchone()[0])
        if expected is None:
            expected = actual
            if actual == _units(CAP) and "scope" in state:
                expected = max(0, actual - _units(charged))
        gap = expected - actual - outstanding
        if gap > 0:
            holds.append([(now + timedelta(hours=24)).isoformat(), gap])
            expected -= gap
        # A late response can carry an older, higher balance. Require a second
        # non-overlapping reading before moving the reconciliation baseline up.
        # Flat headers are common on capped keys while Packet catches up.
        # They are not refills and must not erase the deductions already made.
        higher = state.pop("higher", None)
        if actual > expected and not outstanding:
            if higher is not None:
                expected = max(expected, min(actual, higher - _units(charged)))
            elif actual > state.get("last_reading", actual):
                state["higher"] = actual
        state["last_reading"] = actual
    else:
        state.pop("higher", None)
    updated = {**state, "expected": expected, "holds": holds}
    conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", (BALANCE_GUARD, json.dumps(updated)))


def sweep_evidence(conn):
    """Compare provider readings bracketing the earlier off-ledger sweep."""
    before = conn.execute("""SELECT id,started_at,remaining_credits FROM packet_usage
        WHERE started_at<? AND completed_at<? AND remaining_credits IS NOT NULL
        ORDER BY started_at DESC LIMIT 1""", (SWEEP_START.isoformat(),) * 2).fetchone()
    after = conn.execute("""SELECT id,started_at,remaining_credits FROM packet_usage
        WHERE started_at>=? AND remaining_credits IS NOT NULL
        ORDER BY started_at LIMIT 1""", (SWEEP_END.isoformat(),)).fetchone()
    if not before or not after:
        return None
    recorded = conn.execute("""SELECT coalesce(sum(estimated_credits),0) FROM packet_usage
        WHERE id>? AND id<=? AND completed_at IS NOT NULL""", (before[0], after[0])).fetchone()[0]
    return dict(start=before[1], end=after[1], provider_change=round(before[2]-after[2], 3),
                railway_credits=round(recorded, 3), difference=round(before[2]-after[2]-recorded, 3))
