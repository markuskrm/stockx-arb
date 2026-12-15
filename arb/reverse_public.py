"""Public SKU searches. Only a retailer's own current variant can establish stock."""
from __future__ import annotations

import html
import json
import re
from urllib.parse import quote, urlsplit

from .matching import normalize_style_code
from .models import Product, RetailSize, utcnow
from .sourcing_feeds import WHOLESALE_PATH, parse_listing
from .sourcing_market import eu_label

KICKZ = "https://www.kickz.com"
MARKETS = {
    "Merkandi": ("https://merkandi.com/products?q=", WHOLESALE_PATH),
    "okidoki": ("https://www.okidoki.ee/buy/all/?query=",
                re.compile(r"https://www\.okidoki\.ee/item/[a-zA-Z0-9_-]{2,180}/\d{5,12}/")),
    "Yaga": ("https://www.yaga.ee/search/",
             re.compile(r"https://www\.yaga\.ee/[a-zA-Z0-9_-]{1,80}/product/[a-zA-Z0-9]{6,24}")),
    "Soov": ("https://soov.ee/keyword-",
             re.compile(r"https://soov\.ee/\d{6,10}-[a-zA-Z0-9_%.-]{2,190}/details\.html")),
    "Tori": ("https://www.tori.fi/recommerce/forsale/search?q=",
             re.compile(r"https://www\.tori\.fi/recommerce/forsale/item/\d{5,12}")),
    "Huuto": ("https://www.huuto.net/haku?q=",
              re.compile(r"https://www\.huuto\.net/kohteet/[a-zA-Z0-9_%.-]{2,190}/\d{6,12}")),
}


def _variant_rows(page):
    """KICKZ embeds a string table with base-62 references. Read only size objects.

    Do not execute storefront scripts, decode arbitrary object trees, or take stock
    from related products or from the page-wide InStock flag.
    """
    raw = page.partition("window.__INITIAL_DATA_CACHE__ = ")[2]
    values = json.JSONDecoder().raw_decode(raw)[0]["data"][0]
    if not isinstance(values, list) or len(values) > 40000:
        return
    digits = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"

    def read(key):
        if not key:
            return None
        if len(key) > 4:
            raise ValueError("Invalid reference")
        index = 0
        for char in key:
            index = index * 62 + digits.index(char)
        return values[index]

    def fields(entry):
        marker, keys, *refs = entry.split("|")
        if marker != "o" or not keys or len(refs) > 80:
            return {}
        names = read(keys)
        if not isinstance(names, str) or not names.startswith("a|"):
            return {}
        labels = names.split("|")[1:]
        if len(labels) != len(refs):
            return {}
        return dict(zip(map(read, labels), map(read, refs)))

    for entry in values:
        if not isinstance(entry, str) or not entry.startswith("o|"):
            continue
        row = fields(entry)
        if "size_eu" in row and "stock" in row and "price" in row:
            yield row, fields(row["stock"]), fields(row["price"])


def kickz_product(url, page, sku):
    code = normalize_style_code(sku)
    products = []
    for script in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        data = json.loads(script)
        products.extend(x for x in (data if isinstance(data, list) else [data])
                        if isinstance(x, dict) and x.get("@type") == "Product")
    if len(products) != 1:
        return None
    item = products[0]
    offer = item["offers"]
    if (item.get("url") != url or normalize_style_code(item["mpn"]) != code
            or normalize_style_code(item["sku"]) != code or offer["priceCurrency"] != "EUR"
            or offer["availability"].split("/")[-1] != "InStock"):
        return None
    sizes = {}
    path = urlsplit(url).path.removeprefix("/en")
    for row, stock, price in _variant_rows(page):
        # Nike publishes just its three-digit colour suffix in producerColorCode.
        # The full product, variant and size URL must still match the exact SKU.
        if (normalize_style_code(row.get("colorVariantCode") or "") != code
                or normalize_style_code(row.get("producerColorCode") or "") not in
                   {code, normalize_style_code(item["mpn"].split("-")[-1])}
                or row.get("shopComingSoon") != "b|F"
                or row.get("url") != path + "?size=" + row["size_eu"]):
            continue
        label = eu_label(row["size_eu"])
        if not label or label in sizes:
            return None
        amount = re.fullmatch(r"([0-9]{1,5}[.,][0-9]{2})\s*€", price.get("formattedValue", ""))
        if not amount or price.get("currencyIso") != "EUR" or price.get("priceType") != "BUY":
            continue
        value = float(amount[1].replace(",", "."))
        if value <= 0 or value != float(offer["price"]):
            continue
        sizes[label] = RetailSize(label=label, system="EU", us_size=row.get("size_us"),
            in_stock=stock.get("stockLevelStatus") == "inStock"
                     and bool(re.fullmatch(r"n\|[1-9A-Za-z][0-9A-Za-z]{0,5}", stock.get("stockLevel") or "")),
            price=value, currency="EUR")
    if not any(s.in_stock for s in sizes.values()):
        return None
    return Product(retailer="kickz", name=item["name"], url=url, style_code=item["mpn"],
                   sizes=list(sizes.values()), price=float(offer["price"]), price_verified=True)


