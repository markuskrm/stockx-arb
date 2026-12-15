"""Maintenance export consistency, private routes, bounded actions and replay safety."""
import asyncio
from contextlib import closing
import hashlib
import json
import sqlite3
import time
import zipfile
import pytest

from arb.db import Database
from arb.inventory_store import InventoryStore
from arb.goat.operations import PacketOperations
from arb.live_verification import audit_baseline
from test_railway_runtime import runtime, server_for, request


def seeded(runtime, monkeypatch):
    db = Database(runtime.cfg.db_file)
    InventoryStore(db)
    PacketOperations(db)
    db.conn.execute("INSERT INTO opportunities(key,first_alerted) VALUES (?,?)",
                    ("existing-alert", "2026-11-27T18:00:00+00:00"))
    db.conn.commit()
    db.close()
    runtime.imported.write_text("{}")
    env = runtime.directory / ".env"
    env.write_text("PACKET_API_KEY=private-test-secret")
    config = runtime.directory / "config.yaml"
    config.write_text("{}")
    monkeypatch.setenv("ARB_ENV_FILE", str(env))
    monkeypatch.setenv("ARB_CONFIG_PATH", str(config))


def finished(ops, job_id):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        result = ops.status(job_id)
        if result["status"] not in {"running", "interrupted"}:
            return result
        time.sleep(0.01)
    pytest.fail("Maintenance did not complete")


def test_export_is_consistent_and_restore_preserves_alerts(runtime, monkeypatch, tmp_path):
    seeded(runtime, monkeypatch)
    result = runtime.maintenance._backup("export-test-001")
    path = runtime.maintenance.directory / "export-test-001.zip"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == result["sha256"]
    assert "private-test-secret" not in json.dumps(result)
    restore = tmp_path / "isolated"
    restore.mkdir()
    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {"state.db", ".env", "config.yaml"}
        assert b"private-test-secret" not in archive.read(".env")
        assert b"PACKET_API_KEY" not in archive.read(".env")
        archive.extract("state.db", restore)
    with closing(sqlite3.connect(restore / "state.db")) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT key FROM opportunities").fetchone()[0] == "existing-alert"
        audit = audit_baseline(conn, result["baseline"])
        assert all(r["preserved"] for r in audit.values() if "preserved" in r)


