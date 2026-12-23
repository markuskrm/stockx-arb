"""Targeted retail lookups. Catalog rows and sitemap hits are pointers only."""
from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
import json
import logging
import re
from urllib.parse import urlsplit

from .config import RetailerConfig
from .ghost_stores import BALLZY, normalize_branches
from .matching import normalize_style_code
from .product_codes import code_for
from .models import Product, utcnow
from .retailers import create_scraper
from .retailers.ballzy_store import branch_availability
from .retailers.base import PoliteFetcher
from .retailers.sportland import SportlandScraper, _DETAIL_QUERY
from .retailers.sportland_store import _PICKUP_FIELDS, parse_pickup, pickup_batch
from .retailers.weekend import _LIST_QUERY
from .reverse_public import MARKETS, kickz, marketplace
from .sourcing_market import recent
from .sourcing_regional import OUTLETS, RegionalPages

log = logging.getLogger(__name__)
BASES = {
    "teamsport": "www.teamsport.ee", "ballzy": "ballzy.eu", "rademar": "www.rademar.ee",
    "weekend": "www.weekend.ee", "reede": "reede.ee", "sportland": "sportland.ee",
    "sportland_lt": "sportland.lt", "sportland_lv": "sportland.lv", "sportland_fi": "sportland.fi",
    "beamhill_fi": "beamhill.fi", "beyond_fi": "en.beyondstore.fi",
    "sportpoint_lt": "www.sportpoint.lt", "sns": "www.sneakersnstuff.com",
    "overkill": "www.overkillshop.com", "footshop": "www.footshop.eu",
    **{name: "outlet.sportland." + country for name, country in OUTLETS.items()},
}
PATHS = {"beamhill_fi": "products/", "overkill": "products/", "sns": "products/",
         "rademar": "toode/", "sportpoint_lt": "", "reede": ""}
SPORT = {"sportland", "sportland_lv", "sportland_lt", "sportland_fi", *OUTLETS}
INDEXES = {
    "ballzy": ("https://ballzy.eu/en/pub/media/sitemap/en_sitemap.xml", "https://ballzy.eu/en/product/"),
    "teamsport": ("https://www.teamsport.ee/sitemap.xml", "https://www.teamsport.ee/ee/"),
}


@dataclass
class Search:
    products: list[Product] = field(default_factory=list)
    pickups: dict = field(default_factory=dict)
    leads: list = field(default_factory=list)
    checked: dict = field(default_factory=dict)


class FreshFetcher(PoliteFetcher):
    """Reject stale CDN evidence, redirect surprises and missing dating."""
    oldest = None

    async def get_response(self, url):
        response = await super().get_response(url)
        if response is None:
            return None
        now = utcnow()
        date = parsedate_to_datetime(response.headers["Date"])
        age = int(response.headers.get("Age", 0))
        at = min(now - timedelta(seconds=age), date)
        if (response.url.host != urlsplit(url).hostname or age < 0 or not recent(at, now, 5)):
            self.failures.append("unverified response")
            return None
        self.oldest = min(at, self.oldest or at)
        return response


def catalog(db, sku, originals):
    code = normalize_style_code(sku)
    products = defaultdict(dict)
    for row in db.conn.execute("""
        SELECT retailer,url,product_json FROM retail_products
        WHERE instr(upper(replace(replace(replace(replace(trim(style_code),'-',''),' ',''),'_',''),'.','')),?)>0
           OR (length(style_code)<length(?) AND CASE WHEN json_valid(product_json) THEN
               instr(upper(replace(replace(json_extract(product_json,'$.retailer_sku'),'-',''),'_','')),?)>0 END)
        ORDER BY last_seen DESC""", (code, code, code)):
        try:
            p = Product.model_validate_json(row["product_json"])
            if (p.url == row["url"] and p.retailer == row["retailer"]
                    and normalize_style_code(code_for(p) or "") == code):
                products[p.retailer][p.url] = p
        except (ValueError, TypeError):
            continue
    for p in originals:
        products[p.retailer][p.url] = p
    for name, prefix in PATHS.items():
        raw = db.kv_get("sitemap:" + name)
        if not raw:
            continue
        # A slug narrows the lookup. It is never itself proof of a match.
        for slug in json.loads(raw)["slugs"]:
            if len(products[name]) >= 4:
                break
            if (not re.fullmatch(r"[a-z0-9._/-]{3,210}", slug)
                    or code not in normalize_style_code(slug)):
                continue
            url = "https://" + BASES[name] + "/" + prefix + slug
            products[name].setdefault(url, Product(name=sku, retailer=name, url=url, price=0))
    return products


