"""One finite Alias-only pricing pass on the scanner's existing Railway volume.

Reconcile normal scanner observations first. Use only the shared, metered
price path for the rest. No searches, notifications, or execution signals.
"""
import asyncio
from collections import Counter
from contextlib import AsyncExitStack, closing
import csv
from datetime import datetime, timedelta
import io
import json
import math
import os
import re
import sqlite3
import threading
import time
import zlib

from arb.config import Secrets
from arb.db import Database
from arb.goat.budget import (ALIAS_PASS_JOB as JOB, PASS_PER_MINUTE as BATCH,
                             SWEEP_RELEASE as RELEASE, pass_capacity, window)
from arb.goat.client import PacketClient, validate_alias_prices
from arb.goat.market import GoatMarket, packet_snapshot_key, size_key
from arb.goat.operations import operating_limits, packet_job
from arb.matching import normalize_style_code
from arb.models import GoatProduct, GoatSizeQuote, utcnow
from arb.profit import alias_payout


STATE = "alias-repricing-a37231e8c344.json"
SINCE = "2026-12-15T21:40:19+00:00"
INTERVAL = 60
WORK_SECONDS = 48


class LiveTurn(Exception):
    """The live client has priority. No request was reserved."""


class IdleTurns:
    """Railway-only, nonblocking user of the scanner's Packet pacing file.

    A normal client holds its exclusive lock while waiting for the next turn.
    The background job never queues behind it or books a future turn.
    """
    def __init__(self, throttle):
        self.path = throttle.path
        self.interval = throttle.interval_s

    def idle(self, *, take=False):
        import fcntl
        with open(self.path, "a+b") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            f.seek(0)
            raw = f.read(64)
            try:
                last = float(raw or b"0")
            except ValueError:
                return False
            now = time.time()
            # Allow the live scanner a head start even when the file is free.
            if not math.isfinite(last) or now - last < self.interval + .15:
                return False
            if take:
                f.seek(0)
                f.truncate()
                f.write(f"{now:.6f}".encode())
                f.flush()
            return True

    async def wait_turn(self):
        # Called for every physical attempt including transport retries.
        if not self.idle(take=True):
            raise LiveTurn()


def checksum(value):
    return f"{zlib.crc32(value.encode('utf-8')):08x}"


def cohort(environ):
    packed = ",".join(environ[f"ARB_ALIAS_PASS_{n}"] for n in range(1, 9))
    if checksum(packed) != "02374d24":
        raise ValueError("Incomplete Alias pricing list")
    result = {}
    for value in packed.split(","):
        if not re.fullmatch(r"[0-9]+:[A-Z0-9]+:[a-f0-9]{8}:[01]", value):
            raise ValueError("Invalid listing")
        pid, sku, fingerprint, direct = value.split(":")
        if pid in result:
            raise ValueError("Duplicate listing")
        result[pid] = (sku, fingerprint, direct == "1")
    if len(result) != 1351:
        raise ValueError("Invalid cohort size")
    return result


class PriceMarket(GoatMarket):
    """The normal scanner alone refreshes currency rates."""
    async def usd_to_eur(self):
        rate, fresh = self._cached_fx()
        return rate if fresh else None


def room(conn, now):
    """Leave the full confirmation reserve intact, in addition to independent usage."""
    def value(key):
        row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row[0] if row else None

    policy = json.loads(value("packet:pilot") or "{}")
    _, _, daily, catalog = operating_limits(policy)
    account = window(conn, daily, catalog, now)
    daily = account["credits_per_24h"]
    pending = account["pending_credits"]
    reserve = min(150, int(daily * .025))
    balance = json.loads(value("packet:remaining") or "{}")
    observed = datetime.fromisoformat(balance["observed_at"]) if balance else None
    current = bool(observed and timedelta(0) <= now - observed < timedelta(hours=1))
    remaining = float(balance["credits"]) if current else 0
    if not math.isfinite(remaining) or remaining < 0:
        raise ValueError("Invalid balance or usage")
    pause = value("packet:provider_pause_until")
    cap = min(account["credits_available"], remaining - pending) - reserve
    paused = bool(pause and datetime.fromisoformat(pause) > now)
    quota = pass_capacity(conn, now, account, remaining)
    if paused or now < RELEASE:
        quota["pass_limit"] = 0
    return dict(**quota, used=account["credits_used"], daily=daily, tracked=account["tracked_credits"],
                external=account["sweep_hold"], balance_hold=account["balance_hold"],
                reserve=reserve, remaining=remaining if current else None, paused=paused,
                available=0 if paused or now < RELEASE else max(0, math.floor(cap)))


