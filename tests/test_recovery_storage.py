from datetime import datetime, timedelta, timezone
import pytest
from arb import recovery_storage as storage

class FakeS3:
    def __init__(self, wrong=False):
        self.wrong = wrong
        self.deleted = []
        self.uploaded = []
        self.manifests = []
    def upload_file(self, path, bucket, key, **kwargs):
        self.uploaded.append((bucket, key, kwargs))
    def head_object(self, **kwargs):
        return {"ContentLength": 3, "Metadata": {"sha256": "wrong" if self.wrong else "abc"}}
    def put_object(self, **kwargs):
        self.manifests.append(kwargs)
    def get_paginator(self, _):
        return self
    def paginate(self, **kwargs):
        now = datetime.now(timezone.utc)
        return [{"Contents": [
            {"Key": "daily/daily-20261101.zip", "LastModified": now-timedelta(days=9)},
            {"Key": "daily/daily-20261101.json", "LastModified": now-timedelta(days=9)},
            {"Key": "daily/daily-20261127.zip", "LastModified": now},
            {"Key": "cutover/initial.zip", "LastModified": now-timedelta(days=99)},
            {"Key": "daily/unrelated.txt", "LastModified": now-timedelta(days=99)},
        ]}]
    def delete_object(self, **kwargs):
        self.deleted.append(kwargs["Key"])

def test_upload_requires_verified_remote_size_and_digest_before_pruning(monkeypatch, tmp_path):
    monkeypatch.setenv("ARB_BACKUP_BUCKET", "private")
    path = tmp_path/"backup.zip"
    path.write_bytes(b"abc")
    fake = FakeS3(wrong=True)
    with pytest.raises(ValueError, match="verification"):
        storage.upload(path, "daily-20261127", {"sha256":"abc", "bytes":3}, fake)
    assert not fake.deleted and not fake.manifests

def test_upload_records_verified_manifest_and_retains_unrelated_objects(monkeypatch, tmp_path):
    monkeypatch.setenv("ARB_BACKUP_BUCKET", "private")
    fake = FakeS3()
    result = storage.upload(tmp_path/"backup.zip", "daily-20261127", {"sha256":"abc", "bytes":3}, fake)
    assert result["success"] and result["object_key"] == "daily/daily-20261127.zip"
    assert fake.uploaded[0][2]["ExtraArgs"]["Metadata"] == {"sha256":"abc"}
    assert len(fake.manifests) == 1
    assert set(fake.deleted) == {"daily/daily-20261101.zip", "daily/daily-20261101.json"}

def test_cutover_backup_has_separate_retained_prefix(monkeypatch, tmp_path):
    monkeypatch.setenv("ARB_BACKUP_BUCKET", "private")
    result = storage.upload(tmp_path/"backup.zip", "cutover-final-20261127", {"sha256":"abc", "bytes":3}, FakeS3())
    assert result["object_key"].startswith("cutover/")

