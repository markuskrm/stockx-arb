"""Durable Packet accounting, pilot bounds and renewable operating budgets."""
from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from contextvars import ContextVar
from functools import wraps
from datetime import datetime, timedelta, timezone

from . import budget as shared

PILOT_KEY = 'packet:pilot'
_JOB = ContextVar('packet_job', default='Other')
LIVE_BUFFER = 8
LOW_BALANCE_BATCH = 5
# Below this balance, research jobs stop so live checks get what is left.
SOURCING_RESERVE = 1000
SOURCING_JOBS = {'Sourcing board', 'Reverse sourcing'}


def out_of_credits(last_error):
    """The provider's own refusal. The next successful price read clears it."""
    try:
        return json.loads(last_error or '{}').get('reason') == 'out_of_credits'
    except (ValueError, AttributeError):
        return False


def runway(remaining, daily, last_error, now):
    """Projected end of the balance at the average of the last three full days."""
    spent = [r['credits'] for r in daily if r['day'] < now.isoformat()[:10] and r['credits']][-3:]
    empty = out_of_credits(last_error)
    result = {'out_of_credits': empty, 'per_day': round(sum(spent) / len(spent)) if spent else None}
    if spent and not empty and remaining:
        seen = datetime.fromisoformat(remaining['observed_at'])
        days = float(remaining['credits']) * len(spent) / sum(spent)
        result.update(days=round(days, 1), runs_out_at=(seen + timedelta(days=days)).isoformat())
    return result


def allow_live_rotation(conn, balance, cost, endpoint, reserve):
    """Spend a paced share of a low balance across live inventory.

    Called inside the same immediate transaction that records the reservation.
    Keep the final few credits for executable bids and leave room for prices
    after catalog lookups. A refill restores normal pacing automatically.
    """
    if _JOB.get() != 'Live inventory' or reserve <= LIVE_BUFFER:
        return False
    since = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()
    used, searches, pending = conn.execute("""
        SELECT coalesce(sum(CASE WHEN purpose NOT IN ('confirmation','fx')
            THEN estimated_credits END),0),
            coalesce(sum(CASE WHEN endpoint='/v1/alias/search' THEN estimated_credits END),0),
            coalesce(sum(CASE WHEN completed_at IS NULL THEN estimated_credits END),0)
        FROM packet_usage WHERE started_at>=?""", (since,)).fetchone()
    return (balance - pending - cost >= LIVE_BUFFER and used + cost <= LOW_BALANCE_BATCH
            and (endpoint != '/v1/alias/search' or searches + cost <= 2))


def packet_job(name):
    """Attribute a shared client's physical calls to their requesting async task."""
    def decorate(fn):
        @wraps(fn)
        async def run(*args, **kwargs):
            token = _JOB.set(name)
            try:
                return await fn(*args, **kwargs)
            finally:
                _JOB.reset(token)
        return run
    return decorate


SCHEMA = """
CREATE TABLE IF NOT EXISTS packet_usage (
 id INTEGER PRIMARY KEY,started_at TEXT NOT NULL,completed_at TEXT,
 endpoint TEXT NOT NULL,purpose TEXT NOT NULL,identity TEXT,
 estimated_credits REAL NOT NULL,status INTEGER,remaining_credits REAL,error_kind TEXT,job TEXT
);
CREATE INDEX IF NOT EXISTS idx_packet_usage_time ON packet_usage(started_at);
CREATE TABLE IF NOT EXISTS packet_leases (
 identity TEXT PRIMARY KEY,owner TEXT NOT NULL,expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS packet_reuse (
 day TEXT NOT NULL,purpose TEXT NOT NULL,count INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(day,purpose)
);
"""


def utcnow():
    return datetime.now(timezone.utc).isoformat()


