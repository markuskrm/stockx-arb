"""Economics and optional human-supplied evidence for the sourcing board."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, HttpUrl, model_validator

from .config import AppConfig
from .matching import normalize_style_code
from .models import Product
from .profit import alias_breakdown, breakdown


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Level(Evidence):
    price: Decimal = Field(gt=0, decimal_places=2)
    quantity: int = Field(strict=True, gt=0)


class Promotion(Evidence):
    name: str = Field(min_length=1)
    retailer: str
    kind: Literal["coupon", "loyalty", "corporate", "gift_card", "cashback", "clearance"]
    fraction: float = Field(gt=0, lt=1)
    scope: Literal["sale", "full", "all"]
    channel: Literal["web", "branch", "both"] = "web"
    starts: AwareDatetime
    ends: AwareDatetime
    skus: list[str] = []
    exclude: list[str] = []
    stack_with_policy: bool = False
    minimum_eur: float = Field(default=0, ge=0)
    cap_eur: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def check_dates(self):
        if self.ends <= self.starts:
            raise ValueError("Promotion ends must follow starts")
        return self

    def cost(self, p: Product, channel: str, now: datetime) -> float | None:
        if self.kind == "gift_card" and p.retailer == "sportland" and channel == "web":
            return None  # The EE online shop does not accept its gift cards.
        if (p.retailer != self.retailer or self.channel not in (channel, "both")
                or not self.starts <= now < self.ends):
            return None
        code = normalize_style_code(p.style_code or "")
        if ((self.skus and code not in map(normalize_style_code, self.skus))
                or code in map(normalize_style_code, self.exclude)):
            return None
        if self.scope == "sale" and not (p.on_sale and (not p.list_price or p.price < p.list_price)):
            return None
        if self.scope == "full" and (p.on_sale or not p.list_price or p.price != p.list_price):
            return None
        base = p.landed_cost - p.extra_cost_eur if self.stack_with_policy else p.price
        if base < self.minimum_eur:
            return None
        discount = min(self.cap_eur or math.inf, base * self.fraction)
        return cents(base - discount + p.extra_cost_eur)


class Supply(Evidence):
    """Independent, exact size lots. Landed cost includes all buyer-side charges."""
    lot: str = Field(min_length=1)
    source: Literal["wholesale", "outlet", "local", "vinted", "deadstock", "retailer"]
    sku: str = Field(min_length=3)
    system: Literal["EU", "US", "USW", "USM"]
    size: str
    landed_eur: Decimal = Field(gt=0, decimal_places=2)
    quantity: int = Field(strict=True, gt=0)
    minimum: int = Field(default=1, strict=True, gt=0)
    observed_at: AwareDatetime
    expires_at: AwareDatetime
    url: HttpUrl | None = None
    condition: Literal["new_good_box"]

    @model_validator(mode="after")
    def check_lot(self):
        if self.minimum > self.quantity or self.expires_at <= self.observed_at:
            raise ValueError("Invalid lot quantity or expiry")
        if self.url and (self.url.username or self.url.password):
            raise ValueError("Do not include credentials in a supply link")
        return self


class Depth(Evidence):
    """Manual depth must corroborate an independent, recent top quote."""
    key: str  # StockX:<variant_id> or Alias:<product_id>:<US size>
    currency: Literal["EUR", "USD"]
    region: Literal["EE"]
    observed_at: AwareDatetime
    bids: list[Level]
    sales_72h: int | None = Field(default=None, ge=0, strict=True)
    asks_ahead: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def check_levels(self):
        if not self.bids or len({b.price for b in self.bids}) != len(self.bids):
            raise ValueError("Supply unique, aggregated bid levels")
        return self


class Inputs(Evidence):
    promotions: list[Promotion] = []
    lots: list[Supply] = []
    depth: list[Depth] = []
    watch: list[str] = []
    discontinued: list[str] = []  # Explicitly identified by the operator.

    @model_validator(mode="after")
    def unique(self):
        for entries, field in ((self.lots, "lot"), (self.depth, "key"), (self.promotions, "name")):
            if len({getattr(e, field) for e in entries}) != len(entries):
                raise ValueError(f"Duplicate {field}")
        return self


def load_inputs(cfg, path=None):
    file = Path(path) if path else cfg.db_file.parent / cfg.sourcing.inputs
    if not path and not file.exists():
        return Inputs()
    return Inputs.model_validate_json(file.read_text(encoding="utf-8-sig"))


def cents(value):
    return float(Decimal(str(round(value, 8))).quantize(Decimal("0.01"), rounding=ROUND_CEILING))


def categories(title, gender, eu):
    text = title.lower()
    tags = [label for label, pattern in (
        ("Football", r"\b(predator|mercurial|tiempo|phantom|f50|copa|football|soccer|fg|ag|tf)\b"),
        ("Running", r"adizero|alphafly|vaporfly|pegasus|running|metaspeed|novablast|kayano|nimbus|endorphin"),
        ("Winter", r"gore.?tex|\bgtx\b|winter|moon boot|timberland|snow boot"),
        ("Slides & sandals", r"slide|sandal|clog|birkenstock|crocs"),
    ) if re.search(pattern, text)]
    if gender == "women" or "women" in text:
        tags.append("Women")
    if eu and (n := re.match(r"\d+", eu)) and (int(n[0]) <= 36 or int(n[0]) >= 46):
        tags.append("Extended sizes")
    return tags or ["Other footwear"]


@dataclass(frozen=True)
class Quote:
    key: str
    at: datetime
    price: float  # bid in venue currency
    url: str
    fx: float = 1.0
    ask: float | None = None
    sales: int | None = None
    ahead: int | None = None

    @property
    def venue(self):
        return self.key.split(":")[0]

    @property
    def currency(self):
        return "USD" if self.venue == "Alias" else "EUR"

    def pnl(self, cfg: AppConfig, cost: float, price=None):
        value = self.price if price is None else price
        if self.venue == "Alias":
            return alias_breakdown(round(value * self.fx, 2), cost, cfg.alias, cfg.vat, self.fx)
        return breakdown("sell_now" if price is None else "list_ask", value, cost, cfg.profit, cfg.vat)

    def ceiling(self, cfg, price=None):
        """Invert the actual fee and VAT model, rounding acquisition down to cents."""
        base = self.pnl(cfg, 0, price).profit
        slope = base - self.pnl(cfg, 1, price).profit
        if slope <= 0 or not math.isfinite(slope):
            return 0
        floor = max(cfg.sourcing.min_profit_eur, cfg.filters.min_profit_eur)
        return max(0, math.floor(100 * (base - floor) / slope + 1e-7) / 100)

    def levels(self, depth, now, limit):
        book = depth.get(self.key)
        age = timedelta(minutes=5)
        if (book and book.currency == self.currency
                and timedelta(0) <= now - self.at <= age
                and timedelta(0) <= now - book.observed_at <= age
                and max(b.price for b in book.bids) == Decimal(str(self.price))):
            prices = []
            for level in sorted(book.bids, key=lambda x: -x.price):
                prices.extend([float(level.price)] * min(limit - len(prices), level.quantity))
            return prices, book
        return ([self.price] if self.price else []), None


def plan_units(cfg, quotes, depth, now, cost, quantity, minimum=1):
    """Allocate each bid once. Top-only evidence supports at most one unit per venue."""
    limit = min(quantity or 1, cfg.sourcing.max_units)
    exits, asks = [], []
    floor = max(cfg.sourcing.min_profit_eur, cfg.filters.min_profit_eur)
    for quote in quotes:
        prices, book = quote.levels(depth, now, limit)
        for price in prices:
            pnl = quote.pnl(cfg, cost, price)
            if pnl.profit + 1e-8 < floor:
                break
            exits.append(dict(venue=quote.venue, price=price, currency=quote.currency,
                              payout=round(pnl.payout, 2), profit=round(pnl.profit, 2),
                              depth_at=book.observed_at.isoformat() if book else None))
        if quote.ask:
            pnl = quote.pnl(cfg, cost, quote.ask)
            sales = book.sales_72h if book and book.sales_72h is not None else quote.sales
            ahead = book.asks_ahead if book and book.asks_ahead is not None else quote.ahead
            if pnl.profit + 1e-8 >= floor:
                asks.append(dict(venue=quote.venue, price=quote.ask, currency=quote.currency,
                                 profit=round(pnl.profit, 2), sales_72h=sales, ahead=ahead,
                                 max_cost=quote.ceiling(cfg, quote.ask)))
    exits.sort(key=lambda x: -x["profit"])
    exits = exits[:limit] if len(exits) >= minimum else []
    for ask in asks:
        sales, ahead = ask["sales_72h"], ask["ahead"]
        remaining = max(0, quantity - len(exits)) if quantity else None
        ask["remaining"] = remaining
        ask["days"] = (round(3 * (ahead + (remaining or 1)) / sales, 1)
                       if sales and ahead is not None else None)
    return dict(units=exits, total=round(sum(x["profit"] for x in exits), 2),
                capital=round(len(exits) * cost, 2), asks=asks)


def bulk_scenario(cfg, candidates):
    """One hypothetical sneaker parcel. Only distinct variants, one top bid each."""
    label = cfg.sourcing.stockx_bulk_eur
    if not label:
        return None
    floor = max(cfg.sourcing.min_profit_eur, cfg.filters.min_profit_eur)
    ranked = sorted(candidates.values(), key=lambda o: o["profit"], reverse=True)[:12]
    for count in range(len(ranked), 1, -1):
        saving = cfg.profit.shipping_to_stockx_eur - label / count
        if saving <= 0 or ranked[count - 1]["profit"] + saving < floor - 1e-8:
            continue
        return dict(label=label, savings=round(count * saving, 2),
                    additional=sum(o["profit"] < floor - 1e-8 for o in ranked[:count]),
                    items=[dict(o, profit=round(o["profit"] + saving, 2)) for o in ranked[:count]])
    return None