async def kickz(fetcher, sku):
    page = await fetcher.get(KICKZ + "/en/search?q=" + quote(sku, safe=""))
    if not page:
        raise ValueError("Search unavailable")
    links = {path for path, code in re.findall(
        r'href="(/en/[A-Za-z0-9%._-]{2,220}/p/([a-zA-Z0-9_.-]{4,36}))"', page)
        if normalize_style_code(code) == normalize_style_code(sku)}
    if len(links) != 1:
        return []
    url = KICKZ + links.pop()
    response = await fetcher.get_response(url)
    if response is None or str(response.url) != url:
        raise ValueError("Detail unavailable")
    product = kickz_product(url, response.text, sku)
    return [product] if product else []


def private_match(page, sku):
    # Exclude recommendations and the query string itself.
    descriptions = re.findall(r'<meta [^>]*(?:property|name)="(?:og:description|description|og:title)" content="([^"]+)"', page)
    descriptions.extend(re.findall(r'<div class="item-description-text ck-content">(.*?)</div>', page, re.S))
    descriptions.extend(re.findall(r'<section [^>]*data-testid="description"[^>]*>(.*?)</section>', page, re.S))
    for data in re.findall(r'<script[^>]*ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            doc = json.loads(data)
        except ValueError:
            continue
        if isinstance(doc, dict) and doc.get("@type") == "Product":
            offer = doc.get("offers")
            if isinstance(offer, dict) and (
                    str(offer.get("itemCondition", "")).endswith("UsedCondition")
                    or str(offer.get("availability", "")).endswith(("SoldOut", "OutOfStock", "Discontinued"))):
                return False
            descriptions.append(str(doc.get("description", "")))
    text = " ".join(html.unescape(re.sub("<[^>]*>", " ", d)) for d in descriptions)
    token = r"[-_. ]?".join(map(re.escape, normalize_style_code(sku)))
    return (re.search(r"(?<![A-Z0-9])" + token + r"(?![A-Z0-9])", text, re.I) is not None
            and not re.search(r"\b(?:sold|müüdud|kantud|replica|replicad|fake|kasutatud|used|"
                              r"myyty|käytetty|käytetyt|kulunut|loppuunmyyty|kunto:\s*hyvä)\b", text, re.I))


async def marketplace(fetcher, name, sku):
    """Discover leads per SKU. Seller claims never establish landed cost or box condition."""
    search, pattern = MARKETS[name]
    url = search + quote(sku, safe="")
    if name == "Soov":
        url += "/listings.html"
    page = await fetcher.get(url)
    if not page:
        raise ValueError("Search unavailable")
    base = "https://" + urlsplit(url).hostname
    links = []
    for ref in re.findall(r'href="([^"]+)"', page):
        link = base + ref if ref.startswith("/") else ref
        if pattern.fullmatch(link) and link not in links:
            links.append(link)
    if not links and name == "Yaga" and '"pageProps":{}' in page:
        raise ValueError("Client-rendered search")
    code = normalize_style_code(sku)
    links.sort(key=lambda link: code not in normalize_style_code(link))
    rows = []
    for link in links[:3]:
        result = await fetcher.get_response(link)
        if result is None or str(result.url) != link:
            continue
        if name == "Merkandi":
            listing = parse_listing(link, result.text, utcnow())
            if listing and normalize_style_code(listing.get("sku") or "") == code:
                rows.append(listing)
        elif private_match(result.text, sku):
            rows.append(dict(source=name, sku=sku, url=link, at=utcnow().isoformat(),
                             verify="Verify size, new condition, box, fees and delivery"))
    return rows