def recent_balance(db):
    """Allow a normal request to detect a top-up after an hour without updates."""
    try:
        report = json.loads(db.kv_get('packet:remaining') or '{}')
        age = datetime.now(timezone.utc) - datetime.fromisoformat(report['observed_at'])
        balance = float(report['credits'])
        if timedelta(0) <= age < timedelta(hours=1) and math.isfinite(balance) and balance >= 0:
            return balance
    except (ValueError, KeyError, TypeError):
        pass
    return None


class PilotDeferred(RuntimeError):
    pass


class OperatingBudgetDeferred(PilotDeferred):
    """A renewable budget is temporarily full; no manual allowance is needed."""
    def __init__(self, message, *, catalog_only=False):
        super().__init__(message)
        self.catalog_only = catalog_only
        self.retry_after_s = 300


def operating_limits(policy):
    """Validate the explicitly authorized replacement for historical pilot caps."""
    try:
        if (policy.get('spending_mode') != 'daily_operating' or
                policy.get('phase') != 'operating' or
                policy.get('scope') != 'eligible_inventory'):
            raise ValueError('invalid operating mode')
        budget = policy['operating_budget']
        authorized = datetime.fromisoformat(budget['authorized_at'])
        after_id = budget['after_request_id']
        daily = float(budget['credits_per_24h'])
        catalog = float(budget['catalog_credits_per_24h'])
        if (not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0 or
                isinstance(budget['credits_per_24h'], bool) or isinstance(budget['catalog_credits_per_24h'], bool) or
                authorized.tzinfo is None or authorized > datetime.now(timezone.utc) or
                not math.isfinite(daily) or daily <= 0 or
                not math.isfinite(catalog) or not 0 <= catalog < daily):
            raise ValueError('invalid operating budget')
        return max(authorized, datetime.now(timezone.utc)-timedelta(hours=24)).isoformat(), after_id, daily, catalog
    except (KeyError, TypeError, ValueError, OverflowError):
        raise PilotDeferred('GOAT operating budget configuration invalid; no paid request made') from None