def products(conn, ids):
    """Only unambiguous exact listings. Never search the catalog."""
    result = {}
    seen = {}
    for raw, in conn.execute("SELECT product_json FROM goat_products WHERE found=1"):
        try:
            p = GoatProduct.model_validate_json(raw)
        except (ValueError, TypeError):
            continue
        if not p.sku or not p.slug:
            continue
        k = normalize_style_code(p.sku)
        seen.setdefault(k, set()).add((p.product_id, p.slug))
        if p.product_id in ids:
            result[p.product_id] = p
    return {i: p for i, p in result.items() if len(seen[normalize_style_code(p.sku)]) == 1}


def identity(p):
    return [normalize_style_code(p.sku), p.slug, p.gender or ""]


def book(conn, cfg, p, now):
    """A missing response is never an empty bid book, including for non-adult sizes."""
    r = conn.execute("SELECT fetched_at,quotes_json,raw_json FROM goat_snapshots "
                     "WHERE goat_product_id=?", (packet_snapshot_key(p.product_id),)).fetchone()
    if not r:
        return None
    try:
        stamp = datetime.fromisoformat(r[0])
        if stamp > now or not stamp.tzinfo:
            return None
        raw = validate_alias_prices(json.loads(r[2]), p.slug)["availability"]
        observed = stamp
        prices = {size_key(str(row["variant"]["size"])): int(row.get("highest_offer_cents") or 0)
                  for row in raw if int(row.get("highest_offer_cents") or 0) > 0}
        quotes = [GoatSizeQuote.model_validate(x) for x in json.loads(r[1])]
        bids = {}
        for q in quotes:
            cents = prices.pop(size_key(q.size), None)
            if (not q.validated_sell_now_source or q.product_slug != p.slug
                    or not cents or q.offer_usd != cents / 100 or not q.response_date
                    or not timedelta(seconds=-60) <= observed - q.fetched_at <= timedelta(minutes=5)
                    or not timedelta(seconds=-60) <= q.fetched_at - q.response_date <= timedelta(minutes=5)):
                return None
            stamp = min(stamp, q.fetched_at, q.response_date)
            payout = alias_payout(q.highest_offer, cfg.alias, q.usd_to_eur)
            bids[q.size] = [q.offer_usd, round(payout, 2)]
        if prices:
            return None
        return dict(at=stamp.isoformat(), bids=bids, sizes=len(raw))
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError, OverflowError):
        return None


def cooldown(value):
    if not value:
        return {}
    state = json.loads(value)
    # Match the installed client's exception for legacy placeholder failures.
    if state.get("reason") == "invalid_market" and "validation_error" not in state:
        return {}
    return state


def inspect_cache(conn, cfg, ids, since, job, memo):
    now = utcnow()
    books = {}
    charges = {r[0]: r[1:] for r in conn.execute("""
        SELECT identity,sum(estimated_credits),count(*),max(started_at) FROM packet_usage
        WHERE job=? AND endpoint='/v1/alias/prices' AND started_at>=? GROUP BY identity""",
        (job, since))}
    for pid, p in products(conn, set(ids)).items():
        state = conn.execute("SELECT v FROM kv WHERE k=?", (PacketClient._unknown_price_key(p.slug),)).fetchone()
        retry = cooldown(state[0] if state else None)
        # Revalidate only when the scanner replaces this snapshot. Reading
        # the full raw availability JSON for every idle tick is expensive.
        fetched = conn.execute("SELECT fetched_at FROM goat_snapshots WHERE goat_product_id=?",
                               (packet_snapshot_key(pid),)).fetchone()
        version = (p.slug, fetched[0] if fetched else None)
        if pid not in memo or memo[pid][0] != version:
            memo[pid] = version, book(conn, cfg, p, now) if fetched else None
        books[pid] = dict(identity=identity(p), book=memo[pid][1],
                          retry=retry.get("retry_at"), reason=retry.get("reason"),
                          usage=charges.get(p.slug, (0, 0, None)))
    return dict(at=now.isoformat(), books=books, budget=room(conn, now),
                empty_minutes=cfg.goat.refresh_minutes_nobid,
                charged=conn.execute("SELECT coalesce(sum(estimated_credits),0) FROM packet_usage "
                                     "WHERE job=? AND started_at>=?", (job, since)).fetchone()[0])


def eligible(conn, cfg, gp, since, now, job):
    if conn.execute("SELECT 1 FROM packet_leases WHERE identity=? AND expires_at>?",
                    (packet_snapshot_key(gp.product_id), time.time())).fetchone():
        return False
    cached = book(conn, cfg, gp, now)
    if cached:
        stamp = datetime.fromisoformat(cached["at"])
        if stamp >= since or now - stamp < timedelta(minutes=1):
            return False
        if not cached["bids"] and now - stamp < timedelta(minutes=cfg.goat.refresh_minutes_nobid):
            return False
    # Covers a restart between a billed response and local checkpointing.
    prior = conn.execute("""SELECT 1 FROM packet_usage WHERE job=? AND identity=?
        AND started_at>=? AND estimated_credits>0 LIMIT 1""", (job, gp.slug, since.isoformat())).fetchone()
    if prior:
        return False
    r = conn.execute("SELECT v FROM kv WHERE k=?", (PacketClient._unknown_price_key(gp.slug),)).fetchone()
    retry = cooldown(r[0] if r else None).get("retry_at")
    return not retry or datetime.fromisoformat(retry) <= now