def test_private_routes_and_explicit_intent_are_required(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    calls = []
    monkeypatch.setattr(runtime.maintenance, "start",
                        lambda action, job: calls.append((action, job)) or {"status": "running"})
    with server_for(runtime, monkeypatch) as server:
        assert request(server, "POST", "/api/ops/test_notification", auth=False)[0] == 401
        assert request(server, "POST", "/api/ops/test_notification")[0] == 400
        assert request(server, "POST", "/api/ops/test_notification",
                       **{"X-Arb-Operation": "confirmed", "Idempotency-Key": "test-id-001"},
                       Origin="https://other.test")[0] == 403
        assert not calls
        status, body = request(server, "POST", "/api/ops/test_notification",
                               **{"X-Arb-Operation": "confirmed", "Idempotency-Key": "test-id-001"})
        assert status == 200 and json.loads(body)["status"] == "running"
        assert calls == [("test_notification", "test-id-001")]
        for path in ("/api/ops/status?id=test-id-001", "/api/ops/backup?id=test-id-001"):
            assert request(server, "GET", path, auth=False)[0] == 401


def test_replay_never_resends_and_does_not_write_alert_history(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    sends = []
    async def notify():
        sends.append(True)
        return {"provider_accepted": True}
    monkeypatch.setattr(runtime.maintenance, "_notification", notify)
    runtime.maintenance.start("test_notification", "notification-001")
    first = finished(runtime.maintenance, "notification-001")
    assert first["status"] == "completed"
    runtime.maintenance.start("test_notification", "notification-001")
    assert len(sends) == 1
    with closing(sqlite3.connect(runtime.cfg.db_file)) as conn:
        assert conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 1
    with pytest.raises(ValueError):
        runtime.maintenance.start("backup", "notification-001")
    with pytest.raises(ValueError):
        runtime.maintenance.start("arbitrary_command", "command-001")
    with pytest.raises(ValueError):
        runtime.maintenance.start("backup", "../escape")


def test_exception_text_never_leaks_secrets(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    def fail(_):
        raise RuntimeError("private-test-secret")
    monkeypatch.setattr(runtime.maintenance, "_backup", fail)
    runtime.maintenance.start("backup", "failed-export-001")
    result = finished(runtime.maintenance, "failed-export-001")
    assert result["status"] == "failed" and result["error_type"] == "RuntimeError"
    assert "private-test-secret" not in json.dumps(result)


def test_backup_range_is_exact_and_cannot_traverse(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    ops = runtime.maintenance
    (ops.directory / "backup-range-001.zip").write_bytes(bytes(range(100)))
    ops._save({"id": "backup-range-001", "action": "backup", "status": "completed"})
    with server_for(runtime, monkeypatch) as server:
        status, data = request(server, "GET", "/api/ops/backup?id=backup-range-001", Range="bytes=10-19")
        assert status == 206 and data == bytes(range(10, 20))
        assert request(server, "GET", "/api/ops/backup?id=backup-range-001", Range="bytes=999-")[0] == 400
        assert request(server, "GET", "/api/ops/backup?id=../escape")[0] == 400


def test_interrupted_notification_is_not_automatically_retried(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    ops = runtime.maintenance
    ops._save({"id": "interrupted-001", "action": "test_notification", "status": "running"})
    sends = []
    monkeypatch.setattr(ops, "_notification", lambda: sends.append(True))
    assert ops.start("test_notification", "interrupted-001")["status"] == "interrupted"
    assert not sends



def test_monitor_token_is_read_only_and_cannot_export_secrets_or_send(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    monkeypatch.setenv("ARB_MONITOR_TOKEN", "private-monitor-only-token")
    with server_for(runtime, monkeypatch) as server:
        headers = {"Authorization": "Bearer private-monitor-only-token"}
        assert request(server, "GET", "/api/ops/health", auth=False, **headers)[0] == 200
        assert request(server, "GET", "/api/ops/backup?id=backup-range-001", auth=False, **headers)[0] == 401
        assert request(server, "POST", "/api/ops/test_notification", auth=False,
                       **headers, **{"X-Arb-Operation": "confirmed", "Idempotency-Key": "not-allowed-001"})[0] == 401
        assert request(server, "GET", "/api/ops/health", auth=False,
                       Authorization="Bearer wrong")[0] == 401


def test_approved_reede_pause_changes_only_configuration_and_retains_inventory(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    import yaml
    from arb.config import AppConfig
    raw = {"retailers": {"reede": {"enabled": True}, "ballzy": {"enabled": True}},
           "stockx": {"daily_request_budget": 12345}}
    runtime.cfg = AppConfig.model_validate(raw)
    path = runtime.directory/"config.yaml"
    path.write_text(yaml.safe_dump(raw))
    db = Database(runtime.cfg.db_file)
    db.conn.execute("INSERT INTO inventory_state(retailer,url,product_key) VALUES (?,?,?)",
                    ("reede","https://reede.ee/example","CODE"))
    db.conn.commit()
    db.close()
    result = runtime.maintenance._pause_reede()
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert not after["retailers"]["reede"]["enabled"]
    assert after["retailers"]["ballzy"]["enabled"]
    assert after["stockx"]["daily_request_budget"] == 12345
    assert result["inventory_rows_retained"] == 1 and result["restart_required"]
    with closing(sqlite3.connect(runtime.cfg.db_file)) as conn:
        assert conn.execute("SELECT count(*) FROM opportunities").fetchone()[0] == 1


def test_live_writes_do_not_restart_or_change_the_recovery_snapshot(runtime, monkeypatch, tmp_path):
    seeded(runtime, monkeypatch)
    import arb.maintenance as maintenance
    original_connect = sqlite3.connect
    with closing(original_connect(runtime.cfg.db_file)) as conn:
        conn.execute("CREATE TABLE backup_padding(data BLOB)")
        conn.execute("INSERT INTO backup_padding VALUES (zeroblob(6291456))")
        conn.commit()
    writes = []
    class SnapshotConnection(sqlite3.Connection):
        def backup(self, target, **kwargs):
            callback = kwargs["progress"]
            def progress(status, remaining, total):
                if remaining and not writes:
                    with closing(original_connect(runtime.cfg.db_file)) as writer:
                        writer.execute("UPDATE opportunities SET key='changed-during-export'")
                        writer.commit()
                    writes.append(True)
                callback(status, remaining, total)
            return super().backup(target, **{**kwargs, "progress": progress})
    def connect(*args, **kwargs):
        if args and "?mode=ro" in str(args[0]):
            kwargs["factory"] = SnapshotConnection
        return original_connect(*args, **kwargs)
    monkeypatch.setattr(maintenance.sqlite3, "connect", connect)
    runtime.maintenance._backup("concurrent-export-001")
    assert writes
    with zipfile.ZipFile(runtime.maintenance.directory/"concurrent-export-001.zip") as archive:
        archive.extract("state.db", tmp_path/"restore-concurrent")
    with closing(original_connect(tmp_path/"restore-concurrent"/"state.db")) as conn:
        assert conn.execute("SELECT key FROM opportunities").fetchone()[0] == "existing-alert"
    with closing(original_connect(runtime.cfg.db_file)) as conn:
        assert conn.execute("SELECT key FROM opportunities").fetchone()[0] == "changed-during-export"


def test_backup_uploads_verified_scratch_archive_when_volume_is_tight(runtime, monkeypatch, tmp_path):
    from types import SimpleNamespace
    from arb import maintenance, recovery_storage
    seeded(runtime, monkeypatch)
    ops = runtime.maintenance
    scratch = tmp_path / "ephemeral-scratch"
    scratch.mkdir()
    monkeypatch.setattr(maintenance.tempfile, "gettempdir", lambda: str(scratch))
    monkeypatch.setattr(maintenance.shutil, "disk_usage", lambda path: SimpleNamespace(
        free=256 * 1024**2 if path == ops.directory else 10 * 1024**3))
    monkeypatch.setattr(recovery_storage, "configured", lambda: True)
    uploaded = []

    def upload(path, job_id, manifest):
        assert path.is_relative_to(scratch)
        assert hashlib.sha256(path.read_bytes()).hexdigest() == manifest["sha256"]
        with zipfile.ZipFile(path) as archive:
            assert archive.testzip() is None
        uploaded.append(path)
        return {"success": True}

    monkeypatch.setattr(recovery_storage, "upload", upload)
    result = ops._backup("daily-20261209")
    assert result["storage"]["success"]
    assert uploaded and not uploaded[0].exists()
    assert not (ops.directory / "daily-20261209.zip").exists()


def test_automatic_backup_retries_failed_daily_job_once_per_start(runtime, monkeypatch):
    seeded(runtime, monkeypatch)
    ops = runtime.maintenance
    job = "daily-20261209"
    attempts = []

    def backup(job_id):
        attempts.append(job_id)
        if len(attempts) == 1:
            raise OSError("Temporary storage problem")
        return {"storage": {"success": True}}

    monkeypatch.setattr(ops, "_backup", backup)
    ops.start("backup", job, retry_backup=True)
    assert finished(ops, job)["status"] == "failed"
    assert ops.start("backup", job)["status"] == "failed"
    with ops.lock:
        pass
    ops.start("backup", job, retry_backup=True)
    assert finished(ops, job)["status"] == "completed"
    assert ops.start("backup", job, retry_backup=True)["status"] == "completed"
    assert attempts == [job, job]


def test_packet_file_never_overrides_or_replaces_service_key(tmp_path, monkeypatch):
    from arb.config import Secrets
    from arb.packet_credentials import source_status
    path = tmp_path / ".env"
    path.write_text("export PACKET_API_KEY=retired-value\nSTOCKX_CLIENT_ID=preserved\n")
    monkeypatch.setenv("ARB_ENV_FILE", str(path))
    monkeypatch.setenv("ARB_PACKET_AUTHORITY", "scanner:prod")
    monkeypatch.delenv("PACKET_API_KEY", raising=False)
    assert not Secrets(_env_file=path).packet_configured
    monkeypatch.setenv("PACKET_API_KEY", "new-service-value")
    settings = Secrets(_env_file=path, packet_api_key="constructor-value")
    assert settings.packet_api_key == "new-service-value"
    assert settings.stockx_client_id == "preserved"
    assert "new-service-value" not in repr(settings)
    assert "packet_api_key" not in settings.model_dump()
    status = source_status(tmp_path)
    assert status == {"source": "service_variable", "different_from_file": True, "file_fallback": False}
    monkeypatch.setenv("PACKET_API_KEY", "retired-value")
    assert source_status(tmp_path)["different_from_file"] is False
    monkeypatch.delenv("PACKET_API_KEY")
    assert not Secrets(_env_file=path).packet_configured


def test_recovery_excludes_exports_duplicates_and_multiline_values(monkeypatch):
    from arb.packet_credentials import recovery_env
    monkeypatch.setenv("PACKET_API_KEY", "runtime-only-value")
    body = ("\ufeffexport PACKET_API_KEY = 'old\nvalue'\n"
            "KEEP=1\npacket_api_key=duplicate\nOTHER='two words'\n")
    assert recovery_env(body).split() == "KEEP=1\nOTHER='two words'".split()
    with pytest.raises(ValueError):
        recovery_env("EXTRA=runtime-only-value")
    with pytest.raises(ValueError):
        recovery_env("PACKET_API_KEY='unterminated")
