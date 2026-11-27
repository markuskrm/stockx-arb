"""Offline recovery validation; never starts a scanner or notification client."""
import argparse
import base64
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import threading
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--workdir", type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8-sig"))
    manifest = manifest.get("result", manifest)
    digest = hashlib.sha256()
    with args.archive.open("rb") as source:
        for block in iter(lambda: source.read(1024*1024), b""):
            digest.update(block)
    if digest.hexdigest() != manifest["sha256"]:
        raise ValueError("Recovery archive checksum mismatch")
    args.workdir.mkdir(parents=True, exist_ok=True)
    db_path = (args.workdir/"state.db").resolve()
    if db_path.exists():
        raise ValueError("Restore target already exists; choose an empty workdir")
    with zipfile.ZipFile(args.archive) as archive:
        if set(archive.namelist()) != {"state.db", ".env", "config.yaml"}:
            raise ValueError("Unexpected recovery archive contents")
        with archive.open("state.db") as source, db_path.open("wb") as target:
            shutil.copyfileobj(source, target, 1024*1024)
        import yaml
        config = yaml.safe_load(archive.read("config.yaml").decode("utf-8-sig"))
    from arb.live_verification import audit_baseline
    with closing(sqlite3.connect(db_path.as_uri()+"?mode=ro", uri=True)) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        preservation = audit_baseline(conn, manifest["baseline"],
                                      datetime.fromisoformat(manifest["snapshot_at"]))
    if integrity != "ok" or not all(v["preserved"] for v in preservation.values() if "preserved" in v):
        raise ValueError("Restored database validation failed")
    # Build only a non-unique auxiliary index on this isolated recovery copy.
    # SQLite 3.53 may otherwise scan all cached StockX rows for every style code.
    with closing(sqlite3.connect(db_path)) as recovery:
        recovery.execute("CREATE INDEX IF NOT EXISTS idx_recovery_stockx_cache_nocase "
                         "ON stockx_products(cache_key COLLATE NOCASE)")
    os.environ["ARB_DB_PATH"] = str(db_path)
    os.environ["ARB_DATA_DIR"] = str(args.workdir.resolve())
    os.environ["DASHBOARD_USERNAME"] = "restore-check"
    password = secrets.token_urlsafe(32)
    os.environ["DASHBOARD_PASSWORD"] = password
    from arb.config import AppConfig
    from arb.dashboard import create_server
    server = create_server(AppConfig.model_validate(config), "127.0.0.1", 0, None)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    dashboard = {}
    try:
        for path in ("/api/stats", "/api/inventory?limit=1"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=90)
            try:
                auth = base64.b64encode(("restore-check:"+password).encode()).decode()
                connection.request("GET", path, headers={"Authorization":"Basic "+auth})
                response = connection.getresponse()
                body = json.loads(response.read())
                valid = response.status == 200 and not body.get("error")
                dashboard[path] = {"http_status":response.status, "valid":valid}
                if not valid:
                    raise ValueError("Restored dashboard validation failed")
            finally:
                connection.close()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
    report = {"checked_at":datetime.now(timezone.utc).isoformat(), "sha256":digest.hexdigest(),
              "integrity":integrity, "preservation":preservation, "dashboard":dashboard,
              "recovery_index_added":True,
              "scanner_started":False, "notifications_sent":False,
              "enabled_retailers":[name for name, value in config.get("retailers",{}).items()
                                   if value.get("enabled",True)]}
    (args.workdir/"restore-verification.json").write_text(json.dumps(report,indent=2),encoding="utf-8")
    print(json.dumps(report,ensure_ascii=True))
if __name__ == "__main__":
    main()
