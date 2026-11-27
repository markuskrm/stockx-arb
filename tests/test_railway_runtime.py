"""Railway migration gate, durable state, HTTP access and process supervision."""
import base64
from contextlib import contextmanager
import http.client
import io
import json
import threading
import time
from types import SimpleNamespace

import pytest

from arb.config import AppConfig, data_dir
from arb.dashboard import create_server
from arb.db import Database
from arb.railway_runtime import Runtime


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv('ARB_DB_PATH', str(tmp_path / 'state.db'))
    monkeypatch.setenv('ARB_DATA_DIR', str(tmp_path))
    return Runtime(AppConfig(), tmp_path)


def backup_bytes(tmp_path):
    path = tmp_path / 'source.db'
    db = Database(path)
    db.kv_set('scanner_heartbeat', '2026-11-27T00:00:00+00:00')
    db.close()
    return path.read_bytes()


def test_migration_gate_and_restart_preserve_database(runtime, tmp_path, monkeypatch):
    with pytest.raises(ValueError, match='Import'):
        runtime.enable()
    payload = backup_bytes(tmp_path)
    imported = runtime.import_database(io.BytesIO(payload), len(payload))
    assert imported['imported']
    assert imported['counts']['api_requests'] == 0
    assert runtime.status()['mode'] == 'awaiting_migration'
    with pytest.raises(ValueError, match='already imported'):
        runtime.import_database(io.BytesIO(payload), len(payload))
    with pytest.raises(ValueError, match='StockX'):
        runtime.enable()
    monkeypatch.setattr('arb.railway_runtime.Secrets', lambda: SimpleNamespace(
        stockx_configured=True, packet_configured=True, discord_configured=True))
    assert runtime.enable()['enabled']
    second = Runtime(runtime.cfg, runtime.directory)
    assert second.marker.exists() and second.imported.exists()
    with pytest.raises(ValueError, match='enabled'):
        second.import_database(io.BytesIO(payload), len(payload))
    db = Database(second.cfg.db_file)
    assert db.kv_get('scanner_heartbeat') == '2026-11-27T00:00:00+00:00'
    db.close()


@pytest.mark.parametrize('payload', [b'x' * 4096, b'SQLite format 3\x00' + b'x' * 4080], ids=['not-sqlite','corrupt-sqlite'])
def test_invalid_import_never_enables_or_creates_state(runtime, payload):
    with pytest.raises((ValueError, __import__('sqlite3').Error)):
        runtime.import_database(io.BytesIO(payload), len(payload))
    assert not runtime.marker.exists()
    assert not runtime.cfg.db_file.exists()
    assert not (runtime.directory / 'migration-upload.tmp').exists()


def test_incomplete_upload_is_rejected(runtime):
    with pytest.raises(ValueError, match='Incomplete'):
        runtime.import_database(io.BytesIO(b'partial'), 4096)
    assert not runtime.cfg.db_file.exists()


def test_health_detects_stalled_supervisor_or_dead_scanner(runtime):
    assert runtime.healthy()
    runtime.last_tick = time.monotonic() - 31
    assert not runtime.healthy()
    runtime.last_tick = time.monotonic()
    runtime.child = SimpleNamespace(poll=lambda: 1)
    assert not runtime.healthy()


@contextmanager
def server_for(runtime, monkeypatch):
    monkeypatch.setenv('DASHBOARD_USERNAME', 'test-user')
    monkeypatch.setenv('DASHBOARD_PASSWORD', 'test-password')
    server = create_server(runtime.cfg, '127.0.0.1', 0, runtime)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        thread.join(timeout=3)
        server.server_close()


def request(server, method, path, body=None, auth=True, **headers):
    if auth:
        headers['Authorization'] = 'Basic ' + base64.b64encode(b'test-user:test-password').decode()
    conn = http.client.HTTPConnection('127.0.0.1', server.server_port, timeout=5)
    conn.request(method, path, body=body, headers=headers)
    response = conn.getresponse()
    status, data = response.status, response.read()
    conn.close()
    return status, data


def test_public_routes_require_auth_and_health_reveals_no_state(runtime, monkeypatch):
    with server_for(runtime, monkeypatch) as server:
        for path in ('/', '/inventory', '/api/stats', '/api/inventory', '/api/runtime', '/migration'):
            assert request(server, 'GET', path, auth=False)[0] == 401
        status, body = request(server, 'GET', '/healthz', auth=False)
        assert status == 200 and json.loads(body) == {'status': 'ok'}
        assert request(server, 'GET', '/migration')[0] == 200
        assert request(server, 'POST', '/api/runtime/enable', auth=False)[0] == 401
        assert request(server, 'POST', '/api/runtime/enable')[0] == 400
        assert request(server, 'POST', '/api/runtime/enable', Origin='https://other.test')[0] == 403
        assert not runtime.marker.exists()


