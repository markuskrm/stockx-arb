"""Independent daily ECB reference rate. Never send Packet credentials here."""
from datetime import date, datetime, timezone
from xml.etree import ElementTree as ET

import httpx


URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
NS = "{http://www.ecb.int/vocabulary/2002-08-01/eurofxref}"


def parse_daily(data: bytes, today: date) -> tuple[float, date]:
    if len(data) > 65536 or b"<!DOCTYPE" in data:
        raise ValueError("unexpected ECB document")
    root = ET.fromstring(data)
    [daily] = root.findall(f"{NS}Cube/{NS}Cube[@time]")
    published = date.fromisoformat(daily.get("time", ""))
    # Allow weekends and long holiday weekends, never an old or future feed.
    if not 0 <= (today - published).days <= 4:
        raise ValueError("invalid ECB reference date")
    [usd] = daily.findall(f"{NS}Cube[@currency='USD']")
    dollars_per_euro = float(usd.get("rate", ""))
    if not 0.5 < dollars_per_euro < 2:
        raise ValueError("invalid ECB USD rate")
    return 1 / dollars_per_euro, published


async def fetch_daily() -> tuple[float, date]:
    async with httpx.AsyncClient(timeout=6) as client:
        response = await client.get(URL)
        response.raise_for_status()
        return parse_daily(response.content, datetime.now(timezone.utc).date())
