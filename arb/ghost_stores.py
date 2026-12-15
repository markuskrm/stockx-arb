"""Physical pickup evidence for the owner's 13 branches."""
from datetime import datetime, timedelta
import re
from collections import defaultdict

BALLZY = {"ballzy-ulemiste": "Ballzy Ülemiste", "ballzy-ice-viru": "Ballzy Ice"}
SPORTLAND = {
    "1169": "Sportland Ülemiste", "2975": "Sportland Viru",
    "1172": "Sportland Kristiine", "1161": "Sportland Järve",
    "1171": "Sportland Rocca al Mare", "1173": "Sportland Mustakivi",
    "1577": "Sportland Viimsi", "3363": "Sportland Keila",
    "1162": "Sportland Outlet Centre", "3499": "Sportland Outlet T1",
    "3922": "Sportland Outlet Kurna",
}
STORES = (*BALLZY.values(), *SPORTLAND.values())
PER_STORE = 3
HISTORY = timedelta(hours=24)


def approved_source(code, name):
    expected = SPORTLAND.get(str(code))
    if expected and name in (expected, expected.removeprefix("Sportland ")):
        return expected
    return None


def size_order(label):
    match = re.match(r"\d+(?:[.,]\d+)?", label)
    return (float(match[0].replace(",", ".")) if match else 1000, label)


def normalize_branches(retailer, raw):
    if retailer == "ballzy":
        return {k: raw[k] for k in BALLZY if k in raw}
    return {size: {name: n for name, n in by_shop.items() if name in SPORTLAND.values()
                   and (retailer != "outlet_ee" or " Outlet " in name)}
            for size, by_shop in raw.items()}


def branch_sizes(retailer, raw):
    """Include every explicit size, even if it has no usable market price."""
    clean = normalize_branches(retailer, raw)
    if retailer == "ballzy":
        return {BALLZY[k]: {s: None for s in sizes} for k, sizes in clean.items()}
    result = defaultdict(dict)
    for size, shops in clean.items():
        for name, n in shops.items():
            result[name][size] = n
    return dict(result)


def update_map(records, pair, at, raw, price):
    """A missing row is unknown. A complete negative observation retires that size."""
    retailer, url = pair.get("retailer", "ballzy"), pair["url"]
    observations = branch_sizes(retailer, raw)
    rec = records.setdefault(url, {"sku": pair["sku"], "name": pair["pair"],
                                   "retailer": retailer, "shops": {}})
    if rec["sku"] != pair["sku"]:
        records.pop(url, None)
        return
    shops = rec["shops"]
    if retailer == "ballzy":
        for name in observations:
            shops.pop(name, None)
    else:
        for stock in shops.values():
            for size in raw:
                stock.pop(size, None)
    for name, sizes in observations.items():
        for size, quantity in sizes.items():
            value = price.get(size) if isinstance(price, dict) else price
            shops.setdefault(name, {})[size] = dict(at=at, quantity=quantity, price=value)
    rec["shops"] = {name: sizes for name, sizes in shops.items() if sizes}
    if not rec["shops"]:
        records.pop(url, None)


def recent_map(previous, now):
    records = {}
    for url, rec in previous.get("inventory", {}).items():
        shops = {}
        for name, sizes in rec["shops"].items():
            if name not in STORES:
                continue
            current = {s: v for s, v in sizes.items()
                       if timedelta() <= now - datetime.fromisoformat(v["at"]) <= HISTORY}
            if current:
                shops[name] = current
        if shops:
            records[url] = dict(rec, shops=shops)
    return records


def choose_rows(rows, state):
    """Keep up to three distinct opportunities per branch. One listing row per pair."""
    chosen = {}
    counts = defaultdict(int)
    used = set()
    for row in rows:
        key = row[20]
        if not any(state[key]["sale_rank"]):
            continue
        venues = state[key]["branches"]
        for name in venues:
            identity = (name, row[2], row[3])
            if name not in STORES or counts[name] >= PER_STORE or identity in used:
                continue
            used.add(identity)
            counts[name] += 1
            chosen.setdefault(key, []).append(name)
    return chosen


def store_map(records, rows, selected, now):
    """Latest observation wins when two storefronts report the same physical pair."""
    shops = {name: {} for name in STORES}
    for url, rec in records.items():
        for name, sizes in rec["shops"].items():
            index = shops[name].setdefault(rec["sku"], {})
            for size, data in sizes.items():
                if size not in index or data["at"] > index[size]["at"]:
                    index[size] = dict(data, url=url, name=rec["name"])
    picks = defaultdict(list)
    for row in rows:
        for shop in selected[row[20]]:
            picks[shop, row[2]].append(row)
    result = []
    for name, products in shops.items():
        lines = []
        for sku, stock in products.items():
            choices = picks[name, sku]
            newest = max(stock.values(), key=lambda x:x["at"])
            by_size = sorted(stock, key=size_order)
            labels = [s + (f" ×{stock[s]['quantity']}" if stock[s]["quantity"] else "") for s in by_size]
            oldest = min(stock[s]["at"] for s in by_size)
            status = "Fresh at check" if now-datetime.fromisoformat(oldest) <= timedelta(minutes=5) else "Recheck stock"
            lines.append(dict(store=name, sku=sku, pair=newest["name"], sizes=", ".join(labels),
                              at=oldest, url=newest["url"], status=status,
                              picks=[r[3] for r in choices], price=newest["price"]))
        lines.sort(key=lambda i: (not i["picks"],i["pair"],i["sku"]))
        result.append(dict(store=name, products=lines))
    return result


def catalog_batch(db, previous, targets):
    """Reserve discovery slots outside the profitable size shortlist, rotating across the catalog."""
    cursor = dict(previous.get("catalog_cursor", {}))
    if db is None:
        return cursor
    for retailer, count in (("ballzy", 3), ("sportland", 24), ("outlet_ee", 12)):
        candidates = db.conn.execute("""
            SELECT url,name,style_code FROM retail_products
            WHERE retailer=? AND style_code IS NOT NULL AND json_valid(sizes_json)
              AND EXISTS(SELECT 1 FROM json_each(sizes_json) WHERE json_extract(value,'$.system')='EU')
            ORDER BY in_stock DESC, url""", (retailer,)).fetchall()
        if not candidates:
            continue
        i = cursor.get(retailer, 0) % len(candidates)
        added = 0
        for url,name,sku in candidates[i:] + candidates[:i]:
            i = (i+1) % len(candidates)
            slug = url.split("?")[0].rstrip("/").split("/")[-1]
            if slug in targets[retailer] or not re.fullmatch(r"[a-z0-9_-]{2,160}",slug):
                continue
            targets[retailer][slug] = [dict(retailer=retailer, url=url, pair=name or sku,
                                            sku=sku, slug=slug, catalog_only=True)]
            added += 1
            if added >= count:
                break
        cursor[retailer] = i
    return cursor
