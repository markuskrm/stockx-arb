"""Private object-storage recovery copies using the standard AWS SDK."""
from datetime import datetime, timedelta, timezone
import json
import os
import re
from pathlib import Path


def configured():
    return all(os.environ.get("ARB_BACKUP_" + name) for name in
               ("ENDPOINT", "BUCKET", "REGION", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY"))


def client():
    import boto3
    from botocore.config import Config
    endpoint = os.environ["ARB_BACKUP_ENDPOINT"]
    if not endpoint.startswith("https://"):
        raise ValueError("Recovery storage requires HTTPS")
    return boto3.client(
        "s3", endpoint_url=endpoint, region_name=os.environ["ARB_BACKUP_REGION"],
        aws_access_key_id=os.environ["ARB_BACKUP_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["ARB_BACKUP_SECRET_ACCESS_KEY"],
        config=Config(signature_version="s3v4", retries={"max_attempts": 2, "mode": "standard"},
                      connect_timeout=15, read_timeout=180,
                      request_checksum_calculation="when_required",
                      response_checksum_validation="when_required",
                      s3={"addressing_style": os.environ.get("ARB_BACKUP_URL_STYLE", "virtual")})
    )


def upload(path, job_id, manifest, storage=None):
    from boto3.s3.transfer import TransferConfig
    storage = storage or client()
    bucket = os.environ["ARB_BACKUP_BUCKET"]
    prefix = "daily/" if re.fullmatch(r"daily-\d{8}", job_id) else "cutover/"
    key = prefix + job_id + ".zip"
    storage.upload_file(
        str(path), bucket, key,
        ExtraArgs={"ContentType": "application/zip", "Metadata": {"sha256": manifest["sha256"]}},
        Config=TransferConfig(multipart_threshold=16*1024**2, multipart_chunksize=16*1024**2,
                              max_concurrency=1, use_threads=False))
    head = storage.head_object(Bucket=bucket, Key=key)
    if (head["ContentLength"] != manifest["bytes"] or
            head.get("Metadata", {}).get("sha256") != manifest["sha256"]):
        raise ValueError("Recovery object verification failed")
    storage.put_object(Bucket=bucket, Key=key.removesuffix(".zip")+".json",
                       Body=json.dumps(manifest).encode(), ContentType="application/json")
    prune_daily(storage, bucket)
    return {"success": True, "object_key": key, "bytes": manifest["bytes"],
            "sha256": manifest["sha256"], "verified_at": datetime.now(timezone.utc).isoformat()}


def prune_daily(storage, bucket, at=None):
    """Only our completed daily pairs older than seven days; cutover copies stay."""
    cutoff = (at or datetime.now(timezone.utc)) - timedelta(days=7)
    for page in storage.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix="daily/"):
        for item in page.get("Contents", []):
            if (re.fullmatch(r"daily/daily-\d{8}\.(zip|json)", item["Key"])
                    and item["LastModified"] < cutoff):
                storage.delete_object(Bucket=bucket, Key=item["Key"])

