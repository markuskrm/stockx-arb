"""Allocation of incremental purchases against a single exact size's remaining bids."""
from __future__ import annotations

from dataclasses import dataclass, replace
from collections import defaultdict
from datetime import datetime
import math

from .ghost_stores import STORES
from .sourcing_market import recent
from .sourcing_plan import Quote


@dataclass(frozen=True)
class Offer:
    pool: str                   # one inventory pool even across mirror storefronts
    source: str
    url: str | None
    cost: float                 # delivered EUR per pair, rounded up
    quantity: int
    at: datetime
    minimum: int = 1
    expires: datetime | None = None
    note: str = ""

    def active(self, now):
        return (math.isfinite(self.cost) and self.cost > 0 and 1 <= self.minimum <= self.quantity
                and self.at <= now and (now < self.expires if self.expires else recent(self.at, now, 5)))


@dataclass(frozen=True)
class Unit:
    offer: Offer
    bid: Quote
    profit: float
    ceiling: float


def pool(shop):
    # Sportland's outlet mirrors the same branch stock.
    if shop.startswith(("outlet_", "sportland")):
        return "sportland"
    return "ballzy" if shop.startswith("ballzy") else shop


def additional(offers, reserved, now, limit=math.inf):
    """Keep distinct approved branches, never sum them with a web or outlet mirror."""
    pools = defaultdict(list)
    for offer in offers:
        if offer.active(now) and offer.cost <= limit:
            pools[offer.pool].append(offer)
    remaining = []
    for key, candidates in pools.items():
        branches, web = {}, []
        for o in sorted(candidates, key=lambda x: (x.cost, -x.quantity, x.source, x.url or "")):
            if o.note == "pickup" and o.source in STORES:
                branches.setdefault(o.source, o)
            else:
                web.append(o)
        # A branch with two storefronts still has just one shelf. A web order
        # may draw from any shelf, so use only the better of these two routes.
        routes = [[o] for o in web]
        if branches:
            routes.append(list(branches.values()))
        route = max(routes, key=lambda r: (sum(o.quantity for o in r), -sum(o.cost*o.quantity for o in r)))
        skip = reserved.get(key, 0)
        for o in reversed(route):
            quantity = o.quantity - min(skip, o.quantity)
            skip -= o.quantity - quantity
            if quantity >= o.minimum:
                remaining.append(replace(o, quantity=quantity))
    return remaining


def allocate(cfg, offers, quotes, books, now, reserved):
    """Reserve the best live bid per original pair, then maximize volume and net profit.

    Consume bids in descending net value. For any chosen set, matching its costliest
    pairs first is feasible whenever any matching is feasible (common VAT slope).
    Keep the best plan for each count so an MOQ can never be split or guessed.
    """
    cap = cfg.sourcing.max_units
    taken = sum(reserved.values())
    if not taken:
        return []
    bids = []
    seen = set()
    for q in quotes:
        if q.key in seen or not recent(q.at, now, 5) or not q.price or q.price <= 0:
            continue
        seen.add(q.key)
        levels, book = q.levels(books, now, cap + taken)
        for price in levels:
            bid = replace(q, price=price, at=min(q.at, book.observed_at) if book else q.at)
            bids.append((bid.ceiling(cfg), bid))
    bids.sort(key=lambda item: (-item[0], -item[1].pnl(cfg, 0).profit, item[1].key))
    bids = bids[taken:taken + cap]
    if not bids:
        return []
    plans = {0: (0, [])}
    floor = max(cfg.filters.min_profit_eur, cfg.sourcing.min_profit_eur)
    for offer in sorted(additional(offers, reserved, now, bids[0][0]), key=lambda o: (-o.cost, o.pool, o.source)):
        for count, (value, units) in list(plans.items()):
            prefix = []
            for limit, bid in bids[count:count + offer.quantity]:
                pnl = bid.pnl(cfg, offer.cost)
                if (offer.cost > limit or not math.isfinite(pnl.profit)
                        or pnl.profit + 1e-8 < floor):
                    break
                prefix.append(Unit(offer, bid, round(pnl.profit, 2), limit))
                value += pnl.profit
                n = count + len(prefix)
                if len(prefix) >= offer.minimum and (n not in plans or value > plans[n][0]):
                    plans[n] = (value, units + prefix)
    return plans[max(plans)][1]
