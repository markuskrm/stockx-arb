"""Authenticated, bounded maintenance jobs; no shell or arbitrary code execution."""
from __future__ import annotations
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import zipfile

JOB_ID = re.compile(r"^[a-zA-Z0-9_-]{8,64}$")
ACTIONS = frozenset({"backup", "verify_providers", "test_notification", "pause_reede"})


def stamp():
    return datetime.now(timezone.utc).isoformat()


class Maintenance:
    def __init__(self, runtime):
        self.runtime = runtime
        self.directory = runtime.directory / "maintenance"
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.lock = threading.Lock()
        self.active = None

    def _path(self, job_id):
        if not JOB_ID.fullmatch(job_id):
            raise ValueError("Invalid operation id")
        return self.directory / (job_id + ".json")

    def status(self, job_id):
        path = self._path(job_id)
        if not path.exists():
            raise ValueError("Unknown operation")
        result = json.loads(path.read_text(encoding="utf-8"))
        if result["status"] == "running" and self.active != job_id:
            result["status"] = "interrupted"
        return result

    def _save(self, result):
        path = self._path(result["id"])
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(result), encoding="utf-8")
        os.chmod(temporary, 0o600)
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                if attempt == 19:
                    raise
                time.sleep(0.02)

    def start(self, action, job_id, *, retry_backup=False):
        path = self._path(job_id)
        if action not in ACTIONS:
            raise ValueError("Unknown maintenance action")
        if not self.runtime.imported.exists() or self.runtime.importing:
            raise ValueError("Database must be imported first")
        def replay():
            if not path.exists():
                return None
            previous = self.status(job_id)
            if previous["action"] != action:
                raise ValueError("Operation id belongs to another action")
            if retry_backup and action == "backup" and previous["status"] in {"failed", "interrupted"}:
                return None
            return previous

        previous = replay()
        if previous is not None:
            return previous
        if not self.lock.acquire(blocking=False):
            raise ValueError("Another maintenance operation is running")
        handed_off = False
        try:
            previous = replay()
            if previous is not None:
                return previous
            result = {"id": job_id, "action": action, "status": "running", "started_at": stamp()}
            # Persist intent before any external action: replay never sends twice.
            self._save(result)
            self.active = job_id
            handed_off = True
            try:
                threading.Thread(target=self._run, args=(result,), daemon=True).start()
            except Exception:
                handed_off = False
                self.active = None
                raise
            return dict(result)
        finally:
            if not handed_off:
                self.lock.release()

    def _run(self, result):
        try:
            if result["action"] == "backup":
                result["result"] = self._backup(result["id"])
            elif result["action"] == "pause_reede":
                result["result"] = self._pause_reede()
            else:
                result["result"] = asyncio.run(
                    self._providers() if result["action"] == "verify_providers" else self._notification())
            result["status"] = "completed"
        except Exception as error:
            # Exception text can contain provider URLs, request headers or secrets.
            result["status"] = "failed"
            result["error_type"] = type(error).__name__
        finally:
            result["finished_at"] = stamp()
            try:
                self._save(result)
                print("MAINTENANCE " + json.dumps(result, separators=(",", ":")), flush=True)
            finally:
                self.active = None
                self.lock.release()

    def _backup(self, job_id):
        from . import recovery_storage
        from .live_verification import make_baseline
        db_path = self.runtime.cfg.db_file
        cfg_path = Path(os.environ.get("ARB_CONFIG_PATH", str(self.runtime.directory / "config.yaml")))
        env_path = Path(os.environ.get("ARB_ENV_FILE", str(self.runtime.directory / ".env")))
        if not cfg_path.is_file() or not env_path.is_file():
            raise ValueError("Recovery configuration missing")
        # Remove only local duplicates already verified in independent storage.
        # The remote recovery objects and operation manifests remain intact.
        for previous in self.directory.glob("*.json"):
            try:
                state = json.loads(previous.read_text(encoding="utf-8"))
                if state.get("result", {}).get("storage", {}).get("success"):
                    (self.directory / (state["id"] + ".zip")).unlink(missing_ok=True)
            except (OSError, ValueError, KeyError):
                continue
        # Use disposable container scratch when the persistent volume is tight.
        # A verified independent copy can be uploaded directly from scratch.
        needed = db_path.stat().st_size * 2 + 256 * 1024**2
        scratch = self.directory
        if shutil.disk_usage(scratch).free < needed:
            scratch = Path(tempfile.gettempdir())
        if shutil.disk_usage(scratch).free < needed:
            raise ValueError("Insufficient backup scratch space")
        destination = self.directory / (job_id + ".zip")
        deadline = time.monotonic() + 600
        def progress(*_):
            if time.monotonic() > deadline:
                raise TimeoutError("Backup deadline reached")
        with tempfile.TemporaryDirectory(prefix="stockx-backup-", dir=scratch) as work:
            work = Path(work)
            snapshot = work / "state.db"
            with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
                # Pin one WAL read snapshot while the scanner keeps writing.
                # Without this, incremental backup can restart after every commit.
                source.execute("BEGIN")
                source.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
                with closing(sqlite3.connect(snapshot)) as target:
                    source.backup(target, pages=512, progress=progress, sleep=0.02)
                    if target.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                        raise ValueError("Backup integrity failed")
                    baseline = make_baseline(target)
            archive = work / "archive.zip"
            with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as zipped:
                zipped.write(snapshot, "state.db")
                zipped.write(env_path, ".env")
                zipped.write(cfg_path, "config.yaml")
            digest = hashlib.sha256()
            with archive.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            result = {"sha256": digest.hexdigest(), "bytes": archive.stat().st_size,
                      "snapshot_at": stamp(), "baseline": baseline,
                      "contents": ["state.db", ".env", "config.yaml"]}
            independent = recovery_storage.configured()
            if shutil.disk_usage(self.directory).free >= result["bytes"] + 256 * 1024**2:
                incoming = destination.with_suffix(".incoming")
                try:
                    shutil.copyfile(archive, incoming)
                    os.chmod(incoming, 0o600)
                    os.replace(incoming, destination)
                finally:
                    incoming.unlink(missing_ok=True)
                archive = destination
            elif not independent:
                raise ValueError("Insufficient space for completed recovery archive")
            if independent:
                result["storage"] = recovery_storage.upload(archive, job_id, result)
            return result

    def backup_file(self, job_id):
        result = self.status(job_id)
        if result["action"] != "backup" or result["status"] != "completed":
            raise ValueError("Backup is not complete")
        return self.directory / (job_id + ".zip")

    async def _notification(self):
        from .cli import _build_notifier
        from .config import Secrets
        cfg = self.runtime.cfg
        if cfg.notifications.method == "console":
            raise ValueError("A real notification destination is required")
        notifier = _build_notifier(cfg, Secrets(), False)
        try:
            sent = await asyncio.wait_for(notifier.send(
                "TEST: Railway stockx-arb kontroll. See on kolimise testteavitus, mitte ostusoovitus."), 90)
            return {"provider_accepted": bool(sent), "method": cfg.notifications.method,
                    "checked_at": stamp(), "alert_history_modified": False}
        finally:
            await notifier.close()

    async def _providers(self):
        from .config import Secrets
        from .db import Database
        from .cli import _build_stockx
        from .live_verification import provider_probes
        cfg = self.runtime.cfg
        db = Database(cfg.db_file)
        client = None
        result = {}
        try:
            client, _, provider = _build_stockx(cfg, Secrets(), db)
            await asyncio.wait_for(client.tokens.get_access_token(force_refresh=True), 60)
            result["oauth_refresh"] = {"success": True, "checked_at": stamp()}
            row = db.conn.execute(
                "SELECT product_id FROM market_snapshots WHERE json_extract(data_json,'$.highest_bid')>0 "
                "ORDER BY fetched_at DESC LIMIT 1").fetchone()
            if not row:
                raise ValueError("No known StockX market sample")
            quotes = await asyncio.wait_for(provider.get_market_data(row[0]), 90)
            result["market_after_refresh"] = {
                "success": bool(quotes), "variants": len(quotes),
                "with_bid": sum(q.highest_bid is not None and q.highest_bid > 0 for q in quotes.values()),
                "checked_at": stamp()}
        except Exception as error:
            result["error_type"] = type(error).__name__
        finally:
            if client is not None:
                await client.close()
            db.close()
        # Normal budgets and shared pacing apply, including pilot restrictions.
        result["provider_reads"] = await asyncio.wait_for(provider_probes(cfg), 180)
        return result


    def health(self):
        completed = []
        failed = []
        for path in self.directory.glob("*.json"):
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                if record.get("action") != "backup":
                    continue
                if record.get("status") == "completed":
                    completed.append(record)
                elif record.get("status") == "failed":
                    failed.append(record)
            except (OSError, ValueError):
                continue
        last = max(completed, key=lambda r: r["finished_at"], default=None)
        verified_stock = []
        if self.runtime.cfg.db_file.exists():
            with closing(sqlite3.connect(self.runtime.cfg.db_file.as_uri()+"?mode=ro", uri=True)) as conn:
                verified_stock = [{"retailer": row[0], "last_success_at": row[1]} for row in conn.execute(
                    "SELECT retailer,max(stock_checked_at) FROM inventory_state "
                    "WHERE stock_error IS NULL AND stock_checked_at IS NOT NULL GROUP BY retailer")]
        from .recovery_storage import configured
        return {"runtime": self.runtime.status(),
                "verified_stock": verified_stock,
                "automatic_backups": os.environ.get("ARB_BACKUP_AUTOMATIC") == "1",
                "independent_storage": configured(),
                "last_backup": ({"id": last["id"], "finished_at": last["finished_at"],
                                 "storage_verified": bool(last["result"].get("storage", {}).get("success"))}
                                if last else None),
                "last_backup_failure": max((r["finished_at"] for r in failed), default=None),
                "volume_free_bytes": shutil.disk_usage(self.runtime.directory).free}

    def start_scheduler(self):
        if os.environ.get("ARB_BACKUP_AUTOMATIC") != "1":
            return
        def loop():
            while not self.runtime.stopping.wait(60):
                if not self.runtime.imported.exists() or self.runtime.importing:
                    continue
                job_id = "daily-" + datetime.now(timezone.utc).strftime("%Y%m%d")
                try:
                    self.start("backup", job_id, retry_backup=True)
                except ValueError:
                    continue  # Another bounded operation owns the lock; retry next minute.
                if self.runtime.stopping.wait(3540):
                    return
        threading.Thread(target=loop, daemon=True).start()

    def _pause_reede(self):
        """One approved configuration change; never delete retailer history."""
        import yaml
        from .config import AppConfig
        path = Path(os.environ.get("ARB_CONFIG_PATH", str(self.runtime.directory / "config.yaml")))
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "reede" not in raw.get("retailers", {}):
            raise ValueError("Reede is not configured")
        was_enabled = raw["retailers"]["reede"].get("enabled", True)
        raw["retailers"]["reede"]["enabled"] = False
        AppConfig.model_validate(raw)
        previous = self.runtime.directory / "config.before-reede-pause-20261127.yaml"
        if not previous.exists():
            shutil.copyfile(path, previous)
            os.chmod(previous, 0o600)
        incoming = path.with_suffix(".pause.tmp")
        try:
            incoming.write_text("# Reede paused with Markus approval, 2026-11-27.\n" +
                                yaml.safe_dump(raw, sort_keys=False, allow_unicode=True),
                                encoding="utf-8")
            os.chmod(incoming, 0o600)
            os.replace(incoming, path)
        finally:
            incoming.unlink(missing_ok=True)
        self.runtime.cfg.retailers["reede"].enabled = False
        with closing(sqlite3.connect(self.runtime.cfg.db_file.as_uri()+"?mode=ro", uri=True)) as conn:
            inventory = conn.execute("SELECT count(*) FROM inventory_state WHERE retailer='reede'").fetchone()[0]
            products = conn.execute("SELECT count(*) FROM retail_products WHERE retailer='reede'").fetchone()[0]
        return {"retailer": "reede", "enabled": False, "was_enabled": bool(was_enabled),
                "inventory_rows_retained": inventory, "product_rows_retained": products,
                "restart_required": True}
