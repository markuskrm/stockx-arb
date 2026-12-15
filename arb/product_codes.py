"""Manufacturer identifiers for market lookups. Keep retailer identifiers for page checks."""
from __future__ import annotations

import re

from .matching import is_multi_item_title, normalize_style_code, style_ids_match


SPORT = frozenset({"sportland", "sportland_lt", "sportland_lv", "sportland_fi",
                   "outlet_ee", "outlet_lt", "outlet_lv"})
BALLZY = frozenset({"ballzy", "ballzy_fi", "ballzy_lt", "ballzy_lv"})

# Prefix, brand and the complete manufacturer code left after removing the
# shop namespace. A Nike color, e.g. 001, must always remain in the code.
_WEEKEND = {
    "NI": ("nike", r"(?:[A-Z]{1,2}\d{4,7}|\d{6})-\d{3}"),
    "JR": ("jordan", r"(?:[A-Z]{1,2}\d{4,6}|\d{6})-\d{3}"),
    "AI": ("asics", r"\d{4}[A-Z]\d{3}-\d{3}"),
    "PU": ("puma", r"\d{6}-\d{2}"),
    "HK": ("hoka", r"\d{7}-[A-Z0-9]{2,6}"),
    "CC": ("crocs", r"\d{5,6}-[A-Z0-9]{3}"),
    "VA": ("vans", r"VN[A-Z0-9]{6}-[A-Z0-9]{4}"),
    "CV": ("converse", r"(?:[AM]\d{4,5}|\d{6})C-\d{3}"),
}
_PADDED_SIZE = r"(?:0[1-9][05]|1[0-5][05])"
_BALLZY = {
    "vans": r"VN[A-Z0-9]{10}",
    "timberland": r"TB[A-Z0-9]{10}",
    "thenorthface": r"NF0[A-Z0-9]{5}-?[A-Z0-9]{3}1?",
    "drmartens": r"\d{8}",
}


def sport_color(name, sku):
    """These configurable parent SKUs end in a color number, not a size."""
    text = (name or "").lower()
    raw = (sku or "").strip().upper()
    if ((text.startswith("puma ") and re.fullmatch(r"\d{6}_\d{2}", raw))
            or (text.startswith("saucony ") and re.fullmatch(r"S\d{4,5}_\d{1,2}", raw))):
        return raw.replace("_", "-")


def team_code(url):
    # Some accessory codes contain alphanumeric colors or start with digits.
    # Require the same code twice in the product handle for this extra format.
    slug = url.rsplit("/", 1)[-1].lower().removesuffix("-cnf")
    m = re.search(r"(?:^|-)((?=[a-z0-9]*\d)[a-z0-9]{5,9}-[a-z0-9]{3})-\1$", slug)
    if m:
        return m[1].upper()
    m = re.search(r"(?:^|-)((?:\d{6}|n\d{7}|[a-z]{2}\d{4}x|nesse\d{3})-\d{3})$", slug)
    return m[1].upper() if m else None