async def indexed(scraper, sku, urls):
    """Use public product sitemaps, including unscanned sizes and markdowns."""
    sitemap, prefix = INDEXES[scraper.name]
    slugs = await scraper.cached_sitemap_slugs([sitemap], re.escape(prefix) + r"([a-z0-9._-]{3,200})$")
    code = normalize_style_code(sku)
    for slug in slugs:
        if len(urls) >= 4:
            break
        if code not in normalize_style_code(slug) or any(p.url == prefix + slug for p in urls):
            continue
        if scraper.name == "teamsport":
            match = re.search(r"([a-z]{1,3}\d{4,6}-\d{3})(?:-cnf)?$", slug)
            if not match or normalize_style_code(match[1]) != code:
                continue
        urls.append(Product(retailer=scraper.name, url=prefix + slug,
                            style_code=sku, name=sku, price=0))


def trusted(p, shop):
    u = urlsplit(p.url)
    return (p.retailer == shop and u.scheme == "https" and u.netloc == BASES[shop]
            and not u.query and not u.fragment and ".." not in u.path
            and re.fullmatch(r"/[A-Za-z0-9_./%-]{2,260}", u.path))


async def sportland(scraper, sku, urls, pickups=None):
    codes = sorted({sku.upper(), sku.upper().replace("-", "_"), normalize_style_code(sku)})
    codes = sorted(set(codes) | {p.retailer_sku for p in urls if p.retailer_sku
                                and normalize_style_code(code_for(p) or "") == normalize_style_code(sku)})
    query = _DETAIL_QUERY.replace('filter: {url_key: {eq: "%s"}}',
        'filter: {sku: {in: [%s]}}, pageSize: 8')
    if pickups is not None:
        # GraphQL merges the product and pickup selections on the same variant.
        # Avoid a second wait behind the concurrent catalog and inventory jobs.
        query = query.replace("__typename", "__typename " + _PICKUP_FIELDS)
    data = await scraper._graphql(query % ",".join(map(json.dumps, codes)))
    items = ((data or {}).get("products") or {}).get("items") or []
    products = []
    for item in items:
        p = scraper._product_from_item(item)
        if (p and normalize_style_code(code_for(p) or "") == normalize_style_code(sku)
                and trusted(p, scraper.name)):
            enriched = scraper._enrich_item(p, item)
            if enriched:
                products.append(enriched)
                if pickups is not None:
                    try:
                        one = {"data": {"products": {"items": [item]}}}
                        stores, prices = parse_pickup(one, item["url_key"], p.retailer_sku or p.style_code, approved_only=True)
                    except (ValueError, KeyError, TypeError):
                        continue
                    at = scraper.fetcher.oldest
                    if at:
                        pickups[p.url] = at, normalize_branches(p.retailer, stores), prices
                        for size in enriched.sizes:
                            if size.system == "EU" and prices.get(size.label):
                                size.price = max(prices[size.label], size.price or enriched.price)
    if not products and urls:
        products = [p for _, p in await scraper.enrich_many(urls) if p]
    return products


async def pickup(fetcher, p, labels, result):
    slug = p.url.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{3,160}", slug):
        return
    if p.retailer == "ballzy":
        # The exact Ballzy product page was just verified by enrich(). Use that
        # dated EUR price instead of fetching the same page in another language.
        observed, stores = await branch_availability(fetcher, slug, utcnow())
        at = min(observed, p.scraped_at).isoformat()
        amounts = dict.fromkeys(labels, p.price if p.currency == "EUR" and p.price_verified else None)
        stores = {s: {BALLZY[k]: 1 for k in BALLZY if s in stores.get(k, [])} for s in labels}
    else:
        data = await pickup_batch(fetcher, {slug: p.style_code}, approved_only=True,
                                  outlet=p.retailer == "outlet_ee")
        if slug not in data:
            return
        at, stores, amounts = data[slug]
        stores = normalize_branches(p.retailer, stores)
    if recent(at, utcnow(), 5):
        result.pickups[p.url] = datetime.fromisoformat(at), stores, amounts


