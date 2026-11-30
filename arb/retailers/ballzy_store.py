"""Read the public feed behind Ballzy Estonia's Saadavus product panel."""
from __future__ import annotations

import re
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

from .base import PoliteFetcher
from .ballzy import BASE

BRANCHES = {
    "ballzy-lab": "Ballzy LAB",
    "ballzy-ulemiste": "Ballzy Ülemiste Keskus",
    "ballzy-ice-viru": "Ballzy Ice Viru",
}
KEY_PATTERN = r"^[a-z0-9][a-z0-9-]{1,159}$"
EU_SIZE_PATTERN = r"^[1-9][0-9](?:\.[0-9]{1,2}| [12]/[23])?$"


def parse_availability(payload: object) -> dict[str, set[str]]:
    """Branch ID to EU sizes. An omitted branch is unknown, an empty row is out."""
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("Ballzy availability response contains an error")
    try:
        items = payload["data"]["products"]["items"]
        if not isinstance(items, list) or len(items) != 1:
            raise ValueError("Expected exactly one Ballzy product")
        rows = items[0]["availability"]
    except (KeyError, TypeError) as exc:
        raise ValueError("Ballzy availability response is missing its product rows") from exc
    if not isinstance(rows, list) or not rows:
        raise ValueError("Ballzy returned no availability rows")
    branch_ids = {name: branch_id for branch_id, name in BRANCHES.items()}
    branches = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            raise ValueError("Ballzy returned a malformed branch")
        branch_id = branch_ids.get(row["name"])
        if branch_id is None:
            continue
        sizes = row.get("sizes")
        available = row.get("available")
        if (branch_id in branches or not isinstance(sizes, list)
                or not isinstance(available, bool) or available != bool(sizes)
                or any(not isinstance(size, str) or not re.fullmatch(EU_SIZE_PATTERN, size)
                       for size in sizes)):
            raise ValueError(f"Ballzy returned ambiguous sizes for {branch_id}")
        branches[branch_id] = set(sizes)
    return branches


async def branch_availability(fetcher: PoliteFetcher, key: str, started_at: datetime
                              ) -> tuple[datetime, dict[str, set[str]]]:
    if not re.fullmatch(KEY_PATTERN, key):
        raise ValueError("Invalid Ballzy product key")
    url = f"{BASE}/api/product/availability?key={key}"
    response = await fetcher.get_response(url)
    if response is None or str(response.url) != url:
        raise ValueError("Ballzy availability request failed or changed identity")
    try:
        response_date = parsedate_to_datetime(response.headers["Date"])
        age = int(response.headers.get("Age", "0"))
        if age < 0 or response_date.tzinfo is None:
            raise ValueError("Invalid response age")
        observed_at = min(started_at - timedelta(seconds=age), response_date)
    except (KeyError, ValueError, OverflowError) as exc:
        raise ValueError("Ballzy availability response has no usable timestamp") from exc
    return observed_at, parse_availability(response.json())
