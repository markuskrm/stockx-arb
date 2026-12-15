"""Additional branch checks. Storefront interest alone is never pickup stock."""
import asyncio
import math
import re
from datetime import timedelta
from email.utils import parsedate_to_datetime

from .matching import normalize_style_code
from .models import utcnow
from .retailers.rademar import API, _guest_price


async def _read(fetcher, path):
    url = API + "/api/" + path
    started = utcnow()
    response = await fetcher.get_response(url)
    if response is None or str(response.url) != url:
        raise ValueError("Missing or redirected stock data")
    date = parsedate_to_datetime(response.headers["Date"])
    age = int(response.headers.get("Age", 0))
    if date.tzinfo is None or age < 0:
        raise ValueError("Missing observation time")
    return min(date, started - timedelta(seconds=age)), response.json()


def physical_stores(shops):
    result = {}
    for shop in shops:
        if shop.get("is_physical_store") is not True or shop.get("enabled") != 1:
            continue
        key = shop["id"]
        if type(key) is not int or key in result or not shop["city"] or not shop["title"]:
            raise ValueError("Ambiguous Rademar branch")
        result[key] = f"Rademar {shop['city']} · {shop['title']}"
    if not result:
        raise ValueError("No physical stores")
    return result


def rademar_stock(sku, product, rows, stores):
    if (product.get("hidden") or product.get("archived_at")
            or normalize_style_code(product["product_code"]) != normalize_style_code(sku)):
        raise ValueError("Product identity changed")
    price = _guest_price(product["prices"])
    if not price or not math.isfinite(price):
        raise ValueError("Missing retail price")
    ids = {}
    for v in product["variations"]:
        if v.get("type") == "size" and v.get("enabled") == 1:
            label = str(v["value"]).strip()
            if label in ids or type(v["id"]) is not int:
                raise ValueError("Ambiguous Rademar variation")
            ids[label] = v["id"]
    seen, units = {}, {}
    for row in rows:
        shop = row["shop_id"]
        if type(shop) is not int or shop not in stores:
            continue
        v, qty = row["variation"], row["quantity"]
        size = str(v["value"]).strip()
        if size not in ids or v.get("type") != "size":
            continue
        visited = seen.setdefault(size, set())
        if (v["id"] != ids[size] or shop in visited or type(qty) is not int or qty < 0):
            raise ValueError("Conflicting quantity evidence")
        visited.add(shop)
        if qty:
            units.setdefault(size, {})[stores[shop]] = qty
    # Some feeds omit zero rows. Only an exhaustive negative proves loss.
    for size, visited in seen.items():
        if visited == stores.keys():
            units.setdefault(size, {})
    return units, dict.fromkeys(units, price)


async def rademar_batch(fetcher, pairs, cap, timeout):
    results = {}
    if not pairs or not cap:
        return results
    async with asyncio.timeout(timeout):
        try:
            shop_at, shops = await _read(fetcher, "shops?lang=et")
            if not timedelta() <= utcnow() - shop_at <= timedelta(days=1):
                return results
            stores = physical_stores(shops)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
            return results
        for slug, sku in pairs[:cap]:
            if not re.fullmatch(r"[a-z0-9-]{3,80}", slug):
                continue
            results[slug] = (None, {}, {})
            try:
                at, data = await _read(fetcher, f"products/{slug}?variations=true&lang=et")
                checked, rows = await _read(fetcher, f"products/{slug}/quantities?lang=et")
                results[slug] = (min(at, checked).isoformat(), *rademar_stock(sku, data, rows, stores))
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                continue
    return results