async def lookup(cfg, db, shop, sku, pointers, labels, result):
    rc = cfg.retailers.get(shop) or RetailerConfig(request_delay_seconds=5)
    urls = [p for p in pointers.values() if trusted(p, shop)][:4]
    if shop in MARKETS or shop == "kickz":
        f = FreshFetcher(5, db)
        try:
            if shop == "kickz":
                items = await kickz(f, sku)
                for item in items:
                    item.scraped_at = f.oldest or item.scraped_at
                    result.products.append(item)
            else:
                items = await marketplace(f, shop, sku)
                result.leads.extend(items)
            result.checked[shop] = "partial" if f.failures else len(items)
        finally:
            await f.close()
        return
    if shop not in SPORT and shop not in INDEXES and shop != "weekend" and not urls:
        result.checked[shop] = 0
        return
    if shop in OUTLETS:
        scraper = SportlandScraper(rc, db)
        scraper.name = shop
        scraper.country_code = OUTLETS[shop].upper()
        scraper.base = "https://" + BASES[shop]
    elif shop in ("sportpoint_lt", "beyond_fi"):
        scraper = RegionalPages(rc, db)
        scraper.name = shop
    else:
        scraper = create_scraper(shop, rc, db)
    try:
        if shop in INDEXES and not urls:
            await indexed(scraper, sku, urls)
    finally:
        await scraper.fetcher.close()
    f = FreshFetcher(max(rc.request_delay_seconds, 15 if shop == "overkill" else 3), db)
    f._robots.update(scraper.fetcher._robots)
    scraper.fetcher = f
    try:
        if shop in SPORT:
            pick = result.pickups if labels and shop in ("sportland", "outlet_ee") else None
            products = await sportland(scraper, sku, urls, pick)
        else:
            if shop == "weekend":
                data = await scraper._graphql(_LIST_QUERY % (json.dumps(sku), 1, 8))
                for item in (data or {}).get("items") or []:
                    p = scraper._product_from_item(item, "weekend")
                    if (p and trusted(p, shop) and normalize_style_code(code_for(p) or "") == normalize_style_code(sku)
                            and all(p.url != old.url for old in urls)):
                        urls.append(p)
            products = [await scraper.enrich(p) for p in urls[:4]]
        hits = 0
        for p in products:
            if (not p or not p.price_verified or not trusted(p, shop)
                    or normalize_style_code(code_for(p) or "") != normalize_style_code(sku)):
                continue
            hits += 1
            p.scraped_at = f.oldest or p.scraped_at
            result.products.append(p)
            if labels and shop in ("ballzy", "sportland", "outlet_ee") and p.url not in result.pickups:
                await pickup(f, p, labels, result)
        result.checked[shop] = "partial" if f.failures else hits
    finally:
        await scraper.close()


async def search(cfg, db, sku, originals, labels):
    pointers = catalog(db, sku, originals)
    result = Search()
    names = {name for name, rc in cfg.retailers.items() if rc.enabled and name in BASES}
    names.update(cfg.sourcing.discovery_retailers)
    if cfg.sourcing.regional:
        names.update([*SPORT, "sportpoint_lt", "beamhill_fi", "beyond_fi",
                      "weekend", "sns", "kickz", *MARKETS])
    # Sportland is limited to its own Estonian stock checks since 2026-12-18.
    names.difference_update(SPORT)
    async def check(shop):
        started = utcnow()
        try:
            timeout = 110 if shop in ("ballzy", "sportland") else 75
            await asyncio.wait_for(lookup(cfg, db, shop, sku, pointers[shop], labels, result), timeout)
        except Exception as exc:
            result.checked[shop] = "unknown"
            log.info("Reverse lookup %s %s deferred (%s)", sku, shop, type(exc).__name__)
        for item in result.products:
            if item.retailer == shop:
                item.scraped_at = min(item.scraped_at, started)
    await asyncio.gather(*(check(shop) for shop in sorted(names)))
    return result
