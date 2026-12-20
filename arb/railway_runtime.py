"""Single-container Railway runtime with an explicit, durable migration gate."""
from __future__ import annotations

from contextlib import closing
import json
import shutil
import zipfile
import yaml
import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from tempfile import gettempdir
import threading
import time

from . import page_cache
from .config import Secrets, data_dir, load_config
from .db import Database
from .ghost_worker import GhostWorker
from .migration_upload import ResumableUpload

MAX_DATABASE_BYTES = 4 * 1024**3
MAX_UPLOAD_BYTES = 1024**3
IMPORT_DISK_RESERVE = 256 * 1024**2

MIGRATION_PAGE = '''<!doctype html><html lang="et"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>StockX scanner</title><style>body{font:17px system-ui;max-width:720px;margin:60px auto;padding:20px;line-height:1.6}button,input{font:inherit;margin:10px 0;padding:8px}pre{white-space:pre-wrap}a{color:#167c52}</style>
<h1>Skanneri kolimine</h1><p>Railway skanner ootab andmebaasi ja kinnitust, et VPS-i skanner on peatatud.</p>
<p>1. Peata VPS-i skanner ja loo ulekandeskriptiga ZIP-varukoopia. Laadi ZIP siia:</p>
<input id="db" type="file" accept=".zip,.db,.sqlite,.sqlite3"><br><button id="upload">Laadi andmebaas</button>
<p>2. Kontrolli allolevat olekut, seejarel kinnita ja kaivita:</p>
<label><input id="stopped" type="checkbox"> VPS-i skanner on peatatud</label><br>
<button id="enable">Kaivita Railway skanner</button><pre id="status"></pre>
<p><a href="/">Dashboard</a> &middot; <a href="/inventory">Laoseis</a></p>
<script>
const out=document.getElementById('status');
async function refresh(){try{out.textContent=JSON.stringify(await(await fetch('/api/runtime')).json(),null,2)}catch(e){out.textContent=e.message}}
async function action(path,options){try{const r=await fetch(path,options);const d=await r.json();if(!r.ok)throw Error(d.error||'Request failed');await refresh()}catch(e){out.textContent=e.message}}
document.getElementById('upload').onclick=async()=>{const f=document.getElementById('db').files[0];if(!f)return;await action('/api/runtime/import',{method:'POST',headers:{'Content-Type':'application/octet-stream'},body:f})};
document.getElementById('enable').onclick=async()=>{if(!document.getElementById('stopped').checked){out.textContent='Peata VPS-i skanner ja kinnita see enne kaivitamist.';return}await action('/api/runtime/enable',{method:'POST',headers:{'X-VPS-Scanner-Stopped':'yes'}})};
refresh();setInterval(refresh,10000);
</script></html>'''


