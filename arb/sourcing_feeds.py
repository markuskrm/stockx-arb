"""Recheck specific public leads. Never treat an advertised price as a landed cost."""
import html
import json
import logging
import re
from datetime import date

from .models import utcnow
from .retailers.base import PoliteFetcher
from .sourcing_market import recent
from .sourcing_regional import json_groups

log = logging.getLogger(__name__)
MERKANDI = "https://merkandi.com/products/"
WATCH = (
    MERKANDI + "adidas-samba-og-white-b75806-new-100-authentic-sneakers/896470",
    MERKANDI + "adidas-samba-og-cloud-white-core-black-2/1493937",
    MERKANDI + "adidas-unisex-shoes-samba-og-b75806-size-44-2-3/1649063",
    "https://www.yaga.ee/nike-6/product/eh5uiemctd",
    "https://www.yaga.ee/nike-6/product/29bqa36gteo",
)
KEY = "sourcing:public:v1"
WHOLESALE_PATH = re.compile(r"https://merkandi\.com/products/[a-z0-9-]{3,195}/\d{5,10}")


def catalog_links(page):
    """Only direct product links on the original domain, with a relevant brand."""
    links = re.findall(r'href="([^"]+)"', page)
    return list(dict.fromkeys(url for url in links if WHOLESALE_PATH.fullmatch(url)
        and url not in WATCH and re.search(r"\b(?:adidas|nike|jordan|asics|new-balance)\b", url)))


def parse_listing(url, page, now):
    if url not in WATCH and not WHOLESALE_PATH.fullmatch(url):
        return None
    text = " ".join(html.unescape(re.sub(r"<[^>]+>", " ", page)).split())
    # Yaga also labels the seller's aggregate sales count "Müüdud".
    text = re.sub(r"\b\d+\+? Müüdud \d+\+? Jälgijat\b", "", text, flags=re.I)
    if re.search(r"\b(Item sold|Sold out|Offer expired|Müüdud)\b", text, re.I):
        return None
    products = [p for group in json_groups(page) for p in group
                if isinstance(p, dict) and p.get("@type") == "Product" and p.get("offers")]
    if len(products) != 1:
        return None
    product = products[0]
    offer = product["offers"]
    if isinstance(offer, list) and len(offer) == 1:
        offer = offer[0]
    if (not isinstance(offer, dict) or offer.get("url") != url
            or offer.get("availability") != "https://schema.org/InStock"
            or offer.get("itemCondition") != "https://schema.org/NewCondition"
            or (offer.get("priceValidUntil") and date.fromisoformat(offer["priceValidUntil"]) < now.date())
            or not re.fullmatch(r"\d{1,6}(?:\.\d{1,2})?", str(offer.get("price")))
            or float(offer["price"]) <= 0):
        return None
    currency = offer["priceCurrency"].replace("€", "EUR")
    if currency not in ("EUR", "PLN"):
        return None
    desc = product["description"]
    if url.startswith(MERKANDI):
        minimum = re.search(r"Minimal order ([1-9]\d*) (?:pairs?|pieces?)\b", text)
        codes = set(re.findall(r"\bSKU:\s*([A-Z0-9]{5,12}(?:-[A-Z0-9]{2,5})?)\b", desc))
        if url in WATCH and re.search(r"\bB75806\b", desc, re.I):
            codes.add("B75806")
        if not minimum or len(codes) != 1 or (url in WATCH and "B75806" not in codes):
            return None
        sizes = [(f"EU {s}", int(n)) for s,n in re.findall(
            r"\bEU (\d{2}(?:\.[5]| [12]/3)?)(?: x|: )([1-9]\d*)\b", desc) if len(n) < 6]
        sizes.extend((f"US {s}", int(n)) for s,n in re.findall(
            r"\b(\d{1,2}(?:\.5)?) \(US\): ([1-9]\d{0,4})\b", desc))
        if url == WATCH[2] and not sizes and "Size: 44 2/3." in desc and "Available quantity 1 piece" in text:
            sizes = [("EU 44 2/3", 1)]
        if len(dict(sizes)) != len(sizes) or sum(n for s,n in sizes) < int(minimum[1]):
            return None
        source, sku, moq = "Merkandi", codes.pop(), int(minimum[1])
        name = "adidas Samba OG" if sku == "B75806" else product["name"][:110]
        verify = "Check tax, freight, size allocation, authenticity and box condition"
    else:
        size = re.search(r"\bizmers (\d{2})\s*\(", desc, re.I)
        if not size or "Nike" not in desc:
            return None
        source, sku, moq = "Yaga", None, 1
        name = "Nike Air Max Solo GS" if "Air Max Solo GS" in desc else "Nike"
        sizes = [("EU " + size[1], 1)]
        verify = "Check manufacturer SKU, box, condition, fees and shipping"
    return dict(source=source, name=name, sku=sku, price=float(offer["price"]), currency=currency,
                minimum=moq, sizes=dict(sizes), verify=verify, url=url, at=now.isoformat())


def public_leads(db, now):
    data = json.loads(db.kv_get(KEY) or "{}")
    return [r for r in data.get("rows", []) if recent(r.get("at"), now, 360)]


async def refresh_feeds(db):
    last = json.loads(db.kv_get(KEY) or "{}")
    if recent(last.get("checked"), utcnow(), 330):
        return
    fetcher = PoliteFetcher(5, db=db)
    rows = []
    try:
        extra = []
        cursor = last.get("cursor", 0)
        try:
            page = await fetcher.get("https://merkandi.com/wholesale/sneaker")
            links = catalog_links(page or "")
            if links:
                cursor %= len(links)
                extra = (links[cursor:] + links[:cursor])[:3]
        except Exception as exc:
            log.warning("Wholesale catalog unavailable (%s)", type(exc).__name__)
        for url in (*WATCH, *extra):
            try:
                reply = await fetcher.get_response(url)
                if reply is not None and str(reply.url) == url:
                    listing = parse_listing(url, reply.text, utcnow())
                    if listing:
                        rows.append(listing)
            except Exception as exc:
                log.warning("Public offer skipped (%s)", type(exc).__name__)
        db.kv_set(KEY, json.dumps(dict(checked=utcnow().isoformat(), rows=rows, cursor=cursor+len(extra))))
        log.info("Public sourcing observed %d active offers for review", len(rows))
    finally:
        await fetcher.close()