class PacketOperations:
    def __init__(self, db):
        self.db = db
        db.conn.executescript(SCHEMA)
        if not has_job_column(db.conn):
            try:
                db.conn.execute('ALTER TABLE packet_usage ADD COLUMN job TEXT')
            except sqlite3.OperationalError:
                if not has_job_column(db.conn):
                    raise

    def pilot(self):
        return json.loads(self.db.kv_get(PILOT_KEY) or '{}')

    def allowed(self, codes):
        pilot = self.pilot()
        if pilot.get('scope') == 'eligible_inventory':
            return True  # stock/identity/size gates still run before market requests
        if pilot.get('phase') not in {'pilot', 'review'}:
            return True
        allowed = set(pilot.get('codes', []))
        return any(str(code).upper() in allowed for code in codes if code)

    def begin(self, endpoint, purpose, identity, cost):
        """Reserve every physical request atomically, including pending calls."""
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) or not math.isfinite(cost) or cost <= 0:
            raise PilotDeferred('Invalid Packet request cost; no paid request made')
        conn = self.db.conn
        conn.execute('BEGIN IMMEDIATE')
        try:
            live = shared.configured()
            if live and not shared.is_authority(conn):
                raise PilotDeferred("Packet requires the shared Railway ledger")
            pilot = self.pilot()
            if live and 'spending_mode' not in pilot:
                raise PilotDeferred("The shared Packet operating policy is missing")
            if pilot.get('phase') in {'pilot', 'review'}:
                if (pilot.get('phase') == 'review' or
                        (pilot.get('scope') != 'eligible_inventory' and utcnow() >= pilot['ends_at'])):
                    raise PilotDeferred('GOAT pilot completed; awaiting measured expansion review')
            # Only the explicitly authorized operating mode replaces pilot
            # caps. Ordinary expansion still retains its cumulative bound.
            if 'spending_mode' in pilot:
                cutoff, after_id, daily_limit, catalog_limit = operating_limits(pilot)
                if live:
                    cost = shared.request_cost(endpoint, cost)
                    now = datetime.now(timezone.utc)
                    account = shared.reserve(conn, endpoint, cost, daily_limit, catalog_limit, now)
                    if _JOB.get() == shared.ALIAS_PASS_JOB:
                        # Recheck under the reservation's writer lock, also on retries.
                        quota = shared.pass_capacity(conn, now, account, recent_balance(self.db))
                        if (endpoint != "/v1/alias/prices" or purpose != "refresh"
                                or quota["live_pending"] or cost > quota["pass_limit"]):
                            raise OperatingBudgetDeferred(
                                "Alias pass yielding to live checks", catalog_only=True)
                    used = account["credits_used"]
                    daily_limit = account["credits_per_24h"]
                else:
                    used = conn.execute('SELECT coalesce(sum(estimated_credits),0) FROM packet_usage '
                        'WHERE started_at>=? AND id>?', (cutoff, after_id)).fetchone()[0]
                if not live and used + cost > daily_limit:
                    raise OperatingBudgetDeferred('GOAT rolling daily budget full; resumes automatically as credits leave the 24h window')
                # Keep room for final bid checks during catch-up. Confirmations
                # already made in this window count towards the reserve.
                reserve = min(150, int(daily_limit * 0.025))
                background = purpose not in ('confirmation', 'fx')
                if reserve and background:
                    balance = recent_balance(self.db)
                    if (balance is not None and balance - cost < SOURCING_RESERVE
                            and _JOB.get() in SOURCING_JOBS):
                        raise OperatingBudgetDeferred(
                            'Low Packet balance is kept for live bid checks; sourcing paused', catalog_only=True)
                    if (balance is not None and balance - cost < reserve
                            and not allow_live_rotation(conn, balance, cost, endpoint, reserve)):
                        raise OperatingBudgetDeferred(
                            'Packet low-balance rotation full; preserving final bid checks', catalog_only=True)
                if background and used + cost > daily_limit - reserve:
                    confirmed = account["confirmed_credits"] if live else conn.execute(
                        "SELECT coalesce(sum(estimated_credits),0) FROM packet_usage "
                        "WHERE started_at>=? AND id>? AND purpose='confirmation'",
                        (cutoff, after_id)).fetchone()[0]
                    if used - confirmed + cost > daily_limit - reserve:
                        raise OperatingBudgetDeferred(
                            'GOAT background allowance used; preserving final bid checks',
                            catalog_only=True)
                if not live and endpoint == '/v1/alias/search':
                    catalog_used = conn.execute('SELECT coalesce(sum(estimated_credits),0) FROM packet_usage '
                        'WHERE started_at>=? AND id>? AND endpoint=?', (cutoff, after_id, endpoint)).fetchone()[0]
                    if catalog_used + cost > catalog_limit:
                        raise OperatingBudgetDeferred('GOAT daily catalog allocation full; known markets continue and discovery resumes automatically', catalog_only=True)
            elif (pilot.get('scope') == 'eligible_inventory'
                    or pilot.get('phase') in {'pilot', 'review', 'expanded', 'operating'}
                    or 'started_at' in pilot or 'credit_limit' in pilot):
                try:
                    limit = float(pilot['credit_limit'])
                    started = datetime.fromisoformat(pilot['started_at'])
                    if (not math.isfinite(limit) or limit <= 0 or started.tzinfo is None
                            or datetime.now(timezone.utc)-started >= timedelta(days=90)):
                        raise ValueError('invalid or retention-expired accounting window')
                except (KeyError, ValueError, TypeError):
                    raise PilotDeferred('GOAT spending bound needs review; no paid request made') from None
                used = conn.execute('SELECT coalesce(sum(estimated_credits),0) FROM packet_usage '
                    'WHERE started_at>=?', (pilot['started_at'],)).fetchone()[0]
                if used + cost > limit:
                    raise PilotDeferred('GOAT pilot credit allowance reached; remaining account credit preserved')
                # Catalog catch-up must not consume the funds reserved for
                # refreshing known markets. This optional sublimit shares the
                # original accounting window and counts pending physical calls.
                if endpoint == '/v1/alias/search' and 'discovery_credit_limit' in pilot:
                    try:
                        discovery_limit = float(pilot['discovery_credit_limit'])
                        if not math.isfinite(discovery_limit) or discovery_limit < 0:
                            raise ValueError('invalid discovery bound')
                    except (TypeError, ValueError):
                        raise PilotDeferred('GOAT catalog spending bound needs review') from None
                    discovery_used = conn.execute(
                        'SELECT coalesce(sum(estimated_credits),0) FROM packet_usage '
                        'WHERE started_at>=? AND endpoint=?',
                        (pilot['started_at'], '/v1/alias/search')).fetchone()[0]
                    if discovery_used + cost > discovery_limit:
                        raise PilotDeferred('GOAT catalog allowance reached; known-market credits preserved')
            cur = conn.execute('INSERT INTO packet_usage(started_at,endpoint,purpose,identity,estimated_credits,job) '
                'VALUES (?,?,?,?,?,?)', (utcnow(), endpoint[:120], purpose[:40],
                                         str(identity or '')[:200], cost, _JOB.get()))
            conn.commit()
            return cur.lastrowid
        except BaseException:
            conn.rollback()
            raise

    def finish(self, request_id, status, remaining=None, error_kind=None):
        try:
            remaining = float(remaining)
            if not math.isfinite(remaining) or remaining < 0:
                remaining = None
        except (TypeError, ValueError):
            remaining = None
        with self.db.conn:
            now = datetime.now(timezone.utc)
            # A timeout after transmission can be billable. Keep that credit
            # reserved even if a different attempt ultimately succeeds.
            uncertain = (shared.configured() and not status and error_kind not in
                         {"ConnectTimeout", "ConnectError", "PoolTimeout", "not_sent"})
            changed = self.db.conn.execute(
                "UPDATE packet_usage SET completed_at=?,status=?,remaining_credits=?,error_kind=?, "
                "estimated_credits=CASE WHEN ? THEN estimated_credits ELSE 0 END "
                "WHERE id=? AND completed_at IS NULL",
                (now.isoformat(), status, remaining, error_kind, 200 <= status < 300 or uncertain, request_id))
            if not changed.rowcount:
                # A JSON parse error is discovered after the HTTP response.
                if error_kind and status == 200:
                    self.db.conn.execute("UPDATE packet_usage SET error_kind=? WHERE id=? AND status=200",
                                         (error_kind, request_id))
                return
            if shared.configured():
                charged = self.db.conn.execute("SELECT estimated_credits FROM packet_usage WHERE id=?",
                                               (request_id,)).fetchone()[0]
                shared.settle_balance(self.db.conn, now, charged, remaining)
            if remaining is not None:
                self.db.conn.execute('INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)',
                    ('packet:remaining', json.dumps({'credits': remaining, 'observed_at': utcnow()})))
            # Long-term accounting is separate from the existing rolling budget reservations.
            self.db.conn.execute('DELETE FROM packet_usage WHERE started_at<?',
                ((datetime.now(timezone.utc) - timedelta(days=90)).isoformat(),))

    def reuse(self, purpose):
        with self.db.conn:
            self.db.conn.execute('INSERT INTO packet_reuse(day,purpose,count) VALUES (?,?,1) '
                'ON CONFLICT(day,purpose) DO UPDATE SET count=count+1', (utcnow()[:10], purpose))

    def acquire(self, identity, seconds=240):
        owner = uuid.uuid4().hex
        with self.db.conn:
            cur = self.db.conn.execute('INSERT INTO packet_leases VALUES (?,?,?) ON CONFLICT(identity) '
                'DO UPDATE SET owner=excluded.owner,expires_at=excluded.expires_at '
                'WHERE packet_leases.expires_at<=?', (identity, owner, time.time()+seconds, time.time()))
        return owner if cur.rowcount else None

    def release(self, identity, owner):
        with self.db.conn:
            self.db.conn.execute('DELETE FROM packet_leases WHERE identity=? AND owner=?', (identity, owner))