class Runtime(ResumableUpload):
    def __init__(self, cfg, directory: Path):
        self.cfg = cfg
        self.directory = directory
        self.directory.mkdir(parents=True, exist_ok=True)
        if cfg.db_file.resolve().parent != directory.resolve():
            raise ValueError('ARB_DB_PATH must be directly inside ARB_DATA_DIR')
        self.marker = directory / 'scanner.enabled'
        self.imported = directory / 'migration.json'
        self.child = None
        self.lock = threading.Lock()
        self.import_lock = threading.Lock()
        self.importing = False
        self._init_upload()
        self.last_tick = time.monotonic()
        self.stopping = threading.Event()
        self.ghost = GhostWorker(cfg.db_file, directory, self.marker, self.stopping)
        from .maintenance import Maintenance
        self.maintenance = Maintenance(self)

    def status(self):
        if self.importing:
            return {'mode': 'importing', 'database_imported': False,
                    'database_bytes': 0, 'scanner_running': False, 'import_error': self.import_error}
        with self.lock:
            running = self.child is not None and self.child.poll() is None
            return {'mode': 'running' if running else ('starting' if self.marker.exists() else 'awaiting_migration'),
                    'database_imported': self.imported.exists(),
                    'database_bytes': self.cfg.db_file.stat().st_size if self.cfg.db_file.exists() else 0,
                    'scanner_running': running, 'import_error': self.import_error}

    def healthy(self):
        return (not self.stopping.is_set() and time.monotonic() - self.last_tick < 30
                and (self.child is None or self.child.poll() is None))

    def import_database(self, stream, length):
        if not self.import_lock.acquire(blocking=False):
            raise ValueError('Migration already in progress; check runtime status')
        self.importing = True
        try:
            return self._import_database(stream, length)
        finally:
            self.importing = False
            self.import_lock.release()

    def _import_database(self, stream, length, prepared_path=None):
        with self.lock:
            if self.marker.exists() or self.child is not None:
                raise ValueError('Scanner is enabled; database import is disabled')
            if self.imported.exists() or self.cfg.db_file.exists():
                raise ValueError('Database already imported; existing state is preserved')
            if not 16 <= length <= MAX_UPLOAD_BYTES:
                raise ValueError('Migration backup must be between 16 bytes and 1 GiB')
            temporary = prepared_path or self.directory / 'migration-upload.tmp'
            clean = self.directory / 'migration-clean.tmp'
            extracted = self.directory / 'migration-source.tmp'
            imported_env = imported_config = None
            try:
                if prepared_path is None:
                    with temporary.open('wb') as target:
                        os.chmod(temporary, 0o600)
                        remaining = length
                        while remaining:
                            block = stream.read(min(1024 * 1024, remaining))
                            if not block:
                                raise ValueError('Incomplete database upload')
                            target.write(block)
                            remaining -= len(block)
                database_source = temporary
                if zipfile.is_zipfile(temporary):
                    with zipfile.ZipFile(temporary) as archive:
                        if set(archive.namelist()) != {'state.db', '.env', 'config.yaml'}:
                            raise ValueError('Migration ZIP must contain state.db, .env and config.yaml only')
                        limits = {'state.db': MAX_DATABASE_BYTES, '.env': 65536, 'config.yaml': 1024 * 1024}
                        if any(archive.getinfo(name).file_size > limit for name, limit in limits.items()):
                            raise ValueError('Migration ZIP contains an oversized file')
                        required = archive.getinfo('state.db').file_size + IMPORT_DISK_RESERVE
                        if shutil.disk_usage(self.directory).free < required:
                            raise ValueError('Insufficient volume space for database import')
                        from .packet_credentials import recovery_env
                        imported_env = recovery_env(archive.read('.env').decode('utf-8-sig'))
                        imported_config = archive.read('config.yaml').decode('utf-8-sig')
                        from .config import AppConfig
                        imported_cfg = AppConfig.model_validate(yaml.safe_load(imported_config) or {})
                        with archive.open('state.db') as source, extracted.open('wb') as target:
                            shutil.copyfileobj(source, target, 1024 * 1024)
                    database_source = extracted
                with database_source.open('rb') as source:
                    if source.read(16) != b'SQLite format 3\x00':
                        raise ValueError('Not a SQLite backup')
                with closing(sqlite3.connect(database_source.as_uri() + '?mode=ro', uri=True)) as source:
                    if source.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                        raise ValueError('SQLite integrity check failed')
                    tables = {r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if not {'kv', 'retail_products', 'opportunities', 'api_requests'} <= tables:
                        raise ValueError('Backup does not contain the scanner database')
                # The received file is already a validated, standalone SQLite backup.
                # Move it instead of making a second multi-gigabyte copy on the volume.
                os.replace(database_source, clean)
                # Apply compatible application migrations before committing the import.
                db = Database(clean)
                from .inventory_store import InventoryStore
                from .goat.operations import PacketOperations
                InventoryStore(db)
                PacketOperations(db)
                db.conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                db.close()
                os.chmod(clean, 0o600)
                if imported_env is not None:
                    env_path = self.directory / '.env'
                    env_path.write_text(imported_env, encoding='utf-8')
                    os.chmod(env_path, 0o600)
                    (self.directory / 'config.yaml').write_text(imported_config, encoding='utf-8')
                    # Keep the dashboard and scanner on the same imported configuration.
                    for field in type(self.cfg).model_fields:
                        setattr(self.cfg, field, getattr(imported_cfg, field))
                os.replace(clean, self.cfg.db_file)
                with closing(sqlite3.connect(self.cfg.db_file)) as conn:
                    counts = {table: conn.execute('SELECT count(*) FROM ' + table).fetchone()[0]
                              for table in ('retail_products', 'opportunities', 'api_requests')}
                self.imported.write_text(json.dumps({'imported_at': time.time(), 'counts': counts}), encoding='utf-8')
                return {'imported': True, 'counts': counts}
            finally:
                for path in (temporary, extracted, clean, Path(str(clean)+'-wal'), Path(str(clean)+'-shm')):
                    path.unlink(missing_ok=True)

    def enable(self):
        if self.importing:
            raise ValueError('Wait for migration import to finish')
        with self.lock:
            if not self.imported.exists() or not self.cfg.db_file.exists():
                raise ValueError('Import the current VPS database first')
            secrets = Secrets()
            if not secrets.stockx_configured:
                raise ValueError('StockX credentials are missing')
            if self.cfg.goat.enabled and self.cfg.alias.enabled and not secrets.packet_configured:
                raise ValueError('Packet credentials are missing')
            if self.cfg.notifications.method == 'discord' and not secrets.discord_configured:
                raise ValueError('Discord credentials are missing')
            if self.cfg.notifications.method == 'telegram' and not secrets.telegram_configured:
                raise ValueError('Telegram credentials are missing')
            self.marker.write_text('VPS scanner stopped; Railway enabled\n', encoding='utf-8')
            return {'enabled': True}

    def start_scanner(self):
        if self.importing:
            return
        with self.lock:
            if self.child is not None or not self.marker.exists():
                return
            if not self.imported.exists() or not self.cfg.db_file.exists():
                raise RuntimeError('Enabled scanner is missing its imported database')
            self.child = subprocess.Popen([sys.executable, '-u', '-m', 'arb', 'scan'],
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          text=True, encoding='utf-8', errors='replace')
            threading.Thread(target=self._forward_logs, daemon=True).start()
            print('Railway scanner started', flush=True)
            if (os.environ.get('ARB_HOSTED_PICKUP') == '1' and self.cfg.inventory.enabled
                    and self.cfg.execution_country == 'EE' and not self.cfg.operator_profile_id):
                from .sportland_browser import start_hosted
                start_hosted(self.cfg, self.stopping)
            if os.environ.get('ARB_ALIAS_PASS_1'):
                from .alias_repricing import start
                start(self.cfg, self.directory, self.stopping)

    def _forward_logs(self):
        logger = logging.getLogger('railway.scanner.output')
        logger.setLevel(logging.INFO)
        logger.propagate = False
        handler = RotatingFileHandler(self.directory / 'scanner.log', maxBytes=5_000_000,
                                      backupCount=2, encoding='utf-8')
        logger.addHandler(handler)
        try:
            for line in self.child.stdout:
                print(line.rstrip(), flush=True)
                logger.info(line.rstrip())
        finally:
            logger.removeHandler(handler)
            handler.close()

    def stop(self):
        self.stopping.set()
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=5)


