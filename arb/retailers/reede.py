"""Reede (reede.ee) — Tier 1, Estonia. Sneaker/streetwear boutique on Magento.

Verified 2026-07-27:
- robots.txt allows category and product pages but disallows ?p= pagination
  and /catalogsearch/ — so discovery is category page 1 (fresh stock, incl.
  /soodus sale) plus a rotating slice of the advertised product sitemaps.
- Both category discoveries and the sitemap backlog rotate within max_pages
  product requests per scan. They use separate persistent rotation cursors.
- Product pages carry: data-price-amount with data-price-type
  oldPrice/finalPrice; the manufacturer style code as plain text (e.g.
  IF4396-103); and a Magento jsonConfig size attribute whose options give the
  size label, per-size availability (non-empty products[]), the brand, gender,
  and default_size_type (US for Jordan etc.) — retailer-authoritative sizing.
- Every scanned product is fetched at page level, so records leave here
  price_verified=True and the pipeline skips its own enrich round-trip.
"""
from __future__ import annotations

import html as html_mod
import json
import logging
import re
from typing import Optional

from ..models import Product, RetailSize
from .base import RetailerScraper
from .sportland import SportlandScraper, _LIST_QUERY

log = logging.getLogger(__name__)

BASE = "https://reede.ee"
SITEMAPS = [f"{BASE}/pub/media/google_sitemap_3.xml",
            f"{BASE}/pub/media/google_sitemap_4.xml"]
_SLUG_RE = r"https://reede\.ee/([a-z0-9\-]{3,80})$"
_NON_PRODUCT = {"aksessuaarid", "eesti-disain", "kkk", "kohaletoimetamine",
                "mehed", "naised", "ostutingimused", "pretensioonid",
                "privaatsustingimused-reede", "soodus", "tagastamine",
                "checkout", "customer", "brands", "info", "kontakt"}

_PRICE_RE = re.compile(
    r'data-price-amount="([\d.]+)"[^>]*data-price-type="finalPrice"|'
    r'data-price-type="finalPrice"[^>]*data-price-amount="([\d.]+)"')
# separator may not eat alphanumerics — 'Mudel: IF4396-103' must keep the 'IF'
_STYLE_RE = re.compile(
    r"(?:Tootekood|Mudel|Style|Artikkel)"
    r"[^A-Z0-9]{0,30}([A-Z]{0,4}\d{3,6}[A-Z]{0,4}(?:[- ]?\d{2,3})?)")
_JSONCFG_RE = re.compile(r'"jsonConfig":\s*(\{.*?\})\s*[,}]\s*"[a-z]', re.S)