async def fill(db, cfg, goat, wanted, since, job, stop=None):
    """Use spare turns, rechecking live activity and budget before each read."""
    deadline = time.monotonic() + WORK_SECONDS
    found = products(db.conn, set(wanted))
    throttle = goat.client._throttle
    attempts = 0
    for pid, expected in wanted.items():
        gp = found.get(pid)
        if not gp or identity(gp) != expected or not goat.operations.allowed([gp.sku]):
            continue
        while True:
            if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                return attempts
            if not goat.active or not goat._cached_fx()[1]:
                return attempts
            # Poll outside the DB transaction and before acquiring a product lease.
            if isinstance(throttle, IdleTurns) and not throttle.idle():
                await asyncio.sleep(.35)
                continue
            quota = room(db.conn, utcnow())
            if not quota["pass_limit"]:
                return attempts
            if quota["live_pending"]:
                await asyncio.sleep(.5)
                continue
            if not eligible(db.conn, cfg, gp, since, utcnow(), job):
                break
            try:
                await goat.quotes(gp, 1)
            except LiveTurn:
                # The scanner got the slot between the probe and the send.
                # quotes() has released the product lease in its finally block.
                await asyncio.sleep(.35)
                continue
            attempts += 1
            if not goat.active or (goat.last_error and not db.kv_get(PacketClient._unknown_price_key(gp.slug))):
                return attempts
            break
    return attempts


def reconcile(listings, info, previous):
    """Keep the latest validated post-request result, including empty books."""
    now = datetime.fromisoformat(info["at"])
    since = datetime.fromisoformat(SINCE)
    if now < since:
        raise ValueError("Invalid clock")
    rows = {}
    due = []
    for pid, (sku, fingerprint, direct) in listings.items():
        entry = info["books"].get(pid, {})
        key = entry.get("identity")
        exact = bool(key and key[0] == sku and checksum("|".join(key[1:])) == fingerprint)
        cached = entry.get("book") if exact else None
        stamp = datetime.fromisoformat(cached["at"]) if cached else None
        old = previous.get(pid, {})
        result = old.get("quote")
        if stamp and since <= stamp <= now and (
                not result or stamp > datetime.fromisoformat(result["at"])):
            result = cached
        paid, attempts, _ = entry.get("usage", (0, 0, None))
        retry = datetime.fromisoformat(entry["retry"]) if entry.get("retry") else None
        gender = key[2] if exact else old.get("gender", "")
        if result:
            status = "bid" if result["bids"] else "no_bid"
        elif not exact:
            status = "identity_review"
        elif paid:
            status = "unusable_response"
        elif attempts >= 3:
            status = "transport_review"
        elif retry and retry > now:
            status = "cooldown"
        elif stamp and not cached["bids"] and now - stamp < timedelta(minutes=info["empty_minutes"]):
            status = "empty_book_wait"
            retry = stamp + timedelta(minutes=info["empty_minutes"])
        else:
            status = "ready"
            priority = (not direct, not bool(cached and cached["bids"]),
                        gender in ("youth", "infant"), cached["at"] if cached else "", pid)
            due.append((priority, pid, key))
        rows[pid] = dict(sku=sku, gender=gender, status=status, quote=result,
                         retry_at=retry.isoformat() if retry and status in
                         {"cooldown", "empty_book_wait"} else None)
    counts = Counter(row["status"] for row in rows.values())
    checked = counts["bid"] + counts["no_bid"]
    pending = counts["ready"] + counts["cooldown"] + counts["empty_book_wait"]
    budget = info["budget"]
    summary = dict(as_of=info["at"], since=SINCE, total=len(rows), checked=checked,
                   with_bids=counts["bid"], no_bids=counts["no_bid"], pending=pending,
                   review=len(rows) - checked - pending, counts=dict(counts),
                   job_credits=info["charged"], budget=budget,
                   refresh_seconds=INTERVAL, max_pass_requests_per_minute=BATCH,
                   paid_not_before=RELEASE.isoformat() if now < RELEASE else None)
    limit = min(BATCH, budget["available"], budget["pass_limit"])
    batch = {pid: key for _, pid, key in sorted(due)[:limit]}
    return {"summary": summary, "rows": rows}, batch