def cache_roots(directory):
    """Where the large files live: the data volume (state.db, probe files) and the temporary folder."""
    return [Path(directory), Path(gettempdir())]


def start_cache_trim(directory, environment):
    """Keep the page cache of the data volume small; Railway bills it as memory (20 December 2026)."""
    limit, interval = page_cache.settings(environment)
    thread = threading.Thread(target=page_cache.cache_loop, args=(cache_roots(directory),),
                              kwargs={'limit_bytes': limit, 'interval': interval}, name='page-cache', daemon=True)
    thread.start()
    return thread


def main():
    from .tls import configure_system_trust
    configure_system_trust()
    os.umask(0o077)
    if not os.environ.get('DASHBOARD_USERNAME') or not os.environ.get('DASHBOARD_PASSWORD'):
        raise SystemExit('Railway requires dashboard credentials')
    runtime = Runtime(load_config(), data_dir())
    start_cache_trim(runtime.directory, os.environ)
    from .goat.budget import bind_service_balance
    bind_service_balance(runtime.cfg.db_file)
    from .packet_credentials import source_status
    print("Packet credential " + json.dumps(source_status(runtime.directory)), flush=True)
    from .dashboard import create_server
    server = create_server(runtime.cfg, '0.0.0.0', int(os.environ.get('PORT', '8080')), runtime)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: runtime.stopping.set())
    from .live_verification import start_verification
    start_verification(runtime, int(os.environ.get('PORT', '8080')))
    runtime.maintenance.start_scheduler()
    runtime.ghost.start()
    print('Railway runtime ready; scanner starts only after database import and VPS-stop confirmation', flush=True)
    try:
        while not runtime.stopping.wait(1):
            runtime.last_tick = time.monotonic()
            runtime.start_scanner()
            if not thread.is_alive() or (runtime.child is not None and runtime.child.poll() is not None):
                raise RuntimeError('Dashboard or scanner exited; restarting container')
    finally:
        runtime.stop()
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    main()
