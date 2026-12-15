"""Sneakersnstuff (sneakersnstuff.com) — Tier 3. Shopify storefront.

Verified 2026-07-27:
- robots.txt: Crawl-delay 10 (the polite fetcher enforces it), standard
  Shopify disallows only (cart/checkout/filtered collections).
- Product pages ship JSON-LD with PER-SIZE offers: sku "HF6881-900-7"
  (style code + US size), gtin12 per size, EUR price, availability per size.
- Style code also sits in the product handle (nike-clogposite-hf6881-900).
- Catalog via /sitemap_products_N.xml; fresh discounts via the sale
  collection page(s) configured in `categories`.
"""
from __future__ import annotations

import html as html_mod
import json
import logging
import math
import re
from typing import Optional

from ..matching import style_code_candidates_from_sku
from ..product_codes import sport_color
from ..models import Product, RetailSize
from .base import RetailerScraper

log = logging.getLogger(__name__)

BASE = "https://www.sneakersnstuff.com"
_SLUG_RE = r"https://www\.sneakersnstuff\.com/products/([a-z0-9\-]{3,120})$"
_JSONLD_RE = re.compile(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', re.S | re.I)
_HANDLE_RE = re.compile(r'href="[^"]*/products/([a-z0-9\-]{3,120})"')
_US_SUFFIX_RE = re.compile(r"[-_](\d{1,2}(?:\.5)?)$")


class SnsScraper(RetailerScraper):
    name = "sns"

    async def scan(self) -> list[Product]:
        # fresh: configured collections (e.g. /collections/sale), paginated —
        # markdowns are where the money is, so we want all of them, not page 1
        fresh: list[str] = []
        for category in self.cfg.categories:
            for page in range(1, self.cfg.max_pages + 1):
                url = f"{BASE}{category}" + (f"?page={page}" if page > 1 else "")
                html = await self.fetcher.get(url)
                if not html:
                    break
                found = _HANDLE_RE.findall(html)
                new = [h for h in found if h not in fresh]
                fresh.extend(new)
                if not new:          # pagination exhausted (or repeating)
                    break
        fresh = list(dict.fromkeys(fresh))

        # Shopify's paginated product sitemaps 400 without the ?from=&to=
        # params — always take their URLs (entity-escaped) from the index
        index = await self.fetcher.get(f"{BASE}/sitemap.xml") or ""
        sitemaps = [html_mod.unescape(u)
                    for u in re.findall(r"<loc>([^<]*sitemap_products[^<]*)</loc>",
                                        index)]
        backlog = await self.cached_sitemap_slugs(sitemaps, _SLUG_RE)
        backlog = [s for s in backlog if self.slug_wanted(s)]
        rotation = self.rotation_slice(backlog, self.cfg.sitemap_slice_per_scan)

        products, seen = [], set()
        for handle in fresh + rotation:
            if handle in seen:
                continue
            seen.add(handle)
            p = await self._fetch_product(handle)
            if p is not None:
                products.append(p)
        log.info("sns: %d fresh + %d rotation handles -> %d products",
                 len(fresh), len(rotation), len(products))
        return products

    async def enrich(self, product: Product) -> Optional[Product]:
        return await self._fetch_product(product.url.rsplit("/", 1)[-1])

    async def _fetch_product(self, handle: str) -> Optional[Product]:
        html = await self.fetcher.get(f"{BASE}/products/{handle}")
        if not html:
            return None
        node = self._jsonld_product(html)
        if node is None:
            return None

        offers = node.get("offers") or []
        if isinstance(offers, dict):
            offers = [offers]
        parent_sku = str(node.get("sku") or "")
        parent = re.fullmatch(r"([A-Z]{2}\d{4}[-_]\d{3})(?:[-_]W?\d{1,2}(?:\.5)?)?", parent_sku, re.I)
        sizes: list[RetailSize] = []
        for offer in offers:
            sku = str(offer.get("sku") or "")
            if parent and sku and not re.fullmatch(
                    re.escape(parent[1]) + r"[-_]W?\d{1,2}(?:\.5)?Y?", sku, re.I):
                continue
            m = _US_SUFFIX_RE.search(sku)
            womens = re.fullmatch(r"(?:[A-Z]{2}\d{4}|\d{6})[-_]\d{3}[-_]W(\d{1,2}(?:\.5)?)", sku, re.I)
            us = womens[1] + "W" if womens else (m.group(1) if m else None)
            try:
                price = float(offer.get("price"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(price) or price <= 0:
                continue
            in_stock = "instock" in str(offer.get("availability", "")).lower()
            sizes.append(RetailSize(
                label=us or str(offer.get("name") or "?").rsplit("-", 1)[-1].strip(),
                system="US",
                us_size=us,
                ean=str(offer.get("gtin12") or offer.get("gtin13") or "") or None,
                in_stock=in_stock,
                price=price, currency=str(offer.get("priceCurrency") or "EUR"),
            ))
        if not sizes:
            return None
        buyable = [s for s in sizes if s.in_stock] or sizes
        cheapest = min(buyable, key=lambda s: s.price)

        style = None
        if parent_sku:
            candidates = style_code_candidates_from_sku(parent_sku.replace("-", "_"))
            style = candidates[0] if candidates else None
        if not style:
            m = re.search(r"([a-z]{1,3}\d{4,6}-\d{3})$", handle)
            style = m.group(1).upper() if m else None

        brand = node.get("brand")
        if isinstance(brand, dict):
            brand = brand.get("name")
        if parent_sku and str(brand).lower() in ("puma", "saucony"):
            # A two-digit color can precede a two-digit size. Derive the
            # complete parent directly instead of stripping both as sizes.
            parts = parent_sku.upper().replace("-", "_").split("_")
            full = sport_color(str(brand) + " footwear", "_".join(parts[:2]))
            if full and (len(parts) == 2 or (len(parts) == 3 and _US_SUFFIX_RE.search(parent_sku))):
                style = full

        return Product(
            retailer=self.name,
            name=str(node.get("name") or handle).strip(),
            brand=brand,
            style_code=style,
            url=f"{BASE}/products/{handle}",
            price=cheapest.price,
            currency=cheapest.currency,
            sizes=sizes,
            in_stock=any(s.in_stock for s in sizes),
            price_verified=True,
        )

    @staticmethod
    def _jsonld_product(html: str) -> Optional[dict]:
        for m in _JSONLD_RE.finditer(html):
            try:
                data = json.loads(m.group(1).strip())
            except json.JSONDecodeError:
                continue
            nodes = data if isinstance(data, list) else [data]
            for node in nodes:
                if isinstance(node, dict) and node.get("@type") == "Product":
                    return node
        return None