class ReedeScraper(SportlandScraper):
    name = "reede"
    base = BASE

    async def scan(self) -> list[Product]:
        return [p async for p in self.iter_catalog()]

    async def iter_catalog(self):
        if self.cfg.catalog_api:
            async for p in self._api_catalog():
                yield p
            return
        slugs: list[str] = []
        # fresh stock first: category page 1 of each configured listing
        for category in self.cfg.categories:
            html = await self.fetcher.get(f"{BASE}{category}")
            if not html:
                continue
            for m in re.finditer(r'href="https://reede\.ee/([a-z0-9\-]{8,80})"', html):
                slug = m.group(1)
                if slug not in _NON_PRODUCT:
                    slugs.append(slug)
        fresh = list(dict.fromkeys(slugs))

        # A small sitemap slice alone did not bound the run: the 70 category
        # discoveries were all fetched on top, every time. Reserve at most a
        # quarter of the page budget for older listings, and rotate the fresh
        # queue independently so a cap does not starve its tail forever.
        budget = max(0, self.cfg.max_pages)
        backlog_limit = max(0, self.cfg.sitemap_slice_per_scan)
        backlog = []
        if backlog_limit and budget:
            backlog = await self.cached_sitemap_slugs(SITEMAPS, _SLUG_RE)
            fresh_set = set(fresh)
            backlog = [s for s in backlog if s not in _NON_PRODUCT
                       and s not in fresh_set and self.slug_wanted(s)]
        reserved = min(backlog_limit, budget // 4, len(backlog))
        selected_fresh = self.rotation_slice(fresh, budget - reserved,
                                             state_suffix=":fresh")
        rotation = self.rotation_slice(backlog, min(backlog_limit,
                                                   budget - len(selected_fresh)))

        products = 0
        seen: set[str] = set()
        for slug in selected_fresh + rotation:
            if slug in seen:
                continue
            seen.add(slug)
            product = await self._fetch_product(slug)
            if product is not None:
                products += 1
                yield product
        log.info("reede: %d/%d fresh + %d rotation slugs (page budget %d) -> %d products",
                 len(selected_fresh), len(fresh), len(rotation), budget, products)

    async def enrich(self, product: Product) -> Optional[Product]:
        # scan() already reads the product page; refresh it for confirmation
        slug = product.url.rsplit("/", 1)[-1]
        return await self._fetch_product(slug)

    async def enrich_many(self, products):
        return await RetailerScraper.enrich_many(self, products)

    async def _api_catalog(self):
        """Read the public catalog in bounded batches; product pages confirm sizes."""
        slugs = await self.cached_sitemap_slugs(SITEMAPS, _SLUG_RE)
        slugs = [s for s in slugs if s not in _NON_PRODUCT and self.slug_wanted(s)]
        known = set()
        if self.db is not None:
            known = {r[0].rsplit('/',1)[-1] for r in self.db.conn.execute(
                'SELECT url FROM retail_products WHERE retailer=?',(self.name,))}
        budget = max(0,self.cfg.max_pages) * max(1,self.cfg.graphql_batch_size)
        fresh = [s for s in slugs if s not in known][:budget//2]
        selected = set(fresh)
        rotation = fresh + self.rotation_slice([s for s in slugs if s not in selected],
            budget-len(fresh),state_suffix=':api')
        batch = max(1,self.cfg.graphql_batch_size)
        for i in range(0,len(rotation),batch):
            chunk=rotation[i:i+batch]
            data=await self._graphql(_LIST_QUERY % (','.join(json.dumps(s) for s in chunk),len(chunk)))
            if data is None:
                break
            items=(data.get('products') or {}).get('items') or []
            if any(item.get('url_key') not in chunk for item in items):
                log.warning('Reede catalog API ignored its URL filter; rejecting cached/unrelated data')
                return
            for item in items:
                p=self._product_from_item(item)
                if p is not None:
                    # Reede product URLs do not have Sportland's /product/ prefix.
                    p.url=f'{BASE}/{item["url_key"]}'
                    yield p

    async def _fetch_product(self, slug: str) -> Optional[Product]:
        html = await self.fetcher.get(f"{BASE}/{slug}")
        if not html:
            return None

        m = _PRICE_RE.search(html)
        price = float(m.group(1) or m.group(2)) if m else None
        if price is None or price <= 0:
            return None                      # not a purchasable product page

        m_cfg = re.search(r'"jsonConfig":\s*\{', html)
        try:
            size_cfg, _ = json.JSONDecoder().raw_decode(html, m_cfg.end() - 1) if m_cfg else (None, 0)
        except json.JSONDecodeError:
            return None
        if not isinstance(size_cfg, dict) or not any(
                attr.get('code') == 'size' for attr in (size_cfg.get('attributes') or {}).values()):
            return None  # missing size data is unknown, not proof of sellout

        style = None
        if (sm := _STYLE_RE.search(html)):
            style = sm.group(1).replace(" ", "-").upper()

        name, brand, gender, sizes = self._parse_size_config(html)
        title = re.search(r"<title>([^<|]{3,80})", html)
        display_name = (name or (title.group(1).strip() if title else slug))
        display_name = html_mod.unescape(html_mod.unescape(display_name))
        display_name = re.sub(r'["“”]', "", display_name).title()

        return Product(
            retailer=self.name,
            name=display_name,
            brand=brand,
            style_code=style,
            url=f"{BASE}/{slug}",
            price=price,
            currency="EUR",
            sizes=sizes,
            in_stock=any(s.in_stock for s in sizes) if sizes else False,
            price_verified=True,
        )

    @staticmethod
    def _parse_size_config(html: str):
        """Sizes from the Magento swatch jsonConfig: label + availability +
        brand/gender/size-system metadata reede helpfully attaches per option."""
        name = brand = gender = None
        sizes: list[RetailSize] = []
        m = re.search(r'"jsonConfig":\s*\{', html)
        if not m:
            return name, brand, gender, sizes
        decoder = json.JSONDecoder()
        try:
            cfg, _ = decoder.raw_decode(html, m.end() - 1)
        except json.JSONDecodeError:
            return name, brand, gender, sizes
        # Magento with MSI ships two lists: options[].products = child products
        # that exist with stock somewhere, and salable[attr_id][option_id] =
        # the children actually purchasable on THIS website. Trusting
        # products[] alerted a teamsport Phantom 6 in a size the site would not
        # sell (2026-09-16); reede's template is the same Magento, same risk.
        salable_map = cfg.get("salable") if isinstance(cfg.get("salable"), dict) else None
        for attr_id, attr in (cfg.get("attributes") or {}).items():
            if attr.get("code") != "size":
                continue
            salable_for_attr = (salable_map or {}).get(str(attr_id))
            for opt in attr.get("options") or []:
                label = str(opt.get("label") or "").replace(",", ".").strip()
                if not label:
                    continue
                system = str(opt.get("default_size_type") or "EU").upper()
                brand = opt.get("brand") or brand
                gender = opt.get("gender") or gender
                if salable_for_attr is not None:
                    in_stock = bool(salable_for_attr.get(str(opt.get("id"))))
                else:
                    in_stock = bool(opt.get("products"))
                sizes.append(RetailSize(
                    label=label,
                    system=system,
                    us_size=label if system == "US" else None,
                    in_stock=in_stock,
                ))
        return name, brand, gender, sizes
