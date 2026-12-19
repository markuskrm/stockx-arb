"""Sportland (sportland.ee) — Tier 1, Estonia (regional Baltics chain).
ScandiPWA storefront: pages are client-rendered, but the site's own public
Magento GraphQL endpoint answers plain GET queries.

Verified 2026-07-27:
- robots.txt blocks /search and heavy filter params ("to prevent server
  overload") — we honor the spirit with batched, throttled GraphQL queries.
- Catalog discovery via the advertised sitemap (~20k product URLs like
  /product/nike_dunk_low_dv1748_601); slug_filters in config keep it to
  sneaker brands.
- products(filter:{url_key:{in:[...]}}) returns sku (= style code with
  underscores), name, stock_status, and final price — 40 products per request.
- Per-size data comes from the ConfigurableProduct variants query at enrich
  time (EU size labels, per-variant sku + stock_status).
"""
from __future__ import annotations

import json
import logging
import math
import re
import time
from typing import Optional
from urllib.parse import quote

from ..matching import style_code_candidates_from_sku
from ..product_codes import sport_color
from ..models import Product, RetailSize
from .base import RetailerScraper

log = logging.getLogger(__name__)

_SLUG_RE_TMPL = r"https://{host}/product/([a-z0-9_\-]{{3,120}})$"

_LIST_QUERY = """
{ products(filter: {url_key: {in: [%s]}}, pageSize: %d) { items {
    sku name url_key stock_status
    price_range { minimum_price { final_price { value currency }
                                  regular_price { value } } }
} } }"""

# Per-size stock IS knowable here (verified 2026-08-03), despite an earlier
# read of this API concluding otherwise. `variants { attributes }` really does
# come back null, which is what that conclusion rested on — but each CHILD
# product exposes `footwear_size` as a raw option value_index, and
# `configurable_options.values` maps value_index -> human label. Joining the
# two gives an exact size->stock table.
#
# This matters: without the join every size was marked unknown, so the scanner
# treated all of them as buyable and alerted on whichever carried the best bid.
# On the Nike Lunar Force Duckboot that meant three alerts for EU 45.5 when
# only EU 42 was in stock — the other ten sizes were OUT_OF_STOCK the whole
# time and the API had been saying so.
_DETAIL_QUERY = """
{ products(filter: {url_key: {eq: "%s"}}) { items {
    __typename sku name url_key stock_status
    price_range { minimum_price { final_price { value currency }
                                  regular_price { value } } }
    ... on ConfigurableProduct {
      configurable_options { attribute_code values { label value_index } }
      variants { attributes { code value_index label } product { sku stock_status footwear_size clothing_size } }
    }
} } }"""


def _usable_items(items, errors):
    """Keep independent results only for errors scoped to specific Magento rows."""
    if not isinstance(items, list):
        return None
    if items and not any(isinstance(i, dict) and isinstance(i.get('url_key'), str) for i in items):
        return None
    if not errors:
        return items
    if not isinstance(errors, list):
        return None
    rejected = set()
    for error in errors:
        path = error.get('path') if isinstance(error, dict) else None
        if (not isinstance(path, list) or len(path) < 3 or path[:2] != ['products', 'items']
                or type(path[2]) is not int or not 0 <= path[2] < len(items)):
            return None
        rejected.add(path[2])
    # Keep duplicate slugs ambiguous even if one of them is the failed row.
    unsafe = [items[i].get('url_key') for i in rejected if isinstance(items[i], dict)]
    return [item for i, item in enumerate(items) if i not in rejected and isinstance(item, dict)
            and isinstance(item.get('url_key'), str) and item['url_key'] not in unsafe] or None


