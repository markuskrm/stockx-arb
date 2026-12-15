"""Optional, paginated StockX seller reconciliation. GET is the only seller operation."""
import asyncio
import logging
import math

from .config import Secrets, load_config
from .models import utcnow
from .stockx.auth import TokenManager
from .stockx.client import StockXClient

log = logging.getLogger(__name__)


async def read_listings(client):
    records = {}
    at = utcnow().isoformat()
    for page in range(1, 21):
        data = await client.get("/selling/listings", {
            "pageNumber": page, "pageSize": 100, "listingStatuses": "ACTIVE,MATCHED"})
        if (not isinstance(data, dict) or data.get("pageNumber") != page
                or type(data.get("hasNextPage")) is not bool
                or not isinstance(data.get("listings"), list)
                or (data["hasNextPage"] and not data["listings"])):
            raise ValueError("Incomplete StockX listing page")
        for r in data["listings"]:
            lid, vid, status = r["listingId"], r["variant"]["variantId"], r["status"]
            if (not all(isinstance(v, str) and v for v in (lid, vid))
                    or lid in records or status not in ("ACTIVE", "MATCHED")):
                raise ValueError("Ambiguous StockX listing")
            amount = None
            if r.get("currencyCode") == "EUR" and not isinstance(r.get("amount"), bool):
                value = float(r.get("amount") or 0)
                amount = value if math.isfinite(value) and value > 0 else None
            records[lid] = dict(variant=vid, status=status, amount=amount)
        if not data["hasNextPage"]:
            if str(data.get("count", len(records))) != str(len(records)):
                raise ValueError("StockX listing count changed during pagination")
            return dict(status="verified", at=at, items=list(records.values()))
    raise ValueError("Too many listing pages")


async def reconcile(db, enabled):
    if not enabled:
        return {"status": "off"}
    secrets = Secrets()
    if not secrets.stockx_configured:
        return {"status": "unconfigured"}
    client = StockXClient(TokenManager(secrets, db), db, load_config().stockx)
    try:
        return await asyncio.wait_for(read_listings(client), 30)
    except Exception as exc:
        log.warning("Ghost account read incomplete (%s)", type(exc).__name__)
        return {"status": "unknown"}
    finally:
        await client.close()