def test_http_import_and_dashboard_use_same_persistent_database(runtime, tmp_path, monkeypatch):
    payload = backup_bytes(tmp_path)
    with server_for(runtime, monkeypatch) as server:
        status, result = request(server, 'POST', '/api/runtime/import', payload,
                                 **{'Content-Type': 'application/octet-stream'})
        assert status == 200, result
        assert request(server, 'GET', '/api/stats')[0] == 200
        status, body = request(server, 'GET', '/api/inventory')
        assert status == 200, body
        assert not runtime.marker.exists()


def test_refuses_exposed_dashboard_without_credentials(runtime, monkeypatch):
    monkeypatch.delenv('DASHBOARD_USERNAME', raising=False)
    monkeypatch.delenv('DASHBOARD_PASSWORD', raising=False)
    with pytest.raises(ValueError, match='authentication'):
        create_server(runtime.cfg, '0.0.0.0', 0)
    assert data_dir() == runtime.directory


def test_zip_import_preserves_live_configuration_and_credentials(runtime, tmp_path):
    import zipfile
    from arb.config import Secrets
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('state.db', backup_bytes(tmp_path))
        z.writestr('.env', 'STOCKX_API_KEY=test-key\nSTOCKX_CLIENT_ID=test-client\nSTOCKX_CLIENT_SECRET=test-secret\nSTOCKX_REFRESH_TOKEN=test-refresh\n')
        z.writestr('config.yaml', 'filters:\n  min_profit_eur: 27\nnotifications:\n  method: console\n')
    payload = archive.getvalue()
    payload += b'\x00' * max(0, 4096 - len(payload))
    assert runtime.import_database(io.BytesIO(payload), len(payload))['imported']
    assert runtime.cfg.filters.min_profit_eur == 27
    assert runtime.cfg.notifications.method == 'console'
    assert (runtime.directory / 'config.yaml').exists()
    assert Secrets(_env_file=runtime.directory / '.env').stockx_configured
    assert not runtime.marker.exists()

