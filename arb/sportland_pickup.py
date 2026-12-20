"""Share fresh, reservable Sportland branch sizes with the live price worker.

Positive evidence is scoped to the individual size and branch. It never renews
the stock timestamp of the entire listing, and never implies a sellout.
"""
import json
import logging
import sqlite3
import time
from datetime import datetime, timezone

from . import sportland_browser as browser
from .ghost_stores import SPORTLAND
from .matching import style_ids_match
from .models import RetailSize
from .sportland_catalog import PRODUCT, URL
from .retail import valid_price

log = logging.getLogger(__name__)


def enable(db):
    try:
        with db.conn:
            db.conn.execute("""CREATE TABLE IF NOT EXISTS sportland_pickup_evidence(
                url TEXT PRIMARY KEY, observed REAL NOT NULL, evidence TEXT,
                pending INTEGER NOT NULL DEFAULT 0)""")
            db.conn.execute("""CREATE INDEX IF NOT EXISTS sportland_pending_pickup
                ON sportland_pickup_evidence(pending,observed)""")
        db.share_sportland_pickups = True
    except sqlite3.Error as exc:
        log.warning("Sportland branch sharing unavailable (%s)", type(exc).__name__)


def positive(item, at):
    """Use only the exact child price, positive enabled sources and in-stock variants."""
    from .retailers.sportland_store import parse_pickup
    slug, sku = item['url_key'], item['sku']
    url = PRODUCT + slug
    if item.get("stock_status") != "IN_STOCK" or not URL.fullmatch(url) or not browser.fresh(at):
        return None
    options = [opt for opt in item["configurable_options"] if opt["attribute_code"] == "footwear_size"]
    if len(options) != 1:
        return None
    labels = {str(v["value_index"]): str(v["label"]).strip() for v in options[0]["values"]
              if v.get("value_index") is not None}
    if len(labels) != len(options[0]["values"]) or len(set(labels.values())) != len(labels):
        return None
    # Deliberately parse again without the sourcing board's shelf-only mode.
    shops, _ = parse_pickup({"data":{"products":{"items":[item]}}}, slug, sku,
                            include_shelf_signals=False, approved_only=True)
    branches, prices, children, regulars = {}, {}, set(), set()
    for entry in item["variants"]:
        child = entry["product"]
        size = labels.get(str(child.get("footwear_size")))
        child_sku = child.get("sku")
        if not isinstance(child_sku, str) or not child_sku.strip() or child_sku.strip() in children:
            return None
        children.add(child_sku.strip())
        if child.get("stock_status") != "IN_STOCK" or not shops.get(size):
            continue
        maximum = ((child.get("price") or {}).get("maximalPrice") or {}).get("amount") or {}
        minimum = (child.get("price_range") or {}).get("minimum_price") or {}
        final, regular = minimum.get("final_price") or {}, minimum.get("regular_price") or {}
        amount, ceiling = final.get("value"), maximum.get("value")
        if (not browser.SIZE.fullmatch(size) or final.get("currency") != "EUR"
                or maximum.get("currency") != "EUR" or type(amount) not in (int, float)
                or type(ceiling) not in (int, float) or not 0 < amount <= ceiling <= 10000):
            continue
        was = regular.get("value")
        if (regular.get("currency") != "EUR" or type(was) not in (int, float)
                or not amount <= was <= 10000 or round(was, 2) != was):
            was = None
        if amount != ceiling and ceiling != was:
            continue
        prices[size] = amount
        branches[size] = sorted(shops[size])
        regulars.add(was)
    row = dict(url=url, sku=sku, at=at, grid=list(prices), prices=prices,
               branches=branches, unavailable=[])
    if prices and len(regulars) == 1 and None not in regulars:
        regular = regulars.pop()
        if regular > max(prices.values()):
            row["regular"] = regular
    if not prices or not browser.valid_row(row, dict(url=url, sku=sku)):
        return None
    return row


