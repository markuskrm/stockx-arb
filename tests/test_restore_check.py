from pathlib import Path
import importlib.util
import json
import sys
from test_maintenance import seeded
from test_railway_runtime import runtime

def test_offline_restore_checks_integrity_history_and_authenticated_dashboard(runtime, monkeypatch, tmp_path, capsys):
    seeded(runtime, monkeypatch)
    result = runtime.maintenance._backup("offline-restore-001")
    manifest = tmp_path/"manifest.json"
    manifest.write_text(json.dumps(result))
    source = Path(__file__).resolve().parents[1]/"deploy"/"restore-check-railway-backup.py"
    spec = importlib.util.spec_from_file_location("restore_check", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    workdir = tmp_path/"isolated-restore"
    monkeypatch.setattr(sys, "argv", ["restore-check", str(runtime.maintenance.directory/"offline-restore-001.zip"),
                                     str(manifest), "--workdir", str(workdir)])
    module.main()
    report = json.loads((workdir/"restore-verification.json").read_text())
    assert report["integrity"] == "ok"
    assert report["scanner_started"] is False and report["notifications_sent"] is False
    assert all(x["valid"] for x in report["dashboard"].values())
    assert all(x["preserved"] for x in report["preservation"].values() if "preserved" in x)
    assert not (workdir/".env").exists()
    assert "private-test-secret" not in capsys.readouterr().out
