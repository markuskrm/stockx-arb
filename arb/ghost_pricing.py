"""Paper quotes use only observations for this exact venue and size."""
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .config import AliasConfig, ProfitConfig, VatConfig
from .profit import alias_breakdown, breakdown


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    at: AwareDatetime


class Trade(Record):
    price: float = Field(gt=0, strict=True)


class Evidence(Record):
    currency: Literal["EUR", "USD"]
    ask: int = Field(strict=True, gt=0)
    ahead: int | None = Field(default=None, strict=True, ge=0)
    sales: list[Trade] = Field(default_factory=list)


class Confirmation(Record):
    sku: str
    size: str
    system: Literal["EU", "US"]
    branch: str = Field(min_length=1)
    quantity: int = Field(ge=0, strict=True)
    price: float = Field(gt=0, strict=True)


class Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid")
    markets: dict[str, Evidence] = Field(default_factory=dict)
    pickups: dict[str, Confirmation] = Field(default_factory=dict)


def recent(at, now, minutes):
    try:
        if isinstance(at, str):
            at = datetime.fromisoformat(at)
        return timedelta() <= now - at <= timedelta(minutes=minutes)
    except (TypeError, ValueError):
        return False


def net(pricing, venue, amount, retail):
    if not amount or not retail:
        return None
    vat = VatConfig(**pricing["vat"])
    if venue == "StockX":
        result = breakdown("list_ask", amount, retail, ProfitConfig(**pricing["profit"]), vat)
    else:
        fx = pricing.get("net_fx")
        if not fx:
            return None
        result = alias_breakdown(amount * fx, retail, AliasConfig(**pricing["alias"]), vat, fx)
    return round(result.profit - pricing["costs"], 2)


def minimum(pricing, venue, retail):
    """Lowest integer ask in venue currency, including fees, FX, VAT and local costs."""
    lo, hi = 0, 100000
    profit = net(pricing, venue, hi, retail)
    if profit is None or profit < pricing["floor"]:
        return None
    while lo + 1 < hi:
        mid = (lo + hi) // 2
        if net(pricing, venue, mid, retail) >= pricing["floor"]:
            hi = mid
        else:
            lo = mid
    return hi


def reliability(stock, shops, at, retail, prior, now):
    if stock != "available" or not retail or not recent(at, now, 5):
        return 0, []
    factors = {"fresh stock": 30 if recent(at, now, 2) else 20,
               "current price": 15}
    if len(shops) > 1:
        factors["backup branch"] = 15
    qty = max((n or 0 for n in shops.values()), default=0)
    if qty:
        factors["quantity"] = 20 if qty >= 3 else 12 if qty == 2 else 5
    if (prior and prior["at"] != at and recent(prior["at"], now, 12)
            and set(shops).intersection(prior["shops"])):
        factors["repeat stock"] = 10
        if prior["retail"] == retail:
            factors["stable price"] = 10
    return sum(factors.values()), [f"{k} +{v}" for k, v in factors.items()]


def quote(pair, venue, retail, pricing, cfg, now, history, inputs):
    sx = venue == "StockX"
    md = pair["market"]
    ref = pair.get("stockx_id") if sx else pair.get("alias_id")
    if not ref:
        return None
    identity = venue + ":" + ref
    currency = "EUR" if sx else "USD"
    at = md.get("fetched_at") if sx else pair.get("alias_at")
    if not recent(at, now, cfg.market_minutes) or (sx and md.get("currency") != "EUR"):
        return None
    ask = pair.get("stockx_ask" if sx else "alias_ask")
    bid = md.get("highest_bid") if sx else pair.get("alias_bid")
    low = md.get("lowest_ask") if sx else pair.get("alias_low")
    last_at = None if sx else pair.get("alias_last_at")
    last = md.get("last_sale") if sx else pair.get("alias_last")
    trades = history.setdefault(identity, {})
    if last and recent(last_at, now, 72 * 60) and datetime.fromisoformat(last_at) <= datetime.fromisoformat(at):
        trades[datetime.fromisoformat(last_at).astimezone(timezone.utc).isoformat()] = last
    book = inputs.markets.get(identity)
    if book and book.currency == currency and recent(book.at, now, 72 * 60):
        for t in book.sales:
            if recent(t.at, now, 72 * 60) and t.at <= book.at:
                trades[t.at.astimezone(timezone.utc).isoformat()] = t.price
    else:
        book = None
    reported = md.get("sales_72h") if sx else None
    count = max(len(trades), reported or 0) if trades or reported is not None else None
    required = minimum(pricing, venue, retail)
    # Aim for price priority in slow markets, never cross the bid or go below our floor.
    if ask and required and ask == low and (count or 0) < 3 and ask - 1 >= required and ask - 1 > (bid or 0):
        ask -= 1
    ahead = None
    if ask and low and ask < low and recent(at, now, 5):
        ahead = 0
    if book and book.ask == ask and recent(book.at, now, 5) and book.ahead is not None:
        ahead = book.ahead
    qualifying = sum(p >= ask for p in trades.values()) if ask else 0
    days = round(3 * (1 + ahead) / qualifying, 2) if qualifying and ahead is not None else None
    return dict(id=identity, venue=venue, currency=currency, at=at, bid=bid, low=low,
                ask=ask, minimum=required, net=net(pricing, venue, ask, retail),
                sales_72h=count, lower_bound=bool(trades) and (reported is None or len(trades) > reported),
                daily=round(count / 3, 2) if count is not None else None,
                ahead=ahead, days=days, qualifying=qualifying)


def rank(row):
    q = row["quote"]
    return (q["qualifying"], q["sales_72h"] or 0, min((q["bid"] or 0) / q["ask"], 1),
            row["score"], q["net"])
