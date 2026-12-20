"""Exact-size branch availability from Sportland's public pickup data."""
from __future__ import annotations

import json
import math
import re
from datetime import timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote

from ..matching import style_ids_match
from ..models import utcnow

_KEY = re.compile(r"^[a-z0-9_\-]{3,160}$")
_PICKUP_FIELDS = """
    sku url_key
    price { minimalPrice { amount { value currency } } maximalPrice { amount { value currency } } }
    ... on ConfigurableProduct {
      configurable_options { attribute_code values { label value_index } }
      variants { product {
        sku footwear_size stock_status
        price { maximalPrice { amount { value currency } } }
        assigned_sources { source_code available_qty status name city }
      } }
    }
"""


def _price(product):
    prices = []
    for field in ("minimalPrice", "maximalPrice"):
        amount = (((product.get("price") or {}).get(field) or {}).get("amount") or {})
        price = amount.get("value")
        if (amount.get("currency") == "EUR" and isinstance(price, (int, float))
                and not isinstance(price, bool) and math.isfinite(price) and price > 0):
            prices.append(float(price))
    return max(prices, default=None)


def parse_pickup(payload, slug, sku, *, include_shelf_signals=False, approved_only=False):
    """Map exact size to pickup branch names and the displayed EUR price."""
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("Sportland pickup query failed")
    try:
        items = payload["data"]["products"]["items"]
        if len(items) != 1:
            raise ValueError("Expected one exact Sportland product")
        product = items[0]
        if product.get("url_key") != slug or not style_ids_match(sku, product.get("sku")):
            raise ValueError("Sportland returned a different product")
        sizes = [item for item in product["configurable_options"]
                 if item["attribute_code"] == "footwear_size"]
        if len(sizes) != 1:
            raise ValueError("Sportland footwear option missing or ambiguous")
        by_option = {str(option["value_index"]): str(option["label"]).strip()
                     for option in sizes[0]["values"]}
        if len(by_option) != len(sizes[0]["values"]):
            raise ValueError("Duplicate Sportland size option")
        storefront_price = _price(product)
        amounts, branches = {}, {}
        seen = set()
        for entry in product["variants"]:
            variant = entry["product"]
            size = by_option.get(str(variant.get("footwear_size")))
            if not size:
                continue
            if size in seen:
                raise ValueError("Sportland returned duplicate size variants")
            seen.add(size)
            amounts[size] = _price(variant) or storefront_price
            sources = variant.get("assigned_sources")
            status = variant.get("stock_status")
            if not isinstance(sources, list) or status not in ("IN_STOCK", "OUT_OF_STOCK"):
                continue  # Unknown, never a confirmed sellout.
            available = {}
            for source in sources:
                name, code = source.get("name"), source.get("source_code")
                if not isinstance(name, str) or not re.fullmatch(r"\d{4,7}", str(code)):
                    continue
                if not name.lower().startswith(("sportland ", "outlet ", "kuressaare ")):
                    continue
                if not source.get("city"):
                    continue
                if approved_only:
                    from ..ghost_stores import approved_source
                    name = approved_source(code, name)
                    if not name:
                        continue
                if isinstance(source["available_qty"], bool):
                    raise ValueError("Invalid Sportland quantity")
                quantity = float(source["available_qty"])
                enabled = str(source["status"])
                if not math.isfinite(quantity) or enabled not in ("0", "1"):
                    raise ValueError("Invalid Sportland source status or quantity")
                # Only the research board may inspect a positive source behind
                # a web sellout. This never signifies a reservable pickup.
                if (status == "IN_STOCK" or include_shelf_signals) and enabled == "1" and quantity > 0:
                    available[name] = max(available.get(name, 0), int(quantity))
            branches[size] = {name: count for name, count in sorted(available.items()) if count >= 1}
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("Sportland pickup response is incomplete") from exc
    return branches, amounts


async def pickup_batch(fetcher, products, *, include_shelf_signals=False, approved_only=False,
                       outlet=False, research=None):
    """One storefront request, verified independently for each requested SKU."""
    if not products or any(not _KEY.fullmatch(slug) for slug in products):
        raise ValueError("Invalid Sportland product URL key")
    started = utcnow()
    keys = ",".join(json.dumps(slug) for slug in products)
    db = getattr(fetcher, "db", None)
    share = (not outlet and approved_only
             and getattr(db, "share_sportland_pickups", False) is True)
    fields = _PICKUP_FIELDS
    if share:
        # Keep sourcing's price fields, and check the actual selling price on
        # the individual variant for alerts. The parent minimum can be cheaper.
        fields = fields.replace("sku url_key", "sku url_key stock_status").replace(
            "sku footwear_size stock_status", """sku footwear_size stock_status
        price_range { minimum_price { final_price { value currency }
                                      regular_price { value currency } } }""")
    query = (f"{{ products(filter: {{url_key: {{in: [{keys}]}}}}, pageSize: {len(products)}) "
             f"{{ items {{ {fields} }} }} }}")
    host = "outlet.sportland.ee" if outlet else "sportland.ee"
    url = f"https://{host}/graphql?query=" + quote(query)
    response = await fetcher.get_response(url)
    if response is None:
        raise ValueError("Sportland pickup request unavailable")
    date = parsedate_to_datetime(response.headers["Date"])
    age = int(response.headers.get("Age", "0"))
    if date.tzinfo is None or age < 0:
        raise ValueError("Invalid Sportland response age")
    observed_at = min(started - timedelta(seconds=age), date)
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("errors"):
        raise ValueError("Sportland pickup query failed")
    items = payload["data"]["products"]["items"]
    by_slug = {}
    duplicates = set()
    for item in items:
        slug = item.get("url_key")
        if slug in by_slug:
            duplicates.add(slug)
        by_slug[slug] = item
    if (share and response.status_code == 200 and str(response.url) == url and not response.history
            and date <= utcnow()+timedelta(seconds=5)):
        from ..sportland_pickup import publish
        publish(db, products, by_slug, duplicates, observed_at.timestamp())
    results = {}
    for slug, sku in products.items():
        if slug not in by_slug or slug in duplicates:
            continue
        one = {"data": {"products": {"items": [by_slug[slug]]}}}
        try:
            results[slug] = observed_at.isoformat(), *parse_pickup(
                one, slug, sku, include_shelf_signals=include_shelf_signals, approved_only=approved_only)
            if research is not None:
                research[slug] = observed_at.isoformat(), *parse_pickup(one, slug, sku)
        except ValueError:
            continue
    return results


async def pickup_and_price(fetcher, slug, sku):
    result = await pickup_batch(fetcher, {slug: sku})
    if slug not in result:
        raise ValueError("Sportland did not return a verifiable pickup response")
    return result[slug]
