"""Bounded EE sourcing reads. No operator accounts or changes to pickup inventory."""
import asyncio
import html
import json
import logging
import math
import re

from .config import RetailerConfig
from .matching import normalize_style_code
from .models import Product, RetailSize, utcnow
from .retailers.base import RetailerScraper
from .retailers.beamhill import BeamhillScraper
from .retailers.sportland import SportlandScraper, _DETAIL_QUERY
from .sourcing_market import eu_label

log = logging.getLogger(__name__)
OUTLETS = {"outlet_" + country: country for country in ("ee", "lv", "lt")}
SHOPS = (*OUTLETS, "sportpoint_lt", "beyond_fi", "beamhill_fi")
LOCAL_ONLY = {"outlet_lv", "outlet_lt", "beyond_fi"}
FOOTWEAR = re.compile(r"sneaker|shoes|avalyn|batel|air.max|jordan|dunk|adizero|pegasus|samba|predator|vaporfly|mercurial|novablast|gel-|jumpstar|clog|slide|campus|kobe|gt.cut|book-1|running", re.I)


def sportpoint_shoe(slug):
    """Reject nutrition and apparel before spending a page read on the size chart."""
    if not re.match(r"(?:nike|adidas|asics|jordan|new-balance|hoka|puma|saucony|brooks|on|salomon)-", slug):
        return False
    if re.search(r"\b(?:gloves?|wristbands?|headbands?|laces|tights?|socks?|shorts?|cap|pants|shirt|"
                 r"guards|tank|singlet|hoodie|beanie|jacket|dri-fit|ball|jersey|backpack|tee)\b", slug):
        return False
    return bool(re.search(r"\b(?:gel|novablast|superblast|metaspeed|jumpstar|adizero|fresh-foam|"
                          r"fuelcell|kobe|pegasus|air-max|air-jordan|jordan-\d+|gt-cut|book-\d+|"
                          r"dunk|samba|clifton|bondi|speedgoat|slide|vaporfly|alphafly|endorphin|"
                          r"zoom|lebron|sabrina|kd-\d+|ae-\d+|harden|curry|mb-\d+|ja-\d+)\b", slug))


def delivery(shop, price):
    if shop == "sportpoint_lt":
        return 0 if price >= 99 else 5
    if shop == "beamhill_fi":
        return 10
    if shop == "outlet_ee":
        return 0 if price >= 79 else 2.99
    return 0  # local-only leads explicitly excluded from landed estimates


def json_groups(page):
    for payload in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            doc = json.loads(payload)
        except ValueError:
            continue
        if isinstance(doc, dict):
            yield doc.get("@graph", [doc])


def parse_group(shop, url, page):
    """Use published size systems only. Beyond requires subsequent StockX GTIN resolution."""
    lt = shop == "sportpoint_lt"
    groups = [g for g in json_groups(page) if g and isinstance(g[0], dict)
              and g[0].get("@type") == "ProductGroup" and g[0].get("url") == url]
    if len(groups) != 1:
        return None
    group = groups[0][0]
    rows = groups[0][1:] if lt else group["hasVariant"]
    if lt:
        fields = re.findall(r'for="option_name-(\d+)"[^>]*>\s*Batų Dydis (US|EU)\s*:', page, re.I)
        if len(fields) != 1:
            return None
        option, system = fields[0]
    codes, sizes, seen = set(), [], set()
    for row in rows:
        if row.get("@type") != "Product":
            continue
        offer = row["offers"]
        if (row["inProductGroupWithID"] != group["productGroupID"]
                or offer["priceCurrency"] != "EUR" or offer["url"].split("?")[0] != url):
            return None
        value = offer["price"]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            return None
        if lt:
            if "select%5B" + option + "%5D" not in offer["url"]:
                return None
            code, label = row["sku"].split("##")
            if not re.fullmatch(r"[a-zA-Z0-9._-]{5,32}", code):
                return None
            codes.add(code.upper().replace("_", "-"))
            label = label.replace(",", ".")
            system = system.upper()
            if system == "US" and not re.fullmatch(r"\d{1,2}(?:\.5)?", label):
                return None
            ean = row.get("gtin13")
        else:
            if not str(row.get("category", "")).startswith("Shoes"):
                return None
            match = re.search(r"\beur?\s+(\d{2}(?:[.,]5| [12]/3)?)\s*(?:/|$)", row["model"], re.I)
            if not match:
                return None
            label, system = match[1].strip(), "EU"
            ean = row["sku"]
        if system == "EU":
            label = eu_label(label)
        if not label or label in seen:
            return None
        seen.add(label)
        available = {"InStock": True, "OutOfStock": False}.get(offer["availability"].split("/")[-1])
        sizes.append(RetailSize(label=label, system=system, in_stock=available, price=value,
            ean=ean if re.fullmatch(r"\d{12,14}", str(ean)) else None, currency="EUR"))
    if not sizes or (lt and len(codes) != 1):
        return None
    stocked = [s for s in sizes if s.in_stock is True]
    return Product(retailer=shop, url=url, name=group["name"], country_code="LT" if lt else "FI",
        style_code=next(iter(codes), None), price=min(s.price for s in stocked or sizes),
        sizes=sizes, in_stock=bool(stocked), price_verified=True, category="sneakers")


