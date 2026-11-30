"""Hosted pickup checks and the Google Sheet's narrowly scoped sync endpoint."""
from __future__ import annotations

import asyncio
import hmac
import logging
import math
import re
import time
from threading import Lock, Thread

from .config import Secrets
from .db import Database
from .ghost_inventory import load, refresh, save
from .ghost_pilot_market import snapshot
from .notify import DiscordNotifier

INTERVAL = 300
RELAY_PATH = "/api/ghost-inventory/sync"
SHEET_URL = "https://docs.google.com/spreadsheets/d/1K1hAq0B0ECjBYwKrbOaQPONRSJAcqVrKp_rMc4Vodx8"
PAIR_KEY = re.compile(r"(?:sportland|ballzy):[A-Za-z0-9-]{1,120}")
log = logging.getLogger(__name__)


class GhostWorker:
    def __init__(self, database, directory, scanner_marker, stopping):
        self.database = database
        self.directory = directory / "ghost-inventory"
        self.scanner_marker = scanner_marker
        self.stopping = stopping
        self.enabled = self.directory / "enabled"
        self.board = self.directory / "board.json"
        self.state = self.directory / "watch-state.json"
        self.controls = self.directory / "listings.json"
        self.sync_lock = Lock()

    def authorized(self, header):
        token_file = self.directory / "relay.token"
        try:
            token = token_file.read_bytes().strip()
        except OSError:
            return False
        return len(token) >= 32 and hmac.compare_digest(header.encode(), b"Bearer " + token)

    def sync(self, payload):
        if not isinstance(payload, dict) or set(payload) != {"listings"}:
            raise ValueError("Expected the manual listings from the tracker")
        rows = payload["listings"]
        if not isinstance(rows, list) or len(rows) > 3000:
            raise ValueError("Invalid number of manual listings")
        listings = []
        for row in rows:
            if not isinstance(row, list) or len(row) != 4:
                raise ValueError("Invalid manual listing")
            key, venue, ask, status = row
            if not isinstance(status, str) or status.strip().upper() != "LISTED":
                continue
            if (not isinstance(key, str) or not PAIR_KEY.fullmatch(key) or not isinstance(venue, str)
                    or venue.strip().lower() not in {"stockx", "alias"}):
                continue
            if (isinstance(ask, bool) or not isinstance(ask, (int, float, str))
                    or isinstance(ask, str) and len(ask) > 20
                    or isinstance(ask, float) and not math.isfinite(ask)):
                ask = None
            listings.append([key, venue, ask, "LISTED"])
        with self.sync_lock:
            save(self.controls, listings)
            return {"board": load(self.board, None), "enabled": self.enabled.exists()}

    async def deliver(self, state):
        pending = [event for event in state.get("changes", [])
                   if event["notify"] and not event["delivered"]]
        if not pending:
            return 0
        notifier = DiscordNotifier(Secrets())
        delivered = 0
        try:
            for event in pending:
                _, pair, sku, size, kind, detail = event["cells"]
                if await notifier.send(f"Ghost inventory · {kind}\n{pair} · {sku} · EU {size}\n{detail}\n{SHEET_URL}"):
                    event["delivered"] = True
                    save(self.state, state)
                    delivered += 1
        finally:
            await notifier.close()
        return delivered

    async def scan(self):
        previous = load(self.state, {})
        # Persist the latest approved market input so watched stock can still be
        # rechecked if the main scanner's SQLite cache has a temporary outage.
        market_path = self.directory / "market.json"
        try:
            market = await asyncio.to_thread(snapshot, self.database, previous.get("tracked", {}))
            save(market_path, market)
        except Exception as error:
            log.warning("Ghost inventory market cache unavailable (%s)", type(error).__name__)
            market = load(market_path, None)
            if market is None:
                raise

        retail_db = Database(self.database)
        try:
            state, report = await refresh(market, previous, load(self.controls, []), retail_db=retail_db)
        finally:
            retail_db.close()
        save(self.state, state)
        visible = {key: report[key] for key in ("at", "rows", "changes", "coverage")}
        save(self.board, visible)
        delivered = await self.deliver(state)
        print(f"Ghost inventory refreshed {report['at']} · {len(report['rows'])} opportunities · "
              f"{delivered} Discord alerts delivered", flush=True)

    def serve(self):
        next_check = 0.0
        while not self.stopping.wait(1):
            if not (self.scanner_marker.exists() and self.enabled.exists()):
                next_check = 0.0
                continue
            now = time.monotonic()
            if now < next_check:
                continue
            next_check = now + INTERVAL
            try:
                asyncio.run(self.scan())
            except Exception as error:
                log.error("Ghost inventory refresh failed (%s)", type(error).__name__)

    def start(self):
        Thread(target=self.serve, name="ghost-inventory", daemon=True).start()