def market_code(shop, style, brand=None, name=None, retailer_sku=None):
    if not style:
        return style
    raw = style.upper().strip().replace("_", "-")
    maker = normalize_style_code(brand or "").lower()
    title = (name or "").lower()
    # Keep the complete color when a retailer uses spaces or underscores.
    # Legacy Ballzy variant SKUs may still include a size after the color.
    if shop in BALLZY and maker in ("", "nike", "jordan"):
        m = re.fullmatch(r"([A-Z]{2}\d{4}|\d{6})_(\d{3})_(?:\d{1,2}(?:\.5)?|[XSML]{1,3})(?:_CNF)?",
                         style.strip().upper())
        if m:
            return m[1] + "-" + m[2]
    if re.fullmatch(r"[A-Z0-9]{5,12}[_ ]\d{2,4}", style.strip().upper()):
        raw = raw.replace(" ", "-")
        style = raw
    if shop == "weekend":
        prefix, body = raw[:2], raw[2:]
        expected, pattern = _WEEKEND.get(prefix, ("", None))
        if pattern and (maker == expected or (maker in ("", "weekend") and title.startswith(expected + " "))):
            if re.fullmatch(pattern, body):
                return body.replace("-", "") if prefix == "VA" else body
        if prefix == "AD" and (maker == "adidas" or (maker in ("", "weekend") and title.startswith("adidas "))):
            # A complete six-character adidas article already specifies color.
            m = re.fullmatch(r"([A-Z]\d{5}|[A-Z]{2}\d{4})(?:-[A-Z]{2,24})?", body)
            if m:
                return m[1]
            if re.fullmatch(r"[A-Z]{2}\d{3}-\d", body):
                return body.replace("-", "")
    if shop in SPORT:
        color = sport_color(name, retailer_sku)
        if color and raw == color.split("-")[0]:
            return color
        # NB footwear embeds the color in MR530SG, M2002RST, etc. Preserve
        # version letters/digits, widths and apparel color variants.
        if (title.startswith("new balance ") and maker in ("", "newbalance")
                and re.search(r"\b(?:sneakers?|shoes?|boots?|trainers?)\b", title)):
            m = re.fullmatch(r"([A-Z]{1,3}\d{3,4}[A-Z][A-Z0-9]{1,3})-[A-Z]{3}", raw)
            if m:
                return m[1]
    if shop in BALLZY:
        pattern = _BALLZY.get(maker)
        if pattern:
            m = re.fullmatch(f"({pattern})-{_PADDED_SIZE}", raw)
            if m:
                return m[1]
        if maker in ("nike", "jordan") and re.fullmatch(
                r"[A-Z]{2}\d{4}-\d{3}-(?:MISC|OSFA|O-S|OS)", raw):
            return raw[:10]
    if shop == "sns" and maker in ("nike", "jordan") and re.fullmatch(
            r"(?:[A-Z]{2}\d{4}|\d{6})-\d{3}-(?:W\d{1,2}(?:\.5)?|\d{1,2}(?:\.5)?Y)", raw):
        return raw.rsplit("-", 1)[0]
    return style


def code_for(product):
    return market_code(getattr(product, "retailer", None), product.style_code,
                       getattr(product, "brand", None), getattr(product, "name", None),
                       getattr(product, "retailer_sku", None))


def brand_consistent(retail, market):
    """Rewritten identifiers require the corresponding maker on the listing."""
    if normalize_style_code(code_for(retail) or "") == normalize_style_code(retail.style_code or ""):
        return True
    maker = normalize_style_code(retail.brand or "")
    if retail.retailer in SPORT:
        if not retail.name:
            return False
        maker = "NEWBALANCE" if retail.name.lower().startswith("new balance ") else retail.name.split()[0].upper()
    if maker in ("", "WEEKEND") and retail.name:
        maker = retail.name.split()[0].upper()
    allowed = {"JORDAN": ("JORDAN", "AIRJORDAN", "NIKEJORDAN"),
               "NIKE": ("NIKE", "JORDAN", "AIRJORDAN"),
               "VANS": ("VANS", "VAULTBYVANS")}.get(maker, (maker,))
    label = getattr(market, "brand", None) or getattr(market, "title", None) or getattr(market, "name", None)
    return bool(maker and label and normalize_style_code(label).startswith(allowed))


def search_text(db, code, venue):
    """Try another separator on an already due retry, never add a paid call."""
    first = code.replace("-", " ") if venue == "alias" else code
    if not re.fullmatch(r"[a-zA-Z0-9._ -]{5,32}", code):
        return first
    compact = normalize_style_code(code)
    forms = [first, compact, re.sub(r"[._ -]+", "-", code), re.sub(r"[._ -]+", " ", code)]
    forms = list(dict.fromkeys(forms))
    if len(forms) == 1:
        return first
    if venue == "alias":
        prior = db.conn.execute("SELECT found FROM goat_products WHERE stockx_product_id=?",
                                ("sku:" + code,)).fetchone()
        if db.kv_get("alias:ambiguous:" + compact):
            return first
    else:
        prior = db.conn.execute("SELECT found FROM stockx_products WHERE cache_key=?", (code,)).fetchone()
    if prior is None or prior[0]:
        return first
    key = "catalog:spelling:" + venue + ":" + code
    last = db.kv_get(key) or first
    return forms[(forms.index(last) + 1) % len(forms)] if last in forms else first