def publish(db, requested, items, duplicates, at):
    """Only callers that already received an authenticated-origin EE response can publish."""
    if not browser.fresh(at):
        return
    accepted = 0
    updates = []
    for slug in requested:
        url = PRODUCT + slug
        if not URL.fullmatch(url):
            continue
        row = None
        if slug not in duplicates and slug in items:
            try:
                row = positive(items[slug], at)
                if row and (row["url"] != url or not style_ids_match(requested[slug], row["sku"])):
                    row = None
            except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
                row = None
        if row:
            accepted += 1
        # Supersede an earlier pending observation, including when a later
        # response is inconclusive. This does not change any retail stock.
        updates.append((url, at, json.dumps(row) if row else None, int(bool(row))))
    try:
        with db.conn:
            db.conn.execute("DELETE FROM sportland_pickup_evidence WHERE observed<?",
                            (time.time() - browser.MAX_AGE,))
            db.conn.executemany("""INSERT INTO sportland_pickup_evidence VALUES (?,?,?,?)
              ON CONFLICT(url) DO UPDATE SET observed=excluded.observed,
                evidence=excluded.evidence,pending=excluded.pending
              WHERE excluded.observed > observed OR (excluded.observed = observed
                    AND excluded.evidence IS NULL)""", updates)
        if accepted:
            log.info("Sportland branch evidence received for %d listings", accepted)
    except sqlite3.Error as exc:
        # Keep the originating job independent of the price worker.
        log.warning("Sportland branch evidence deferred (%s)", type(exc).__name__)


def current(db, row):
    if not browser.fresh(row["at"]):
        return False
    state = db.conn.execute("""SELECT e.observed,e.evidence,i.stock_checked_at,i.catalog_seen_at
        FROM sportland_pickup_evidence e JOIN inventory_state i ON i.url=e.url
        AND i.retailer='sportland' WHERE e.url=?""", (row["url"],)).fetchone()
    if not state or state["observed"] != row["at"] or not state["evidence"]:
        return False
    stamp = datetime.fromtimestamp(row["at"], timezone.utc).isoformat()
    return all(not state[key] or state[key] <= stamp for key in ("stock_checked_at", "catalog_seen_at"))


def take(store, cfg):
    if getattr(store.db, "share_sportland_pickups", False) is not True:
        return None
    try:
        return _claim(store, cfg)
    except (sqlite3.Error, TypeError, ValueError, KeyError) as exc:
        log.warning("Sportland branch check skipped (%s)", type(exc).__name__)
        return None


def _claim(store, cfg):
    db = store.db
    # Compare and claim. Recheck the timestamp after pricing, since a newer
    # observation may arrive while marketplace requests are in flight.
    entry = db.conn.execute("""SELECT url,observed,evidence FROM sportland_pickup_evidence
        WHERE pending=1 AND observed>? ORDER BY observed LIMIT 1""",
        (time.time() - browser.MAX_AGE,)).fetchone()
    if not entry:
        return None
    with db.conn:
        changed = db.conn.execute("""UPDATE sportland_pickup_evidence SET pending=0
            WHERE url=? AND observed=? AND pending=1""", (entry["url"], entry["observed"])).rowcount
    if not changed:
        return None
    row = json.loads(entry["evidence"])
    p = store.product("sportland", entry["url"])
    if (not p or not p.style_code or not p.retailer_sku or p.country_code != "EE"
            or p.url != entry["url"] or p.retailer != "sportland"
            or not browser.valid_row(row, dict(url=p.url, sku=p.retailer_sku))
            or not current(db, row)
            or any(shop not in SPORTLAND.values() for names in row["branches"].values() for shop in names)):
        return None
    p.sizes = [RetailSize(label=s, system="EU", in_stock=True, currency="EUR",
                        price=row["prices"][s]) for s in row["grid"]]
    p.price, p.currency = min(row["prices"].values()), "EUR"
    p.scraped_at = datetime.fromtimestamp(row["at"], timezone.utc)
    p.pickup_available = p.in_stock = p.price_verified = True
    p.size_stock_unverified, p.units_by_size, p.stock_note = False, {}, None
    # Apply sale-only policy only if all confirmed variants show the same
    # higher regular price in this current response.
    p.list_price = row.get("regular")
    p.on_sale = bool(p.list_price and p.list_price > max(row["prices"].values()))
    return (p, row) if valid_price(p, cfg) else None
