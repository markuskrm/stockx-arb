"""Direct access to the tracker using Railway's federated Google identity."""
from __future__ import annotations

import base64
import json
import math
import subprocess
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx

SHEET_URL = "https://docs.google.com/spreadsheets/d/1K1hAq0B0ECjBYwKrbOaQPONRSJAcqVrKp_rMc4Vodx8"
API_URL = "https://sheets.googleapis.com/v4/spreadsheets/" + SHEET_URL.rsplit("/", 1)[-1]
ISSUER = "https://scanner-dashboard-production-717335a5.up.railway.app/ghost-inventory-oidc"
PROVIDER = "//iam.googleapis.com/projects/952440193052/locations/global/workloadIdentityPools/ghost-inventory/providers/railway"
ACCOUNT = "ghost-inventory-sheets@project-b201be86-19bc-4f72-bbd.iam.gserviceaccount.com"
SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TABS = {"Opportunities": 0, "My listings": 101, "Changes": 102, "Start here": 103}


def _component(value):
    raw = value if isinstance(value, bytes) else json.dumps(value, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=")


def _assertion(key_file):
    now = int(time.time())
    header = _component({"alg": "RS256", "typ": "JWT", "kid": "railway-ghost-v1"})
    claims = _component({"iss": ISSUER, "aud": "ghost-inventory-sheets",
                         "sub": "railway-ghost-inventory", "iat": now, "exp": now + 120})
    message = header + b"." + claims
    signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(key_file)],
                               input=message, capture_output=True, check=True, timeout=10).stdout
    return (message + b"." + _component(signature)).decode()


class Sheets:
    def __init__(self, key_file):
        self.client = httpx.Client(timeout=20)
        self.key_file = key_file
        self.expires = 0
        self.headers = {}

    def _authenticate(self):
        if time.monotonic() < self.expires:
            return
        federated = self.client.post("https://sts.googleapis.com/v1/token", data={
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "audience": PROVIDER,
            "scope": "https://www.googleapis.com/auth/cloud-platform",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
            "subject_token": _assertion(self.key_file),
        }).raise_for_status().json()["access_token"]
        token = self.client.post(
            f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/{ACCOUNT}:generateAccessToken",
            headers={"Authorization": f"Bearer {federated}"},
            json={"scope": [SCOPE], "lifetime": "900s"},
        ).raise_for_status().json()["accessToken"]
        self.headers = {"Authorization": f"Bearer {token}"}
        self.expires = time.monotonic() + 820

    def request(self, method, suffix="", **kwargs):
        self._authenticate()
        return self.client.request(method, API_URL + suffix, headers=self.headers,
                                   **kwargs).raise_for_status().json()

    def read(self):
        metadata = self.request("GET", params={
            "fields": "sheets(properties(sheetId,title,gridProperties(rowCount)))",
        })
        grids = {entry["properties"]["title"]: entry["properties"] for entry in metadata["sheets"]}
        if any(grids.get(name, {}).get("sheetId") != number for name, number in TABS.items()):
            raise ValueError("Tracker tab IDs have changed")
        sizes = [grids[name]["gridProperties"]["rowCount"] for name in TABS]
        ranges = [f"'My listings'!A2:D{sizes[1]}", f"Opportunities!U2:U{sizes[0]}",
                  f"Changes!A2:A{sizes[2]}"]
        response = self.request("GET", "/values:batchGet",
                                params={"ranges": ranges, "valueRenderOption": "UNFORMATTED_VALUE"})
        controls, keys, changes = [item.get("values", []) for item in response["valueRanges"]]
        return controls, sizes[0], len(keys), len(changes)

    def publish(self, report, grid_rows, old_rows, old_changes):
        rows = [[_date(value) if col in (13, 14, 15) else value for col, value in enumerate(row)]
                for row in report["rows"]]
        changes = [[_date(at), *event] for at, *event in report["changes"]]
        coverage = []
        for key in ("sportland", "ballzy"):
            stats = report["coverage"][key]
            coverage.append([f"{key.title()} coverage",
                f"{stats.get('catalog_products', 0):,} catalog entries, "
                f"{stats.get('products_with_market_data', 0):,} with recent market data; "
                f"{stats.get('exact_sizes_screened', 0):,} exact sizes screened, "
                f"{stats.get('exact_sizes_checked', 0):,} candidates checked for pickup, "
                f"{stats.get('exact_sizes_unknown', 0):,} unconfirmed."])
        requests = []
        if len(rows) + 1 > grid_rows:
            requests.append({"appendDimension": {"sheetId": 0, "dimension": "ROWS",
                                                  "length": len(rows) + 1 - grid_rows}})
        for sheet, width, previous, values in ((0, 23, old_rows, rows), (102, 6, old_changes, changes)):
            values.extend([[None] * width for _ in range(max(0, previous - len(values)))])
            if values:
                requests.append(_write(sheet, 1, 0, values))
        requests.extend([
            _write(103, 7, 1, [["Railway checks every five minutes, including when Codex is closed."],
                              [_date(report["at"])]]),
            _write(103, 9, 0, coverage),
        ])
        self.request("POST", ":batchUpdate", json={"requests": requests})


def _date(value):
    if not value:
        return None
    return datetime.fromisoformat(value).astimezone(ZoneInfo("Europe/Tallinn")).strftime("%d/%m/%Y, %H:%M")


def _cell(value):
    if value is None:
        return {}
    if isinstance(value, (int, float)) and math.isfinite(value):
        return {"userEnteredValue": {"numberValue": value}}
    return {"userEnteredValue": {"stringValue": str(value)}}


def _write(sheet, row, col, rows):
    return {"updateCells": {
        "range": {"sheetId": sheet, "startRowIndex": row, "endRowIndex": row + len(rows),
                  "startColumnIndex": col, "endColumnIndex": col + len(rows[0])},
        "rows": [{"values": [_cell(value) for value in line]} for line in rows],
        "fields": "userEnteredValue",
    }}