def test_import_keeps_status_and_supervisor_responsive(runtime, tmp_path):
    payload = backup_bytes(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    errors = []

    class SlowUpload(io.BytesIO):
        def read(self, count=-1):
            entered.set()
            assert release.wait(5)
            return super().read(count)

    def upload():
        try:
            runtime.import_database(SlowUpload(payload), len(payload))
        except Exception as exc:
            errors.append(exc)

    worker = threading.Thread(target=upload)
    worker.start()
    try:
        assert entered.wait(3)
        assert runtime.status()['mode'] == 'importing'
        runtime.start_scanner()  # Must return instead of blocking the supervisor.
        assert runtime.healthy()
        with pytest.raises(ValueError, match='in progress'):
            runtime.import_database(io.BytesIO(payload), len(payload))
    finally:
        release.set()
        worker.join(5)
    assert not worker.is_alive() and not errors
    assert runtime.status()['database_imported']


def migration_zip(tmp_path):
    import zipfile
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as z:
        z.writestr('state.db', backup_bytes(tmp_path))
        z.writestr('.env', 'STOCKX_API_KEY=test-key\n')
        z.writestr('config.yaml', 'notifications:\n  method: console\n')
    return archive.getvalue()


def test_zip_import_checks_expanded_size_before_extraction(runtime, tmp_path, monkeypatch):
    payload = migration_zip(tmp_path)
    monkeypatch.setattr('arb.railway_runtime.MAX_DATABASE_BYTES', 100)
    with pytest.raises(ValueError, match='oversized'):
        runtime.import_database(io.BytesIO(payload), len(payload))
    assert not runtime.cfg.db_file.exists()
    assert not runtime.imported.exists()
    assert not runtime.importing


def test_zip_import_checks_available_volume_space(runtime, tmp_path, monkeypatch):
    payload = migration_zip(tmp_path)
    monkeypatch.setattr('arb.railway_runtime.shutil.disk_usage', lambda _: SimpleNamespace(free=1))
    with pytest.raises(ValueError, match='volume space'):
        runtime.import_database(io.BytesIO(payload), len(payload))
    assert not runtime.cfg.db_file.exists()
    assert not (runtime.directory / 'migration-upload.tmp').exists()
    assert not runtime.marker.exists()

def test_chunk_upload_resumes_across_runtime_restart_and_retries(runtime, tmp_path):
    import hashlib
    payload = migration_zip(tmp_path)
    digest = hashlib.sha256(payload).hexdigest()
    first = payload[:64]
    assert runtime.start_upload(len(payload), digest)['offset'] == 0
    assert runtime.upload_chunk(digest, 0, io.BytesIO(first), len(first), hashlib.sha256(first).hexdigest())['offset'] == 64
    second = Runtime(runtime.cfg, runtime.directory)
    assert second.start_upload(len(payload), digest)['offset'] == 64
    assert second.upload_chunk(digest, 0, io.BytesIO(first), len(first), hashlib.sha256(first).hexdigest())['offset'] == 64
    with pytest.raises(ValueError, match='Conflicting'):
        data = b'x' * 64
        second.upload_chunk(digest, 0, io.BytesIO(data), 64, hashlib.sha256(data).hexdigest())
    tail = payload[64:]
    second.upload_chunk(digest, 64, io.BytesIO(tail), len(tail), hashlib.sha256(tail).hexdigest())
    assert second.finish_upload(digest)['processing']
    deadline = time.monotonic() + 5
    while second.importing and time.monotonic() < deadline:
        time.sleep(.01)
    assert second.status()['database_imported'] and not second.import_error
    assert not second.marker.exists()
    assert not second.upload_part.exists()
    with pytest.raises(ValueError, match='preserved'):
        second.start_upload(len(payload), digest)


def test_chunk_validation_and_full_archive_hash_gate(runtime, tmp_path):
    import hashlib
    payload = migration_zip(tmp_path)
    wrong_hash = '0' * 64
    runtime.start_upload(len(payload), wrong_hash)
    with pytest.raises(ValueError, match='SHA-256'):
        runtime.upload_chunk(wrong_hash, 0, io.BytesIO(payload), len(payload), wrong_hash)
    assert not runtime.upload_part.exists()
    with pytest.raises(ValueError, match='incomplete'):
        runtime.finish_upload(wrong_hash)
    runtime.upload_chunk(wrong_hash, 0, io.BytesIO(payload), len(payload), hashlib.sha256(payload).hexdigest())
    runtime.finish_upload(wrong_hash)
    deadline = time.monotonic() + 5
    while runtime.importing and time.monotonic() < deadline:
        time.sleep(.01)
    assert 'SHA-256' in runtime.import_error
    assert not runtime.cfg.db_file.exists() and not runtime.marker.exists()
    assert not runtime.upload_part.exists()


def test_chunk_routes_are_authenticated_and_commit_in_background(runtime, tmp_path, monkeypatch):
    import hashlib
    payload = migration_zip(tmp_path)
    digest = hashlib.sha256(payload).hexdigest()
    manifest = json.dumps({'size': len(payload), 'sha256': digest}).encode()
    with server_for(runtime, monkeypatch) as server:
        assert request(server, 'POST', '/api/runtime/upload/start', manifest, auth=False)[0] == 401
        code, body = request(server, 'POST', '/api/runtime/upload/start', manifest)
        assert code == 200 and json.loads(body)['offset'] == 0
        headers = {'X-Upload-ID': digest, 'X-Upload-Offset': '0', 'X-Chunk-SHA256': digest}
        code, body = request(server, 'POST', '/api/runtime/upload/chunk', payload, **headers)
        assert code == 200 and json.loads(body)['offset'] == len(payload)
        code, body = request(server, 'POST', '/api/runtime/upload/finish', **{'X-Upload-ID': digest})
        assert code == 200 and json.loads(body)['processing']
        deadline = time.monotonic() + 5
        while runtime.importing and time.monotonic() < deadline:
            time.sleep(.01)
        assert request(server, 'GET', '/api/runtime')[0] == 200
        assert runtime.status()['database_imported'] and not runtime.marker.exists()


def test_chunks_are_bounded_before_reading_or_allocating(runtime):
    from arb.migration_upload import CHUNK_BYTES
    class Unreadable:
        def read(self, count):
            raise AssertionError('Oversized body must not be read')
    with pytest.raises(ValueError, match='size'):
        runtime.upload_chunk('0' * 64, 0, Unreadable(), CHUNK_BYTES + 1, '0' * 64)
    with pytest.raises(ValueError, match='archive'):
        runtime.start_upload(2 * 1024**3, '0' * 64)
