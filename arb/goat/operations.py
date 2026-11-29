"""Durable Packet accounting, shared request leases and a bounded pilot."""
from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

PILOT_KEY = 'packet:pilot'
SCHEMA = """
CREATE TABLE IF NOT EXISTS packet_usage (
 id INTEGER PRIMARY KEY,started_at TEXT NOT NULL,completed_at TEXT,
 endpoint TEXT NOT NULL,purpose TEXT NOT NULL,identity TEXT,
 estimated_credits REAL NOT NULL,status INTEGER,remaining_credits REAL,error_kind TEXT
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


class PilotDeferred(RuntimeError):
    pass


class PacketOperations:
    def __init__(self, db):
        self.db = db
        db.conn.executescript(SCHEMA)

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
        """Pending requests count against the pilot so concurrent calls cannot overspend."""
        conn = self.db.conn
        conn.execute('BEGIN IMMEDIATE')
        try:
            pilot = self.pilot()
            if pilot.get('phase') in {'pilot', 'review'}:
                if (pilot.get('phase') == 'review' or
                        (pilot.get('scope') != 'eligible_inventory' and utcnow() >= pilot['ends_at'])):
                    raise PilotDeferred('GOAT pilot completed; awaiting measured expansion review')
            # Expanding coverage or completing the observation window must
            # never discard an explicitly established cumulative allowance.
            if (pilot.get('scope') == 'eligible_inventory'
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
            cur = conn.execute('INSERT INTO packet_usage(started_at,endpoint,purpose,identity,estimated_credits) '
                'VALUES (?,?,?,?,?)', (utcnow(), endpoint[:120], purpose[:40], str(identity or '')[:200], cost))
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
            self.db.conn.execute('UPDATE packet_usage SET completed_at=?,status=?,remaining_credits=?,error_kind=?, '
                'estimated_credits=CASE WHEN ? BETWEEN 200 AND 299 THEN estimated_credits ELSE 0 END WHERE id=?',
                (utcnow(), status, remaining, error_kind, status, request_id))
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


def usage_summary(conn):
    """Read-only; safe for dashboards backed by an older database."""
    try:
        now = datetime.now(timezone.utc)
        since = (now-timedelta(hours=24)).isoformat()
        groups = [dict(r) for r in conn.execute('SELECT endpoint,purpose,count(*) requests, '
            'sum(estimated_credits) credits,sum(status=200) successful FROM packet_usage '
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
        return {'credits_24h': round(credits, 2), 'monthly_at_24h_rate': round(credits*30, 2),
            'by_endpoint_and_purpose': groups, 'daily': daily, 'remaining': remaining,
            'pilot': pilot_view, 'provider_pause_until': kv('packet:provider_pause_until'),
            'last_error': kv('packet:last_error'),
            'last_price_success_at': kv('packet:last_price_success_at'),
            'cache_reuses_today': sum(r[0] for r in conn.execute(
                'SELECT count FROM packet_reuse WHERE day=?', (now.isoformat()[:10],)))}
    except (sqlite3.Error, ValueError, TypeError):
        return {'accounting_available': False}
