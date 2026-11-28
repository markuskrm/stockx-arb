"""Exercise real SDK TLS construction across the maintenance import sequence."""
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]

def run_isolated(code):
    env = dict(os.environ)
    env.pop("SSLKEYLOGFILE", None)
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr

def test_provider_helper_import_does_not_break_subsequent_s3_backup():
    run_isolated('''
import boto3
import ssl
def storage_client():
    return boto3.client("s3", region_name="auto", aws_access_key_id="test",
                        aws_secret_access_key="test", endpoint_url="https://example.invalid")
first = storage_client()
original_context = ssl.SSLContext
import arb.cli
assert ssl.SSLContext is original_context, "Helper import replaced live TLS classes"
second = storage_client()
assert second._endpoint.http_session._get_ssl_context().verify_mode == ssl.CERT_REQUIRED
first.close()
second.close()
''')

def test_process_bootstrap_keeps_real_sdk_tls_and_httpx_compatible():
    run_isolated('''
from arb.tls import configure_system_trust
configure_system_trust()
import boto3
import ssl
import httpx
import arb.cli
for _ in range(2):
    client = boto3.client("s3", region_name="auto", aws_access_key_id="test",
                          aws_secret_access_key="test", endpoint_url="https://example.invalid")
    context = client._endpoint.http_session._get_ssl_context()
    assert context.verify_mode == ssl.CERT_REQUIRED
    client.close()
with httpx.Client() as client:
    assert client._transport._pool._ssl_context.verify_mode == ssl.CERT_REQUIRED
''')