def read_state(directory):
    path = directory / STATE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def checkpoint(directory, state):
    path = directory / STATE
    tmp = path.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as output:
        json.dump(state, output, separators=(",", ":"), allow_nan=False)
        output.flush()
        os.fsync(output.fileno())
    os.replace(tmp, path)


def sync(conn, cfg, directory, listings, previous, memo):
    with conn:
        conn.execute("BEGIN")
        info = inspect_cache(conn, cfg, listings, SINCE, JOB, memo)
    state, batch = reconcile(listings, info, previous)
    checkpoint(directory, state)
    return state, batch


async def cycle(cfg, directory, stop, listings, conn, get_market, memo):
    old = read_state(directory)
    if old and set(old["rows"]) != set(listings):
        raise ValueError("Inconsistent checkpoint")
    if old and old["summary"]["pending"] == 0:
        return True
    state, batch = sync(conn, cfg, directory, listings, old.get("rows", {}), memo)
    if batch and utcnow() >= RELEASE and not stop.is_set():
        market = get_market()
        before = time.monotonic()
        attempts = await packet_job(JOB)(fill)(
            market.db, cfg, market, batch, datetime.fromisoformat(SINCE), JOB, stop)
        if attempts or time.monotonic() - before > 10:
            state, _ = sync(conn, cfg, directory, listings, state["rows"], memo)
    summary = state["summary"]
    prior = old.get("summary", {})
    activity = dict(summary, cycle_credits=summary["job_credits"] - prior.get("job_credits", 0),
                    cycle_checked=summary["checked"] - prior.get("checked", 0))
    print("Alias repricing " + json.dumps(activity, separators=(",", ":")), flush=True)
    return summary["pending"] == 0


async def run(cfg, directory, stop):
    listings = cohort(os.environ)
    if (not cfg.goat.enabled or not cfg.alias.enabled or cfg.execution_country != "EE"
            or cfg.db_file.resolve().parent != directory.resolve() or not cfg.db_file.is_file()):
        raise RuntimeError("Shared Alias pricing unavailable")
    if read_state(directory).get("summary", {}).get("pending") == 0:
        return
    async with AsyncExitStack() as stack:
        # The waiting path is entirely read-only on the scanner database.
        uri = cfg.db_file.resolve().as_uri() + "?mode=ro"
        conn = stack.enter_context(closing(sqlite3.connect(uri, uri=True, timeout=30)))
        conn.execute("PRAGMA query_only=ON")
        market = None
        memo = {}

        def get_market():
            nonlocal market
            if market is None:
                secrets = Secrets()
                if not secrets.packet_configured:
                    raise RuntimeError("Missing pricing client")
                db = stack.enter_context(closing(Database(cfg.db_file)))
                db.conn.execute("PRAGMA busy_timeout=30000")
                client = PacketClient(secrets.packet_api_key, db, cfg.goat)
                client._throttle = IdleTurns(client._throttle)
                market = PriceMarket(client, db, cfg.goat)
                stack.push_async_callback(market.close)
            return market

        while not stop.is_set():
            started = time.monotonic()
            if await cycle(cfg, directory, stop, listings, conn, get_market, memo):
                return
            delay = max(5, INTERVAL - (time.monotonic() - started))
            if await asyncio.to_thread(stop.wait, delay):
                return


def start(cfg, directory, stop):
    def worker():
        # One holder per Railway volume, automatically released on shutdown.
        # Price operations still acquire the scanner's normal per-product leases.
        import fcntl
        while not stop.is_set():
            try:
                with (directory / (STATE + ".lock")).open("a") as lock:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    asyncio.run(run(cfg, directory, stop))
                return
            except Exception as exc:
                reason = getattr(exc, "sqlite_errorname", type(exc).__name__)
                print("Alias repricing deferred: " + reason, flush=True)
                stop.wait(INTERVAL)

    threading.Thread(target=worker, name="alias-repricing", daemon=True).start()


def report(directory, as_csv):
    """Read an atomic snapshot behind the existing dashboard authentication."""
    state = read_state(directory)
    if not as_csv:
        summary = state.get("summary", {"state": "not_started"})
        return json.dumps(summary, indent=2).encode(), "application/json"
    stream = io.StringIO(newline="")
    writer = csv.writer(stream)
    writer.writerow(["product_id", "style_code", "gender", "status", "observed_utc",
                     "alias_us_size", "bid_usd", "estimated_payout_eur", "retry_utc"])
    for pid, row in state.get("rows", {}).items():
        quote = row["quote"] or {}
        bids = quote.get("bids") or {"": ("", "")}
        for size, (price, payout) in bids.items():
            writer.writerow([pid, row["sku"], row["gender"], row["status"], quote.get("at"),
                             size, price, payout, row["retry_at"]])
    return stream.getvalue().encode("utf-8-sig"), "text/csv; charset=utf-8"
