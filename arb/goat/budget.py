"""One Packet allowance for every job using the production Railway volume."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
from pathlib import Path

CAP = 6000
SEARCH_CAP = 1000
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
    if expected is None:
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
        gap = expected - actual - outstanding
        if gap > 0:
            holds.append([(now + timedelta(hours=24)).isoformat(), gap])
            expected -= gap
        # A late response can carry an older, higher balance. Require a second
        # non-overlapping reading before moving the reconciliation baseline up.
        if actual > expected and not outstanding:
            if "higher" in state:
                expected = max(expected, min(actual, state["higher"] - _units(charged)))
            higher = actual
        else:
            higher = None
    else:
        higher = None
    updated = {"expected": expected, "holds": holds}
    if higher is not None:
        updated["higher"] = higher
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