class SportlandScraper(RetailerScraper):
    """sportland.ee by default; the LV/LT subclasses below reuse everything —
    the whole Sportland group runs one ScandiPWA platform (verified 2026-07-27)."""

    name = "sportland"
    country_code = 'EE'
    base = "https://sportland.ee"
    sitemap_path = "/media/sitemap_EE.xml"

    @property
    def detail_batch_size(self):
        return max(1, min(100, self.cfg.graphql_batch_size))

    async def _graphql(self, query: str) -> Optional[dict]:
        raw = await self.fetcher.get(f"{self.base}/graphql?query=" + quote(query))
        try:
            body = json.loads(raw) if raw else None
        except (json.JSONDecodeError, TypeError):
            body = None
        data = body.get('data') if isinstance(body, dict) else None
        products = data.get('products') if isinstance(data, dict) else None
        if self.name != 'sportland' or self.base != 'https://sportland.ee':
            return data
        items = (_usable_items(products.get('items'), body.get('errors'))
                 if isinstance(products, dict) else None)
        if items is not None:
            if body.get('errors'):
                self.fetcher.failures.append('sportland.ee: incomplete GraphQL rows skipped')
                products['items'] = items
            return data
        return None

    async def _batch_graphql(self, query):
        data = await self._graphql(query)
        if data is not None or self.name != 'sportland' or self.base != 'https://sportland.ee':
            return data
        # A failed request is one unknown batch, not evidence about the
        # individual listings. Single-product lookups use their own retries.
        # Never shorten the existing host refusal deadline.
        host = 'sportland.ee'
        from ..sportland_browser import active
        if active(self.db):
            return None
        if self.fetcher._cooldown(host) <= time.time():
            self.fetcher._note_failure(host, 'GraphQL batch unavailable')
            self.fetcher._given_up.add(host)
            self.fetcher._cooldown(host, 120)
            log.warning('Sportland batch unavailable. Holding stock and catalog work for 120s')
        return None

    async def scan(self) -> list[Product]:
        return [p async for p in self.iter_catalog()]

    async def iter_catalog(self):
        slug_re = _SLUG_RE_TMPL.format(host=re.escape(self.base.removeprefix("https://")))
        backlog = await self.cached_sitemap_slugs([self.base + self.sitemap_path],
                                                  slug_re)
        backlog = [s for s in backlog if self.slug_wanted(s)]
        budget = self.cfg.sitemap_slice_per_scan
        known = set()
        if self.db is not None:
            known = {r[0].rsplit('/', 1)[-1] for r in self.db.conn.execute(
                'SELECT url FROM retail_products WHERE retailer=?', (self.name,))}
        unseen = [slug for slug in backlog if slug not in known]
        # Reserve discovery capacity for newly published URLs while older stock
        # continues rotating. Product/size refreshes run in their own worker.
        fresh = unseen[:max(1, budget // 2)] if budget > 0 else []
        chosen = set(fresh)
        rotation = fresh + self.rotation_slice([s for s in backlog if s not in chosen],
                                               max(0, budget - len(fresh)))

        products = 0
        batch_size = max(1, self.cfg.graphql_batch_size)
        for i in range(0, len(rotation), batch_size):
            batch = rotation[i:i + batch_size]
            quoted = ",".join(f'"{s}"' for s in batch)
            data = await self._batch_graphql(_LIST_QUERY % (quoted, batch_size))
            if data is None and self.name == 'sportland':
                break
            items = (((data or {}).get("products") or {}).get("items")) or []
            for item in items:
                if not isinstance(item, dict) or item.get("url_key") not in batch:
                    continue
                p = self._product_from_item(item)
                if p is not None:
                    products += 1
                    yield p
        log.info("sportland: %d/%d slugs this scan -> %d products",
                 len(rotation), len(backlog), products)

    def _product_from_item(self, item: dict) -> Optional[Product]:
        sku = (item.get("sku") or "").strip()
        url_key = (item.get("url_key") or "").strip()
        if not sku or not url_key:
            return None
        minimum = ((item.get("price_range") or {}).get("minimum_price") or {})
        price = minimum.get("final_price") or {}
        value = price.get("value")
        if not value or value <= 0:
            return None
        regular = (minimum.get("regular_price") or {}).get("value")
        list_price = float(regular) if regular else None
        candidates = style_code_candidates_from_sku(sku)
        return Product(
            country_code=self.country_code,
            retailer=self.name,
            name=(item.get("name") or url_key).strip().title(),
            style_code=sport_color(item.get("name"), sku) or (candidates[0] if candidates else None),
            retailer_sku=sku,
            url=f"{self.base}/product/{url_key}",
            price=round(float(value), 2),
            currency=price.get("currency") or "EUR",
            sizes=[],
            in_stock=item.get("stock_status") == "IN_STOCK",
            price_verified=False,
            # Discounted stock is where nearly every real spread lives: the one
            # completed trade so far was a EUR 75.99 markdown against a EUR 176
            # bid. Reporting it lets the scanner spend its API budget there first.
            on_sale=bool(list_price and list_price > float(value) + 0.01),
            list_price=list_price,
        )

    async def enrich(self, product: Product) -> Optional[Product]:
        url_key = product.url.rsplit("/", 1)[-1]
        data = await self._graphql(_DETAIL_QUERY % url_key)
        items = (((data or {}).get("products") or {}).get("items")) or []
        if not items:
            return None
        if (len(items) != 1 or not isinstance(items[0], dict)
                or items[0].get('url_key', url_key) != url_key):
            return None
        return self._enrich_item(product, items[0])

    async def enrich_many(self, products):
        """The same per-product identity checks, one bounded GraphQL batch."""
        if not products:
            return []
        slugs = [p.url.rsplit('/', 1)[-1] for p in products]
        valid_slugs = list(dict.fromkeys(slug for slug in slugs
                            if re.fullmatch(r'[a-z0-9_-]{3,160}', slug)))
        if not valid_slugs:
            return [(p, None) for p in products]
        query = _DETAIL_QUERY.replace('filter: {url_key: {eq: "%s"}}',
            'filter: {url_key: {in: [%s]}}, pageSize: %d')
        data = await self._batch_graphql(query % (','.join(json.dumps(s) for s in valid_slugs), len(valid_slugs)))
        if data is None and self.name == 'sportland':
            # No per-product outcomes. The stock worker retains all queue entries.
            return []
        items = (((data or {}).get('products') or {}).get('items')) or []
        by_slug, ambiguous = {}, set()
        for item in items:
            if not isinstance(item, dict) or not isinstance(item.get('url_key'), str):
                continue
            slug = item.get('url_key')
            if slug in by_slug:
                ambiguous.add(slug)
            by_slug[slug] = item
        results = []
        for p, slug in zip(products, slugs):
            try:
                result = self._enrich_item(p, by_slug[slug]) if slug in by_slug and slug not in ambiguous else None
            except (ValueError, TypeError, AttributeError):
                result = None
            results.append((p, result))
        return results

    def _enrich_item(self, product, item):
        if not isinstance(item, dict):
            return None
        if item.get('stock_status') not in {'IN_STOCK', 'OUT_OF_STOCK'}:
            return None
        sku = str(item.get("sku") or "").strip()
        candidates = style_code_candidates_from_sku(sku)
        color = sport_color(item.get("name"), sku)
        if (not sku or (product.retailer_sku and sku != product.retailer_sku)
                or (product.style_code and product.style_code not in candidates
                    and not (product.retailer_sku == sku and product.style_code == color))):
            return None
        enriched = product.model_copy(deep=True)

        minimum = ((item.get("price_range") or {}).get("minimum_price") or {})
        price = minimum.get("final_price") or {}
        value = price.get("value")
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value <= 0
                or price.get("currency") != "EUR"):
            return None
        if value:
            enriched.price = round(float(value), 2)
            enriched.currency = price["currency"]
            enriched.retailer_sku = sku
            regular = (minimum.get("regular_price") or {}).get("value")
            if regular:
                enriched.list_price = float(regular)
                enriched.on_sale = float(regular) > enriched.price + 0.01

        sizes, unresolved = self._sizes_with_stock(item)
        variants = item.get("variants") or []
        in_stock_count = sum(1 for s in sizes if s.in_stock)
        parent_in_stock = item.get("stock_status") == "IN_STOCK" and bool(variants)
        if item.get('__typename') == 'SimpleProduct' and not variants:
            parent_in_stock = item.get('stock_status') == 'IN_STOCK'
            unresolved = False

        enriched.sizes = sizes
        enriched.in_stock = (parent_in_stock if item.get('__typename') == 'SimpleProduct'
                             else parent_in_stock and (in_stock_count > 0 or unresolved))
        # Only fall back to the old product-level caveat when the join actually
        # failed (a variant whose footwear_size is missing from the option map).
        # Otherwise every size below carries real, retailer-confirmed stock and
        # the scanner can name one with confidence.
        enriched.size_stock_unverified = unresolved
        if unresolved:
            enriched.stock_note = (
                f"{in_stock_count}/{len(variants)} sizes in stock — size-level "
                "stock could not be resolved for this product, CHECK the page")
        else:
            enriched.stock_note = (f"{in_stock_count}/{len(variants)} sizes "
                                   "in stock (per-size verified)")
        enriched.price_verified = True
        return enriched

    @staticmethod
    def _sizes_with_stock(item: dict) -> tuple[list[RetailSize], bool]:
        """Exact size -> stock, by joining each variant's footwear_size
        value_index against the configurable option's index -> label map.

        Returns (sizes, unresolved). `unresolved` is True when any variant
        could not be mapped to a label, which is the only case where we fall
        back to treating per-size stock as unknown — never guess which size a
        variant is.
        """
        option_maps = {}
        for opt in item.get("configurable_options") or []:
            if not isinstance(opt, dict):
                continue
            if "size" not in (opt.get("attribute_code") or ""):
                continue
            code = opt['attribute_code']
            index_to_label = {}
            for value in opt.get("values") or []:
                if not isinstance(value, dict):
                    continue
                label = str(value.get("label") or "").replace(",", ".").strip()
                index = value.get("value_index")
                if label and index is not None:
                    index_to_label[str(index)] = label
            if index_to_label:
                option_maps[code] = index_to_label

        by_label: dict[str, bool] = {}
        unresolved = False
        for variant in item.get("variants") or []:
            if not isinstance(variant, dict) or not isinstance(variant.get('product'), dict):
                unresolved = True
                continue
            child = variant.get("product") or {}
            matches = set()
            for code, options in option_maps.items():
                value = child.get(code)
                if value is None:
                    attrs = [a for a in variant.get('attributes') or []
                             if isinstance(a, dict) and a.get('code') == code]
                    if len(attrs) == 1:
                        value = attrs[0].get('value_index')
                label = options.get(str(value))
                # A single explicitly declared one-size accessory is exact;
                # never infer a numeric shoe/apparel conversion.
                if label is None and len(options) == 1 and code == 'accessories_size':
                    from ..goat.sizes import label_key
                    sole = next(iter(options.values()))
                    if label_key(sole) == 'OS':
                        label = sole
                if label is not None:
                    matches.add((label, 'EU' if code == 'footwear_size' else 'letter'))
            if len(matches) != 1:
                unresolved = True
                continue
            label, system = next(iter(matches))
            state = child.get('stock_status')
            in_stock = True if state == 'IN_STOCK' else False if state == 'OUT_OF_STOCK' else None
            if in_stock is None:
                unresolved = True
            # a label appearing twice is in stock if ANY of its variants is
            key = (label, system)
            previous = by_label.get(key, False)
            by_label[key] = (True if previous is True or in_stock is True else
                             None if previous is None or in_stock is None else False)

        if not by_label:
            # nothing joined at all: fall back to bare labels, stock unknown
            return ([RetailSize(label=lbl, system='EU' if code == 'footwear_size' else 'letter', in_stock=None)
                     for code, options in option_maps.items() for lbl in sorted(set(options.values()))], True)

        return ([RetailSize(label=lbl, system=system, in_stock=stock)
                 for (lbl, system), stock in sorted(by_label.items())], unresolved)


class SportlandLVScraper(SportlandScraper):
    name = "sportland_lv"
    country_code = 'LV'
    base = "https://sportland.lv"
    sitemap_path = "/media/sitemap_LV.xml"


class SportlandLTScraper(SportlandScraper):
    name = "sportland_lt"
    country_code = 'LT'
    base = "https://sportland.lt"
    sitemap_path = "/media/sitemap_LT.xml"


class SportlandFIScraper(SportlandScraper):
    name = 'sportland_fi'
    country_code = 'FI'
    base = 'https://sportland.fi'
    sitemap_path = '/media/sitemap_FI.xml'
