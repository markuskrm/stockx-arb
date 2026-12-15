"""Join a confirmed sell-now size to independently refreshed stock."""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit
import re

from .goat.market import quote_for_retail_size, size_key
from .matching import normalize_style_code
from .product_codes import brand_consistent, code_for
from .models import RetailSize
from .retail import apply_policy, valid_price
from .reverse_plan import Offer, pool
from .reverse_search import BASES
from .sourcing_market import Style, Target, eu_label
from .sourcing_plan import cents
from .sourcing_regional import delivery


@dataclass
class Demand:
    target: Target
    style: Style
    reserved: dict[str, int]
    pending: bool = False

    @property
    def us(self):
        return self.target.variant.size if self.target.variant else self.target.alias.size

    def matches(self, size):
        eu = size.system.upper() == "EU"
        if eu and (not eu_label(size.label) or
                   self.target.eu and eu_label(size.label) != self.target.eu):
            return False
        if not eu and size.us_size and size_key(size.label) != size_key(size.us_size):
            return False
        if eu and self.target.eu and not self.target.variant:
            # One explicit EU/US pairing on the original retailer's exact SKU.
            return (not size.us_size or quote_for_retail_size(
                size, [self.target.alias], self.style.goat) is self.target.alias)
        return self.style.match(size) is self.target


def freight(shop, value):
    """One pair per order. No speculative basket savings or cross-border forwarding."""
    if shop in ("beamhill_fi", "sportpoint_lt", "outlet_ee"):
        return delivery(shop, value)
    if shop == "sportland":
        return 0 if value >= 79 else 2.99
    if shop == "teamsport":
        return 0 if value > 100 else 2.95
    if shop == "rademar":
        return 2.90
    if shop == "kickz":
        return 7.95
    if shop == "overkill":
        return 13
    if shop == "ballzy":
        return 0 if value > 50 else 1.99
    if shop == "reede":
        return 0 if value > 50 else 4
    if shop == "weekend" and value > 49:
        return 0
    return None


def known_pool(url):
    host = urlsplit(url).hostname
    if host == "www.kickz.com":
        return "kickz"
    return next((pool(shop) for shop, domain in BASES.items() if host == domain), None)


def barcode_ok(db, size, target):
    if not size.ean:
        return True
    cached = db.get_gtin(re.sub(r"\D", "", size.ean))
    if not cached or not cached[0]:
        return True
    v = target.variant
    return v and (cached[0].product_id, cached[0].variant_id) == (v.product_id, v.variant_id)


def supplies(cfg, db, demand, result, inputs, now):
    t = demand.target
    code = normalize_style_code(t.sku)
    for p in result.products:
        if (normalize_style_code(code_for(p) or "") != code or not p.price_verified
                or p.currency != "EUR" or not brand_consistent(p, t)):
            continue
        shop = p.retailer
        matches = [s for s in p.sizes if demand.matches(s)]
        if len(matches) > 1 or (matches and not barcode_ok(db, matches[0], t)):
            continue
        if matches and matches[0].in_stock is True and p.in_stock and not p.size_stock_unverified:
            size = matches[0]
            item = apply_policy(p.for_size(size), cfg)
            if not valid_price(item, cfg, t.msrp):
                continue
            # Standing policy only. The board may model temporary codes separately.
            subtotal = cents(item.landed_cost - item.extra_cost_eur)
            fee = freight(shop, subtotal)
            if fee is not None:
                cost = cents(subtotal + max(fee, item.extra_cost_eur))
                qty = item.units_by_size.get(size.label, 1) if shop == "rademar" else 1
                note = item.buy_note if subtotal < item.price else ""
                yield Offer(pool(shop), shop, item.url, cost, qty, p.scraped_at, note=note or "")
        data = result.pickups.get(p.url)
        if not data or not t.eu:
            continue
        if not matches and any(s.system == "EU" and eu_label(s.label) == t.eu for s in p.sizes):
            continue  # explicit US or barcode contradiction
        at, stores, amounts = data
        price = amounts.get(t.eu)
        if not price or not valid_price(p.model_copy(update={"price": price, "discount_pct": 0,
            "sale_discount_pct": 0, "extra_cost_eur": 0}), cfg, t.msrp):
            continue
        # Named, independent branches only. Deduplicate outlet mirrors in the allocator.
        for branch, count in stores.get(t.eu, {}).items():
            if count > 0:
                yield Offer(pool(shop), branch, p.url, cents(price), count, at, note="pickup")

    for lot in inputs.lots:
        if (normalize_style_code(lot.sku) != code or not lot.observed_at <= now < lot.expires_at
                or not demand.matches(RetailSize(label=lot.size, system=lot.system))):
            continue
        url = str(lot.url) if lot.url else None
        # A supplied link to the original shop is not independent inventory.
        key = (known_pool(url) or "lot:" + url.split("?")[0].split("#")[0].rstrip("/")) if url else "lot:" + lot.lot
        if key in demand.reserved and lot.minimum > 1:
            continue
        cost = float(lot.landed_eur)
        if ((cfg.filters.max_retail_price_eur and cost > cfg.filters.max_retail_price_eur)
                or (t.msrp and cost < (cfg.filters.min_price_vs_stockx_retail_pct or 0) * t.msrp)):
            continue
        yield Offer(key, lot.lot, url, cost, lot.quantity, lot.observed_at,
                    lot.minimum, lot.expires_at, lot.source)