def has_job_column(conn):
    return any(r[1] == 'job' for r in conn.execute('PRAGMA table_info(packet_usage)'))


def efficiency(conn, since):
    """First profitable delivered Alias product/sizes and independently logged sales."""
    credits, products = conn.execute("""
        SELECT coalesce(sum(estimated_credits),0),
               count(DISTINCT CASE WHEN endpoint='/v1/alias/prices' AND status=200
                     AND error_kind IS NULL THEN identity END)
        FROM packet_usage WHERE started_at>=? AND completed_at IS NOT NULL""", (since,)).fetchone()
    try:
        finds = conn.execute("SELECT count(*) FROM packet_finds WHERE first_seen>=?", (since,)).fetchone()[0]
        sales, profit = conn.execute("""SELECT count(*), round(sum(payout_eur-paid_eur),2)
            FROM sales WHERE sold_at>=? AND lower(venue) IN ('alias','goat')
            AND paid_eur IS NOT NULL AND payout_eur IS NOT NULL""", (since,)).fetchone()
    except sqlite3.OperationalError:  # pre-migration dashboards
        return None
    return dict(completed_credits=credits, products_priced=products, new_pairs=finds,
                pairs_per_1000=round(finds*1000/credits, 2) if credits else None,
                sales=sales, realized_profit_eur=profit)


