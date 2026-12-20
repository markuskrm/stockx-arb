"""Hosted pickup checks, Sheets sync and Discord delivery."""
from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
import time
from threading import Thread

import httpx

from .config import Secrets
from .db import Database
from .ghost_inventory import index_listings, load, refresh, save
from .ghost_pricing import Inputs
from .ghost_account import reconcile
from .ghost_shadow import watch_keys
from .models import utcnow
from .ghost_pilot_market import snapshot
from .ghost_sheets import SHEET_URL, Sheets
from .ghost_stocklist import sync_card
from .notify import DiscordNotifier

INTERVAL = 300
log = logging.getLogger(__name__)


class GhostWorker:
    def __init__(self, database, directory, scanner_marker, stopping):
        self.database = database
        self.directory = directory / "ghost-inventory"
        self.scanner_marker = scanner_marker
        self.stopping = stopping
        self.enabled = self.directory / "enabled"
        self.sheets_enabled = self.directory / "sheets-enabled"
        self.listings_enabled = self.directory / "sheets-listings-enabled"
        self.board = self.directory / "board.json"
        self.stocklist = self.directory / "discord-stocklist.json"
        self.state = self.directory / "watch-state.json"
        self.controls = self.directory / "listings.json"
        self.sheets = Sheets(self.directory / "sheets-oidc.pem")

    async def deliver(self, state, report=None):
        pending = [event for event in state.get("changes", [])
                   if event["notify"] and not event["delivered"]]
        if not pending and report is None:
            return 0
        destination = Secrets().ghost_destination()
        if destination is None:
            log.warning("Dedicated Discord destination missing, pickup alerts retained")
            return 0
        notifier = DiscordNotifier(destination)
        delivered = 0
        try:
            urgent = [e for e in pending if e["cells"][4] in ("STOCK LOST","PRICE RISK")]
            for event in urgent:
                _, pair, sku, size, kind, detail = event["cells"]
                if await notifier.send(f"Ghost inventory · {kind}\n{pair} · {sku} · EU {size}\n{detail}\n{SHEET_URL}"):
                    event["delivered"] = True
                    save(self.state, state)
                    delivered += 1
            if report is not None and await sync_card(notifier,self.stocklist,report):
                for event in pending:
                    if event not in urgent:
                        event["delivered"] = True
                save(self.state,state)
        finally:
            await notifier.close()
        return delivered

    async def scan(self):
        previous = load(self.state, {})
        sheet_layout = None
        if self.sheets_enabled.exists():
            try:
                sheet_layout = await asyncio.to_thread(self.sheets.layout)
                if self.listings_enabled.exists():
                    controls = await asyncio.to_thread(self.sheets.read_listings, sheet_layout[1])
                    save(self.controls, controls)
            except (httpx.HTTPError, OSError, ValueError, KeyError) as error:
                self.sheet_error("read", error)
        # Persist the latest approved market input so watched stock can still be
        # rechecked if the main scanner's SQLite cache has a temporary outage.
        market_path = self.directory / "market.json"
        controls = load(self.controls, [])
        watched = watch_keys(previous.get("shadow", {}), index_listings(controls), utcnow())
        watched.update(previous.get("tracked", {}))
        try:
            market = await asyncio.to_thread(snapshot, self.database, watched)
            save(market_path, market)
        except Exception as error:
            log.warning("Ghost inventory market cache unavailable (%s)", type(error).__name__)
            market = load(market_path, None)
            if market is None:
                raise

        try:
            inputs = Inputs.model_validate(load(self.directory / "evidence.json", {}))
        except (ValueError, OSError):
            log.warning("Invalid Ghost evidence file, ignoring optional inputs")
            inputs = Inputs()
        retail_db = Database.open_worker(self.database)
        try:
            if os.environ.get("ARB_HOSTED_PICKUP") == "1":
                from .sportland_pickup import enable
                enable(retail_db)
            market["account"] = await reconcile(retail_db, market.get("ghost", {}).get("stockx_read"))
            state, report = await refresh(market, previous, controls, inputs=inputs,
                                          retail_db=retail_db, pickup_budget=200)
        finally:
            retail_db.close()
        save(self.state, state)
        visible = {key: report[key] for key in ("at", "rows", "changes", "coverage", "stores", "listed", "shadow")}
        save(self.board, visible)
        delivered = await self.deliver(state, report)
        published = False
        if sheet_layout is not None:
            try:
                await asyncio.to_thread(self.sheets.publish, report, sheet_layout[0], sheet_layout[2])
                published = True
            except (httpx.HTTPError, OSError, ValueError, KeyError) as error:
                self.sheet_error("write", error)
        print(f"Ghost inventory refreshed {report['at']} · {len(report['rows'])} opportunities · "
              f"{delivered} Discord alerts delivered · Sheet {'synced' if published else 'pending'}", flush=True)

    @staticmethod
    def sheet_error(stage, error):
        if isinstance(error, httpx.HTTPStatusError):
            log.warning("Ghost inventory Sheets %s failed (%s HTTP %s)", stage,
                        error.request.url.host, error.response.status_code)
        else:
            log.warning("Ghost inventory Sheets %s failed (%s)", stage, type(error).__name__)

    async def scan_with_retry(self):
        # A deployment may briefly contend with startup writes. Do not lose
        # the entire pickup interval, or retry a permanent schema failure.
        for delay in (10, 30, None):
            try:
                await self.scan()
                return
            except sqlite3.OperationalError as error:
                code = getattr(error, "sqlite_errorcode", 0) or 0
                busy = ((code & 0xff) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
                        or str(error).lower() in ("database is locked", "database table is locked"))
                if not busy or delay is None:
                    raise
                log.warning("Pickup database busy, retrying in %ds", delay)
                await asyncio.sleep(delay)
                if self.stopping.is_set() or not (self.enabled.exists() and self.scanner_marker.exists()):
                    return

    def serve(self):
        # Contended retailer semaphores must stay on the same event loop across cycles.
        with asyncio.Runner() as runner:
            self._serve(runner)

    def _serve(self, runner):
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
                runner.run(self.scan_with_retry())
            except Exception as error:
                log.error("Ghost inventory refresh failed (%s)", getattr(error, "sqlite_errorname", type(error).__name__))

    def start(self):
        Thread(target=self.serve, name="ghost-inventory", daemon=True).start()
