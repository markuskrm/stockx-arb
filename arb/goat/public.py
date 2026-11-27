"""Public EE highest-offer diagnostics. Never a scanner/alert quote source.

Observed GOAT Make Offer request, 2026-10-28. Its USD field is distinct
from the display currency, purchase asks and last sale. The VPS currently
receives 403; blocked/malformed/stale responses must never mean no offers.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import httpx

from ..config import PROJECT_ROOT
from ..stockx.client import CrossProcessThrottle

ENDPOINT = "https://www.goat.com/web-api/v1/highest_offers"
MAX_SOURCE_AGE = timedelta(minutes=5)


class PublicOfferError(RuntimeError):
    """Unknown/unavailable, not a confirmed absence of offers."""


@dataclass(frozen=True)
class PublicOffer:
    size: str
    amount_usd_cents: int


@dataclass(frozen=True)
class PublicOffersSnapshot:
    product_id: str
    fetched_at: datetime
    source_date: datetime
    source_url: str
    offers: tuple[PublicOffer, ...]
    country_code: str = "EE"
    currency: str = "USD"


def parse_public_offers(raw: object) -> tuple[PublicOffer, ...]:
    """Read only the USD Top Offer field. No fallback to any other amount."""
    if not isinstance(raw, list):
        raise PublicOfferError("unexpected highest-offers response; offers UNKNOWN")
    offers = {}
    for row in raw:
        if not isinstance(row, dict):
            raise PublicOfferError("invalid offer row; offers UNKNOWN")
        size = row.get("size")
        if (isinstance(size, bool) or not isinstance(size, (int, float))
                or not math.isfinite(size) or size <= 0):
            raise PublicOfferError("invalid US size; offers UNKNOWN")
        key = f"{size:g}"
        price = row.get("offerAmountCents")
        if not isinstance(price, dict):
            raise PublicOfferError("missing offer price; offers UNKNOWN")
        cents = price.get("amountUsdCents")
        if (price.get("currency") not in ("EUR", "USD")
                or isinstance(cents, bool) or not isinstance(cents, int) or cents <= 0):
            raise PublicOfferError("missing valid USD Top Offer; offers UNKNOWN")
        if key in offers:
            raise PublicOfferError("ambiguous duplicate size; offers UNKNOWN")
        offers[key] = PublicOffer(size=key, amount_usd_cents=cents)
    return tuple(offers.values())


class PublicOfferClient:
    """One honest public GET, EE fixed. No login, proxy, retries or fallback."""

    def __init__(self):
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(20, connect=10),
            follow_redirects=False, headers={"Accept": "application/json",
                "User-Agent": "stockx-arb/0.1 (public EE offer diagnostic)"})
        self._throttle = CrossProcessThrottle(
            str(PROJECT_ROOT / ".goat_public_ratelimit"), 1.1)

    async def close(self):
        await self._http.aclose()

    async def fetch(self, product_id: str) -> PublicOffersSnapshot:
        if not re.fullmatch(r"[1-9]\d{0,17}", product_id):
            raise PublicOfferError("expected an exact numeric GOAT product template ID")
        await self._throttle.wait_turn()
        try:
            response = await self._http.get(ENDPOINT,
                params={"productTemplateId": product_id, "countryCode": "EE"})
        except httpx.HTTPError:
            raise PublicOfferError("GOAT connection failed; offers UNKNOWN") from None
        if response.status_code != 200:
            raise PublicOfferError(f"GOAT HTTP {response.status_code}; offers UNKNOWN")
        if response.headers.get("content-type", "").split(";", 1)[0].strip() != "application/json":
            raise PublicOfferError("GOAT did not return JSON; offers UNKNOWN")
        now = datetime.now(timezone.utc)
        try:
            source_date = parsedate_to_datetime(response.headers.get("date", ""))
            if source_date.tzinfo is None:
                raise ValueError("no timezone")
            age = int(response.headers.get("age", "0"))
            if (age < 0 or age > MAX_SOURCE_AGE.total_seconds()
                    or not -timedelta(seconds=60) <= now - source_date <= MAX_SOURCE_AGE):
                raise ValueError("stale")
            offers = parse_public_offers(response.json())
        except (ValueError, TypeError, OverflowError):
            raise PublicOfferError("unreadable/stale GOAT response; offers UNKNOWN") from None
        return PublicOffersSnapshot(product_id=product_id, fetched_at=now,
            source_date=source_date, source_url=str(response.request.url), offers=offers)