def credit_breakdown(conn, since):
    """Separate local charges from net balance movement between matching observations."""
    job = "coalesce(job,'Before tracking')" if has_job_column(conn) else "'Before tracking'"
    jobs = [dict(r) for r in conn.execute(f"""
        SELECT {job} AS worker, sum(estimated_credits) credits,
               sum(CASE WHEN error_kind IS NOT NULL THEN estimated_credits ELSE 0 END) unusable,
               count(DISTINCT CASE WHEN endpoint='/v1/alias/prices' AND status=200
                     AND error_kind IS NULL THEN identity END) products
        FROM packet_usage WHERE started_at>=? AND estimated_credits>0 AND completed_at IS NOT NULL
        GROUP BY 1 ORDER BY credits DESC""", (since,))]
    prices = [dict(r) for r in conn.execute("""
        SELECT coalesce(error_kind, 'validated') AS outcome, count(*) AS requests,
               count(DISTINCT identity) AS products
        FROM packet_usage WHERE started_at>=? AND completed_at IS NOT NULL
          AND endpoint='/v1/alias/prices' AND status=200 AND estimated_credits>0
        GROUP BY 1 ORDER BY requests DESC""", (since,))]
    result = {'by_worker': jobs, 'price_responses': prices,
              'unusable_credits': sum(r['unusable'] for r in jobs),
              'efficiency': efficiency(conn, since)}
    # Use completed calls here. A reservation, a top-up or an out-of-order header
    # should never be labelled as a verified external purchase.
    bounds = conn.execute("""
        SELECT min(id),max(id) FROM packet_usage WHERE started_at>=?
        AND remaining_credits IS NOT NULL AND completed_at IS NOT NULL""", (since,)).fetchone()
    if bounds[0] is not None and bounds[0] != bounds[1]:
        first, last = bounds
        start, end = conn.execute('SELECT remaining_credits FROM packet_usage WHERE id IN (?,?) ORDER BY id',
                                  (first, last)).fetchall()
        tracked = conn.execute('SELECT sum(estimated_credits) FROM packet_usage '
                               'WHERE id>? AND id<=? AND completed_at IS NOT NULL', (first,last)).fetchone()[0]
        result['balance_change'] = round(end[0] - start[0], 2)
        result['unreconciled_drop'] = round(start[0] - end[0] - tracked, 2)
    return result


