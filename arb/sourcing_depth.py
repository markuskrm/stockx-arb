"""Fetch only price levels corroborated by the independent seller quote."""
from datetime import timedelta
from decimal import Decimal
from email.utils import parsedate_to_datetime
import logging
import re
from urllib.parse import urlsplit

from .goat.client import ALIAS_EU, ALIAS_GOOD_BOX, ALIAS_NEW, PacketResponse
from .models import utcnow
from .sourcing_market import recent
from .sourcing_plan import Depth, Level

log = logging.getLogger(__name__)


def parse_book(response, quote, now):
    if not isinstance(response, PacketResponse) or not recent(quote.at, now, 5):
        return None
    age = int(response.age)
    if age < 0:
        return None
    at = min(response.received_at - timedelta(seconds=age), parsedate_to_datetime(response.date))
    if (not recent(parsedate_to_datetime(response.date), now, 5)
            or not recent(at, now, 5) or not recent(response.received_at, now, 5)):
        return None
    if quote.venue == "StockX":
        rows = response.body["data"]["product"]["variants"]
        matches = [r for r in rows if r["id"] == quote.key.removeprefix("StockX:")]
        if len(matches) != 1 or matches[0].get("hidden") is not False:
            return None
        levels = [e["node"] for e in matches[0]["market"]["priceLevels"]["edges"]]
        amount, count, factor = "amount", "count", 1
    else:
        levels = response.body["product_offer_counts"]
        amount, count, factor = "price_cents", "count", 100
    bids = []
    for row in levels:
        value, qty = str(row[amount]), str(row[count])
        pattern = r"-?\d{1,9}(?:\.\d{1,2})?" if factor == 1 else r"\d{1,11}"
        if not re.fullmatch(pattern, value) or not re.fullmatch(r"[1-9]\d{0,6}", qty):
            return None
        price = Decimal(value) / factor
        if price <= 0:
            continue  # Some regional StockX levels are negative after adjustments.
        if bids and bids[-1].price <= price:
            return None
        bids.append(Level(price=price, quantity=int(qty)))
    if not bids or bids[0].price != Decimal(str(quote.price)):
        return None
    return Depth(key=quote.key, currency=quote.currency, region="EE", observed_at=at, bids=bids)


async def fetch_book(client, quote):
    slug = urlsplit(quote.url).path.rstrip("/").split("/")[-1]
    if not re.fullmatch(r"[a-zA-Z0-9-]+", slug) or slug == "search":
        return None
    if quote.venue == "StockX":
        path = "/v1/stockx/asks"
        params = dict(id=slug, countryCode="EE", currencyCode="EUR", type="BID", isVariant="false")
    else:
        path = "/v1/alias/offers"
        params = dict(slug=slug, size=quote.key.rsplit(":", 1)[-1],
                      product_condition=ALIAS_NEW, packaging_condition=ALIAS_GOOD_BOX, region=ALIAS_EU)
    response = await client.get(path, params, include_metadata=True)
    return parse_book(response, quote, utcnow())


async def check_depth(board, goat):
    if not goat or not goat.active or not board.cfg.sourcing.depth_checks:
        return
    wanted = {}
    for key, row in board.rows.items():
        if not any((o["quantity"] or 1) > 1 for o in row["offers"]):
            continue
        if not goat.operations.allowed([row["sku"]]):
            continue
        for offer in row["offers"]:
            if (offer["quantity"] or 1) < 2 or offer["promotion"]:
                continue
            for q in board.quotes[key]:
                if (q.key in offer["eligible"] and not q.levels(board.depth, utcnow(), 1)[1]
                        and recent(q.at, utcnow(), 5)
                        and q.price and q.ceiling(board.cfg) >= offer["cost"]):
                    wanted[q.key] = (q.ceiling(board.cfg) - offer["cost"], q)
    for _, q in sorted(wanted.values(), key=lambda item: -item[0])[:board.cfg.sourcing.depth_checks]:
        try:
            book = await fetch_book(goat.client, q)
            if book:
                board.depth[q.key] = book
                board.counts["books_matched"] += 1
            else:
                board.counts["books_unknown"] += 1
        except Exception as exc:
            board.counts["books_unknown"] += 1
            log.warning("Sourcing depth unavailable on %s (%s)", q.venue, type(exc).__name__)
            break