class RegionalPages(RetailerScraper):
    async def scan(self):
        return []

    async def enrich(self, product):
        return await self.read(product.url)

    async def read(self, url):
        response = await self.fetcher.get_response(url)
        if response is not None and str(response.url) == url:
            try:
                return parse_group(self.name, url, response.text)
            except (KeyError, ValueError, TypeError, AttributeError):
                return None


async def outlets(scraper, country, wanted):
    scraper.country_code = country.upper()
    scraper.base = "https://outlet.sportland." + country
    sitemap = scraper.base + "/media/sitemap_outlet_" + country.upper() + ".xml"
    slugs = await scraper.cached_sitemap_slugs([sitemap],
        re.escape(scraper.base) + r"/product/([a-z0-9_-]{3,140})$")
    def target(slug):
        bits = slug.split("_")
        return any(normalize_style_code("".join(bits[-n:])) in wanted for n in (1, 2))
    hot = [s for s in slugs if target(s)]
    keys = scraper.rotation_slice(hot, 24, ":matched")
    keys += scraper.rotation_slice([s for s in slugs if FOOTWEAR.search(s) and s not in keys],
                                   32 - len(keys), ":footwear")
    if not keys:
        return
    query = _DETAIL_QUERY.replace('filter: {url_key: {eq: "%s"}}',
        'filter: {url_key: {in: [%s]}}, pageSize: %d')
    data = await scraper._graphql(query % (",".join(map(json.dumps, keys)), len(keys)))
    items = ((data or {}).get("products") or {}).get("items") or []
    if len(set(i.get("url_key") for i in items)) != len(items):
        return
    for item in items:
        if item.get("url_key") in keys and (p := scraper._product_from_item(item)):
            p = scraper._enrich_item(p, item)
            if p and p.price_verified and any(s.system == "EU" for s in p.sizes):
                yield p


async def pages(scraper, resolver, cfg, db):
    if scraper.name == "sportpoint_lt":
        base = "https://www.sportpoint.lt/"
        index = await scraper.fetcher.get(base + "sitemap.xml") or ""
        maps = [html.unescape(m) for m in re.findall(
            r"<loc>(https://www\.sportpoint\.lt/products\.xml\?locale=LT[^<]*)</loc>", index)]
        slugs = await scraper.cached_sitemap_slugs(maps, re.escape(base) + r"([a-z0-9-]+)$", max_sitemaps=4)
        links = [base + s for s in slugs if sportpoint_shoe(s)]
    elif scraper.name == "beyond_fi":
        base = "https://en.beyondstore.fi"
        page = await scraper.fetcher.get(base + "/category/8/sneakers") or ""
        links = list(dict.fromkeys(base + path for path in re.findall(r'href="(/product/\d+/)"', page)))
    else:
        page = await scraper.fetcher.get("https://beamhill.fi/collections/sneakers-2") or ""
        links = list(dict.fromkeys(re.findall(r"/products/([a-z0-9-]{3,180})", page)))
        links = [key for key in links if re.search(r"nike|adidas|asics|salomon|new-balance", key)]
    for link in scraper.rotation_slice(links, 6 if scraper.name == "sportpoint_lt" else 3, ":board"):
        p = await scraper._fetch(link) if scraper.name == "beamhill_fi" else await scraper.read(link)
        if p and scraper.name == "beyond_fi":
            size = next((s for s in p.sizes if s.ean and s.in_stock), None)
            if (not size or not resolver or db.api_requests_last_24h() >=
                    cfg.stockx.daily_request_budget * cfg.stockx.watch_budget_ceiling_pct):
                continue
            sx, confidence = await resolver.resolve_by_gtin(size.ean)
            if not sx or confidence != 1 or not sx.style_id:
                continue
            p.style_code = sx.style_id
        if p and p.style_code:
            yield p


async def discover_region(name, cfg, db, resolver, wanted):
    cls = SportlandScraper if name in OUTLETS else BeamhillScraper if name == "beamhill_fi" else RegionalPages
    scraper = cls(RetailerConfig(request_delay_seconds=5, sitemap_refresh_hours=24), db)
    scraper.name = name
    count = 0
    try:
        feed = outlets(scraper, OUTLETS[name], wanted) if name in OUTLETS else pages(scraper, resolver, cfg, db)
        async for p in feed:
            if p.price_verified and p.currency == "EUR" and p.style_code:
                db.upsert_retail_product(p)
                count += 1
        db.kv_set("sourcing:shop:" + name, json.dumps(dict(
            at=utcnow().isoformat(), products=count, partial=bool(scraper.fetcher.failures))))
    finally:
        await scraper.close()
    return count


async def regional_loop(cfg, db, resolver):
    from .sourcing_worker import last_report
    while True:
        try:
            wanted = await asyncio.to_thread(lambda: {
                normalize_style_code(r["sku"]) for r in last_report(cfg).get("rows", [])})
        except (ValueError, KeyError, TypeError):
            wanted = set()
        for name in SHOPS:
            try:
                count = await discover_region(name, cfg, db, resolver, wanted)
                log.info("Regional sourcing %s observed %d products", name, count)
            except Exception as exc:
                log.warning("Regional source %s unavailable (%s)", name, type(exc).__name__)
            await asyncio.sleep(5)
        await asyncio.sleep(900)


async def public_loop(db):
    from .sourcing_feeds import refresh_feeds
    while True:
        try:
            await refresh_feeds(db)
        except Exception as exc:
            log.warning("Public offer refresh unavailable (%s)", type(exc).__name__)
        await asyncio.sleep(900)
