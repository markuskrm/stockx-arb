"""Rademar (rademar.ee) — Tier 1, Estonia. React SPA storefront over an open
JSON API at api.rademar.ee.

Verified 2026-07-27:
- api.rademar.ee/robots.txt allows everything except list-filter params
  (page=, brands=, sizes=, ...) and advertises product + category sitemaps.
- GET /api/products/{slug}?variations=true returns the full product: title,
  product_code (the manufacturer style code, e.g. M9160C), brands[],
  categories[] (meeste-/naiste- prefix = gender), prices[] with types
  default / client_extra (loyalty, ignore) / sale, and variations[] with the
  EU size in `value`, an `in_stock` flag, and the EAN barcode per size.
- GET /api/products/{slug}/quantities gives per-shop stock counts per
  variation — used at alert time to confirm the size is really available.
"""
from __future__ import annotations

import json
import math
from typing import Optional

from ..models import Product, RetailSize
from .base import RetailerScraper

API = "https://api.rademar.ee"
SITE = "https://www.rademar.ee"
SITEMAPS = [f"{API}/google/product_sitemap.xml"]
_SLUG_RE = r"https://www\.rademar\.ee/toode/([a-z0-9\-]{3,80})$"


def _guest_price(prices: list[dict]) -> Optional[float]:
    """Lowest price a walk-in customer actually pays: sale beats default;
    client_extra is loyalty-card pricing and is ignored."""
    values = [p["value"] for p in prices if p.get("type") in ("default", "sale")
              and type(p.get("value")) in (float, int) and math.isfinite(p["value"])
              and p["value"] > 0]
    return min(values) if values else None


class RademarScraper(RetailerScraper):
    name = "rademar"

    async def scan(self) -> list[Product]:
        return [p async for p in self.iter_catalog()]

    async def iter_catalog(self):
        backlog = await self.cached_sitemap_slugs(SITEMAPS, _SLUG_RE)
        backlog = [s for s in backlog if self.slug_wanted(s)]
        rotation = self.rotation_slice(backlog, self.cfg.sitemap_slice_per_scan)
        for slug in rotation:
            product = await self._fetch_product(slug)
            if product is not None:
                yield product

    async def _fetch_product(self, slug: str) -> Optional[Product]:
        raw = await self.fetcher.get(
            f"{API}/api/products/{slug}?variations=true&lang=et")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict) or data.get("hidden") or data.get("archived_at"):
            return None

        price = _guest_price(data.get("prices") or [])
        if price is None or price <= 0:
            return None

        style = (data.get("product_code") or "").strip().upper() or None
        brands = data.get("brands") or []
        regular = _guest_price([p for p in data.get("prices") or [] if p.get("type") == "default"])

        sizes = []
        for v in data.get("variations") or []:
            if v.get("type") != "size" or v.get("enabled") not in (True, 1):
                continue
            sizes.append(RetailSize(
                label=str(v.get("value") or "").strip(),
                system="EU",               # rademar lists EU sizes
                ean=str(v.get("ean") or "").strip() or None,
                in_stock=v.get("in_stock") in (1, True),
            ))

        return Product(
            retailer=self.name,
            name=(data.get("title") or slug).strip(),
            brand=brands[0]["title"] if brands else None,
            style_code=style,
            colorway=data.get("colour_name"),
            url=f"{SITE}/toode/{slug}",
            price=round(float(price), 2),
            on_sale=bool(regular and regular > price),
            list_price=regular,
            currency="EUR",
            sizes=sizes,
            in_stock=data.get("in_stock") in (1, True) and any(s.in_stock for s in sizes),
            pickup_available=True,          # physical shops in Tallinn/Tartu
            price_verified=False,           # enrich() re-checks + quantities
        )

    async def enrich(self, product: Product) -> Optional[Product]:
        """Re-fetch the product and require real quantity > 0 for each size —
        the in_stock flag alone can lag the per-shop counts."""
        slug = product.url.rsplit("/", 1)[-1]
        self.detail_errors.pop(product.url, None)
        fresh = await self._fetch_product(slug)
        if fresh is None:
            # The request goes to the API; the listing is known by its page.
            asked = f"{API}/api/products/{slug}?variations=true&lang=et"
            self.note_missing_page(asked)
            if asked in self.detail_errors:
                self.detail_errors[product.url] = self.detail_errors.pop(asked)
            return None
        return await self.confirm_quantities(fresh)

    async def confirm_quantities(self, fresh: Product) -> Optional[Product]:
        slug = fresh.url.rsplit("/", 1)[-1]
        raw = await self.fetcher.get(f"{API}/api/products/{slug}/quantities?lang=et")
        if not raw:
            return None
        try:
            rows = json.loads(raw)
            if not isinstance(rows, list) or not rows:
                return None
            qty_by_size = {}
            for row in rows:
                var = row["variation"]
                label = str(var["value"]).strip()
                if var.get("type") != "size" or type(row["quantity"]) is not int:
                    return None
                qty_by_size[label] = max(qty_by_size.get(label, 0), row["quantity"])
            for s in fresh.sizes:
                if s.in_stock:
                    s.in_stock = qty_by_size[s.label] > 0 if s.label in qty_by_size else None
                    if s.in_stock:
                        fresh.units_by_size[s.label] = qty_by_size[s.label]
            fresh.in_stock = fresh.in_stock and any(s.in_stock for s in fresh.sizes)
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        fresh.price_verified = True
        return fresh