def usage_summary(conn):
    """Read-only; safe for dashboards backed by an older database."""
    try:
        now = datetime.now(timezone.utc)
        since = (now-timedelta(hours=24)).isoformat()
        groups = [dict(r) for r in conn.execute('SELECT endpoint,purpose,count(*) requests, '
            'sum(estimated_credits) credits,sum(status=200 AND error_kind IS NULL) successful FROM packet_usage '
            'WHERE started_at>=? GROUP BY endpoint,purpose', (since,))]
        daily = [dict(r) for r in conn.execute('SELECT substr(started_at,1,10) day, '
            'sum(estimated_credits) credits,count(*) requests FROM packet_usage '
            'WHERE started_at>=? GROUP BY day ORDER BY day', ((now-timedelta(days=30)).isoformat(),))]
        def kv(key):
            row = conn.execute('SELECT v FROM kv WHERE k=?', (key,)).fetchone()
            return row[0] if row else None
        remaining = json.loads(kv('packet:remaining') or 'null')
        pilot = json.loads(kv(PILOT_KEY) or '{}')
        pilot_view = {k: v for k, v in pilot.items() if k not in {'codes', 'category_by_code', 'review'}}
        pilot_view['cohort_size'] = len(pilot.get('codes', []))
        if pilot.get('started_at'):
            pilot_view['credits_used'] = conn.execute('SELECT coalesce(sum(estimated_credits),0) '
                'FROM packet_usage WHERE started_at>=?', (pilot['started_at'],)).fetchone()[0]
            elapsed = max(0, (now-datetime.fromisoformat(pilot['started_at'])).total_seconds())
            pilot_view['elapsed_hours'] = round(elapsed/3600, 2)
        credits = sum(r['credits'] or 0 for r in groups)
        operating = None
        if 'spending_mode' in pilot:
            try:
                cutoff, after_id, limit, catalog_limit = operating_limits(pilot)
                used, catalog_used = conn.execute('SELECT coalesce(sum(estimated_credits),0), '
                    "coalesce(sum(CASE WHEN endpoint='/v1/alias/search' THEN estimated_credits ELSE 0 END),0) "
                    'FROM packet_usage WHERE started_at>=? AND id>?', (cutoff, after_id)).fetchone()
                operating = {'mode': 'daily_operating', 'credits_used': used, 'credits_per_24h': limit,
                    'catalog_credits_used': catalog_used, 'catalog_credits_per_24h': catalog_limit,
                    'window_start': cutoff, 'renews_automatically': True,
                    'historical_pilot_caps_enforced': False}
                if shared.configured():
                    operating.update(shared.window(conn, limit, catalog_limit, now))
                    operating["authority_verified"] = shared.is_authority(conn)
                    credits = operating["credits_used"]
            except PilotDeferred as error:
                operating = {'mode': 'invalid', 'error': str(error)}
        return {**credit_breakdown(conn, since), 'operating': operating, 'credits_24h': round(credits, 2),
            'monthly_at_24h_rate': round(credits*30, 2),
            'by_endpoint_and_purpose': groups, 'daily': daily, 'remaining': remaining,
            'pilot': pilot_view, 'provider_pause_until': kv('packet:provider_pause_until'),
            'last_error': kv('packet:last_error'),
            'runway': runway(remaining, daily, kv('packet:last_error'), now),
            'last_price_success_at': kv('packet:last_price_success_at'),
            'cache_reuses_today': sum(r[0] for r in conn.execute(
                'SELECT count FROM packet_reuse WHERE day=?', (now.isoformat()[:10],)))}
    except (sqlite3.Error, ValueError, TypeError):
        return {'accounting_available': False}