def remember_search(db, code, venue, text):
    """Remember the completed spelling for the next scheduled catalog retry."""
    key = "catalog:spelling:" + venue + ":" + code
    if text != (code.replace("-", " ") if venue == "alias" else code) or db.kv_get(key):
        db.kv_set(key, text)


# Explicit StockX listings verified by full model and color code. The suffix
# belongs to this venue only. Never send it to Alias or use it for another SKU.
_STOCKX = {
    "VN000EYEBWW1": ("VN000EYEBWW", "72b941a1-220f-464d-8f29-3ede98a6f4a2"),
    "TB1100617131": ("TB110061-713", "5f1e77e4-55f9-460d-b98e-ceef229c45f5"),
    "162050C-001": ("162050C", "383a42df-0b97-4484-8ba6-e910cc190cf4"),
    "A18104C-410": ("A18104C", "019cdec1-bf20-753b-90f6-09f7ca47f2cd"),
    "560846C-102": ("560846C", "26fa1ba9-9459-448a-a093-4d5bf609e320"),
    "M7650C-102": ("M7650C", "f2b2bf1c-47b1-40ba-b8b3-ecc1e21008dc"),
    "NF0A8177-DOY": ("NF0A8177DOY1", "019de5a4-1bd2-71ce-9953-ec21190af768"),
    "NF0A8179-KY4": ("NF0A8179KY41", "0520c0e7-bd82-48e6-8149-a21bfa890ca9"),
    "NF0A83MT-ROE": ("NF0A83MTROE1", "e86b0c29-744c-42a3-ae36-3e747fbd86e2"),
    "NF0A83NC-ROE": ("NF0A83NCROE1", "019de5a4-1b8d-7b68-8e28-f7a87420f719"),
    "NF0A83ND-MN8": ("NF0A83NDMN81", "abfb49bc-9321-4fb7-918c-f0ea376f92ab"),
    "NF0A8A8X-V2I": ("NF0A8A8XV2I1", "019de5a4-1bfb-74fc-8b3c-3e9e60793970"),
    "NF0A8A99-WID": ("NF0A8A99WID1", "2f534c83-daba-4c70-ac51-9a3bd40c5935"),
    "NF0A8A9M-8O1": ("NF0A8A9M8O11", "019de5a4-1b7d-7e64-be68-d50cb67b2315"),
    "NF0A8AEH-KY4": ("NF0A8AEHKY41", "ef722311-4db5-42ea-8344-a2a220fe8c7d"),
    "J036312": ("J036312Z", "019a7c8d-692d-7449-8875-78416d12debc"),
}
_BY_CODE = {normalize_style_code(k): v for k, v in _STOCKX.items()}
_BY_ID = {v[1]: k for k, v in _STOCKX.items()}


def alternate_listing(code):
    return _BY_CODE.get(normalize_style_code(code or ""))


def stockx_matches(code, product):
    if style_ids_match(code, product.style_id, product.title):
        return True
    listing = alternate_listing(code)
    if not listing or listing[1] != product.product_id or not product.title:
        return False
    brand = {"NF": "the north face ", "J0": "merrell ", "VN": "vans ",
             "TB": "timberland "}.get(listing[0][:2], "converse ")
    return (style_ids_match(listing[0], product.style_id, product.title)
            and not is_multi_item_title(product.title) and product.title.lower().startswith(brand))


def stockx_codes(product):
    """Exact searchable identifiers for a verified listing, excluding set components."""
    if not product.style_id:
        return []
    parts = [s.strip() for s in re.split(r"[/,]", product.style_id)
             if s.strip() and style_ids_match(s, product.style_id, product.title)]
    short = _BY_ID.get(product.product_id)
    if short and stockx_matches(short, product):
        parts.append(short)
    return parts
