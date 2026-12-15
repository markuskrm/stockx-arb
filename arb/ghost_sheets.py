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
MAP_ID = 104
MAP_TITLE = "Store map"
MAP_HEADER = ["Pickup store", "Top EU sizes", "SKU", "Pair", "All observed EU sizes · × quantity",
              "Web price €", "Stock at refresh", "Checked · Tallinn", "Retail page"]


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

    def layout(self):
        metadata = self.request("GET", params={
            "fields": "sheets(properties(sheetId,title,gridProperties(rowCount)))",
        })
        grids = {entry["properties"]["title"]: entry["properties"] for entry in metadata["sheets"]}
        if any(grids.get(name, {}).get("sheetId") != number for name, number in TABS.items()):
            raise ValueError("Tracker tab IDs have changed")
        self.map_rows = 0
        if MAP_TITLE in grids:
            if grids[MAP_TITLE]["sheetId"] != MAP_ID:
                raise ValueError("Store map has a different identity")
            self.map_rows = grids[MAP_TITLE]["gridProperties"]["rowCount"]
        elif any(g["sheetId"] == MAP_ID for g in grids.values()):
            raise ValueError("Store map ID is occupied")
        return [grids[name]["gridProperties"]["rowCount"] for name in TABS]

    def read_listings(self, grid_rows):
        response = self.request("GET", f"/values/'My listings'!A2:D{grid_rows}",
                                params={"valueRenderOption": "UNFORMATTED_VALUE"})
        return response.get("values", [])

    def publish(self, report, grid_rows, history_grid_rows):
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
        requests.extend([
            _write(0, 1, 0, rows or [[None]], height=max(grid_rows - 1, len(rows)), width=23),
            _write(102, 1, 0, changes or [[None]], height=history_grid_rows - 1, width=6),
            _write(103, 7, 1, [["Railway checks every five minutes, including when Codex is closed."],
                              [_date(report["at"])]]),
            _write(103, 9, 0, coverage),
        ])
        if report.get("stores"):
            requests.extend(map_requests(report["stores"], self.map_rows))
        self.request("POST", ":batchUpdate", json={"requests": requests})


def map_requests(stores, grid_rows):
    rows = [MAP_HEADER]
    for shop in stores:
        if not shop["products"]:
            rows.append([shop["store"], None, None, "No confirmed observations yet"] + [None]*5)
        for item in shop["products"]:
            rows.append([shop["store"], ", ".join(item["picks"]) or None, item["sku"], item["pair"],
                         item["sizes"], item["price"], item["status"], _date(item["at"]), item["url"]])
    n = max(grid_rows, len(rows), 100)
    width = len(MAP_HEADER)
    requests = []
    if not grid_rows:
        requests.append({"addSheet":{"properties":{"sheetId":MAP_ID,"title":MAP_TITLE,"index":1,
                         "gridProperties":{"rowCount":n,"columnCount":width,
                                           "frozenRowCount":1,"frozenColumnCount":1}}}})
        for i,pixels in enumerate((220,130,135,300,340,115,155,165,240)):
            requests.append({"updateDimensionProperties":{
                "range":{"sheetId":MAP_ID,"dimension":"COLUMNS","startIndex":i,"endIndex":i+1},
                "properties":{"pixelSize":pixels},"fields":"pixelSize"}})
        for area, fmt in (
            ({"endRowIndex":1}, {"textFormat":{"bold":True},
             "backgroundColor":{"red":.94,"green":.95,"blue":.96}}),
            ({"startRowIndex":1,"startColumnIndex":1,"endColumnIndex":2},
             {"textFormat":{"bold":True,"foregroundColor":{"red":.02,"green":.38,"blue":.29}}}),
            ({"startRowIndex":1,"startColumnIndex":5,"endColumnIndex":6},
             {"numberFormat":{"type":"NUMBER","pattern":"0.00"}}),
        ):
            requests.append({"repeatCell":{"range":{"sheetId":MAP_ID,**area},
                "cell":{"userEnteredFormat":fmt},"fields":"userEnteredFormat"}})
        requests.append({"setBasicFilter":{"filter":{"range":{"sheetId":MAP_ID,"startRowIndex":0,
                         "startColumnIndex":0,"endColumnIndex":width}}}})
    elif n > grid_rows:
        requests.append({"appendDimension":{"sheetId":MAP_ID,"dimension":"ROWS","length":n-grid_rows}})
    requests.append(_write(MAP_ID, 0, 0, rows, height=n, width=width))
    requests.append({"repeatCell":{"range":{"sheetId":MAP_ID,"endRowIndex":len(rows)},
                     "cell":{"userEnteredFormat":{"wrapStrategy":"WRAP","verticalAlignment":"MIDDLE"}},
                     "fields":"userEnteredFormat.wrapStrategy,userEnteredFormat.verticalAlignment"}})
    requests.append({"autoResizeDimensions":{"dimensions":{"sheetId":MAP_ID,"dimension":"ROWS",
                     "startIndex":0,"endIndex":len(rows)}}})
    return requests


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


def _write(sheet, row, col, rows, *, height=None, width=None):
    return {"updateCells": {
        "range": {"sheetId": sheet, "startRowIndex": row, "endRowIndex": row + (height or len(rows)),
                  "startColumnIndex": col, "endColumnIndex": col + (width or len(rows[0]))},
        "rows": [{"values": [_cell(value) for value in line]} for line in rows],
        "fields": "userEnteredValue",
    }}
