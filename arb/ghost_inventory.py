"""Retail listing decisions and a persistent Discord outbox. No market writes."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

from .config import AliasConfig, ProfitConfig, VatConfig
from .models import utcnow
from .profit import alias_breakdown, breakdown
from .retailers.ballzy import BallzyScraper
from .retailers.ballzy_store import branch_availability
from .ghost_stores import (BALLZY as BRANCHES, catalog_batch, choose_rows, normalize_branches,
                           recent_map, size_order, store_map, update_map)
from .retailers.base import PoliteFetcher
from .retailers.sportland_store import pickup_batch
from .ghost_sources import rademar_batch
from .ghost_shadow import simulate, watch_keys

STOCK_TTL = timedelta(minutes=5)
MARKET_TTL = timedelta(hours=6)


def load(path: Path, default):
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.exists() else default


def save(path: Path, value) -> None:
    staging = path.with_suffix(path.suffix + ".tmp")
    staging.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
    staging.replace(path)


def fresh(at, now, ttl):
    try:
        return timedelta(0) <= now - datetime.fromisoformat(at) <= ttl
    except (TypeError, ValueError):
        return False


async def observe(fetcher, slug, sizes=None):
    base = f"https://ballzy.eu/et/product/{slug}"
    now = utcnow()
    stock_at, branches, price = None, {}, None
    try:
        stock_at, branches = await branch_availability(fetcher, slug, now)
    except (ValueError, TypeError):
        pass
    if sizes is not None and not any(
        sizes.intersection(branches.get(branch, ())) for branch in BRANCHES
    ):
        return stock_at.isoformat() if stock_at else None, branches, None
    page = await fetcher.get_response(base)
    if page is not None and str(page.url) == base:
        try:
            date = parsedate_to_datetime(page.headers["Date"])
            age = int(page.headers.get("Age", "0"))
            if date.tzinfo is not None and 0 <= age <= STOCK_TTL.total_seconds():
                if fresh(min(date, utcnow() - timedelta(seconds=age)).isoformat(), utcnow(), STOCK_TTL):
                    quote, currency, _ = BallzyScraper._parse_jsonld_offer(page.text)
                    if currency == "EUR" and quote and math.isfinite(quote) and quote > 0:
                        price = quote
        except (KeyError, TypeError, ValueError, OverflowError):
            pass
    return stock_at.isoformat() if stock_at else None, branches, price


def exact_stock(size, branches, stock_at, now, retailer="ballzy"):
    if not fresh(stock_at, now, STOCK_TTL):
        return "unknown", []
    if retailer in ("sportland", "outlet_ee"):
        branches = normalize_branches(retailer, branches)
        quantities = branches.get(size)
        if quantities is None:
            return "unknown", []
        return ("available" if quantities else "out"), list(quantities)
    available = [name for branch, name in BRANCHES.items() if size in branches.get(branch, ())]
    if available:
        return "available", available
    return ("out" if BRANCHES.keys() <= branches.keys() else "unknown"), []


def pnl(platform, ask, retail, pricing):
    if not ask or not retail:
        return None
    vat = VatConfig(**pricing["vat"])
    if platform == "StockX":
        return breakdown("list_ask", ask, retail, ProfitConfig(**pricing["profit"]), vat)
    rate = pricing.get("net_fx")
    if platform == "Alias" and rate:
        return alias_breakdown(ask * rate, retail, AliasConfig(**pricing["alias"]), vat, rate)
    return None


def meets_floor(profit, min_profit):
    return (profit is not None and round(profit.profit, 2) > 0
            and profit.profit >= min_profit)


def sale_evidence(candidate, venue, ask, now):
    """Rank the exact size using observed demand, with no invented volume."""
    if venue == "StockX":
        market = candidate["market"]
        sales = market.get("sales_72h") or 0
        bid = market.get("highest_bid") or 0
        depth = market.get("num_bids") or 0
        last = market.get("last_sale") or 0
        sale_note = f"{sales} sales in 72h" if sales else ""
    else:
        bid = candidate.get("alias_bid") or 0
        last = candidate.get("alias_last") or 0
        sold_at = candidate.get("alias_last_at")
        sales = int(bool(last) and fresh(sold_at, now, timedelta(hours=72)))
        depth = 0
        sale_note = "a sale observed in the past 72h" if sales else ""
    bid_ratio = min(bid / ask, 1)
    sale_ratio = min(last / ask, 1)
    notes = [sale_note] if sale_note else []
    if bid_ratio:
        notes.append(f"top bid at {bid_ratio:.0%} of ask")
    elif sale_ratio and not sale_note:
        notes.append(f"last sale at {sale_ratio:.0%} of ask")
    recency = 0
    if venue == "Alias" and last and fresh(sold_at, now, timedelta(days=30)):
        days = (now - datetime.fromisoformat(sold_at)).days
        recency = 30 - days
        if not sale_note:
            notes.append(f"last sale {days} days ago")
    return (sales, bid_ratio, recency, sale_ratio, depth), ", ".join(notes) or "limited demand data"


def index_listings(controls):
    result = {}
    for row in controls:
        if len(row) < 4:
            continue
        key, platform, ask, status = row[:4]
        platform = {"stockx": "StockX", "alias": "Alias"}.get(str(platform).strip().lower())
        if not key or not platform or str(status).strip().upper() != "LISTED":
            continue
        try:
            ask = float(ask)
            ask = ask if math.isfinite(ask) and ask > 0 else None
        except (TypeError, ValueError):
            ask = None
        result.setdefault(key, {})[platform] = ask
    return result


def evolve(candidate, old, facts, listed, pricing, now):
    stock_at, by_branch, retail = facts
    key, pair, sku, size = (candidate[k] for k in ("key", "pair", "sku", "size"))
    retailer = candidate.get("retailer", "ballzy")
    store_name = {"sportland": "Sportland", "outlet_ee": "Sportland Outlet"}.get(retailer, "Ballzy")
    by_branch = normalize_branches(retailer, by_branch)
    stock, branches = exact_stock(size, by_branch, stock_at, now, retailer)
    before = old.get("retail")
    now_text = now.isoformat()
    events = []

    def event(kind, detail, notify=False):
        event_id = hashlib.sha256(f"{key}|{kind}|{now_text}".encode()).hexdigest()[:18]
        events.append(dict(id=event_id, cells=[now_text, pair, sku, size, kind, detail],
                           notify=notify, delivered=False))

    last_stock = old.get("last_stock")
    if stock == "out" and last_stock == "available":
        venues = ", ".join(listed) or "StockX or Alias, if listed"
        event("STOCK LOST", f"No stock at watched {store_name} branches. Delist on {venues}.", True)
    if stock == "available" and last_stock == "out":
        event("STOCK RETURNED", "Exact size is available again.")
    if retail is not None and before is not None and retail != before:
        event("RETAIL PRICE", f"€{before:.2f} → €{retail:.2f} on {store_name}.")

    floor = pricing["minimum_profit"]
    stockx_at, alias_at = candidate["market"]["fetched_at"], candidate.get("alias_at")
    x = candidate["stockx_ask"] if fresh(stockx_at, now, MARKET_TTL) else None
    a = candidate["alias_ask"] if fresh(alias_at, now, MARKET_TTL) else None
    xp, ap = pnl("StockX", x, retail, pricing), pnl("Alias", a, retail, pricing)
    risks = {}
    unpriced = []
    for venue, ask in listed.items():
        profit = pnl(venue, ask, retail, pricing)
        if profit is None:
            unpriced.append(venue)
        elif (not meets_floor(profit, floor) or
              round(profit.profit - pricing.get("local_cost", 0), 2) < max(.01, pricing.get("net_floor", 0))):
            value = profit.profit - pricing.get("local_cost", 0)
            risks[venue] = f"{venue} current ask nets €{value:+.2f}/pair"
    if risks and (set(risks) - set(old.get("risks", ())) or
                  (retail is not None and before is not None and retail > before)):
        event("PRICE RISK", "Reprice or delist. " + "; ".join(risks.values()), True)

    available_venues = [(venue, profit) for venue, profit in (("StockX", xp), ("Alias", ap))
                        if meets_floor(profit, floor)]
    profitable = dict(available_venues)
    sale_rank = ()
    notes = [f"{store_name} website price. Verify price at pickup."]
    if retail is None:
        notes.append("Current retail price unavailable.")
    if not a:
        notes.append("Alias ask unverified.")
    if stock == "out":
        action = "DELIST" if listed or last_stock == "available" or old.get("action") == "DELIST" else "NO STOCK"
    elif stock == "unknown":
        action = "VERIFY STOCK"
    elif risks:
        action = "REPRICE / DELIST"
        notes.extend(risks.values())
    elif listed:
        action = "VERIFY PRICE" if unpriced else "MONITOR LISTED"
        if unpriced:
            notes.append("Payout cannot be checked for " + ", ".join(unpriced) + ".")
        if len(listed) > 1:
            notes.append("Verify that two pairs are available for two listings.")
    elif available_venues:
        best = max(available_venues, key=lambda item: (
            sale_evidence(candidate, item[0], x if item[0]=="StockX" else a, now)[0],
            item[1].profit))[0]
        same_branch_qty = (max(by_branch.get(size, {}).values(), default=0)
                           if retailer in ("sportland", "outlet_ee") else 0)
        if len(available_venues) == 2 and same_branch_qty >= 2:
            action = "LIST BOTH"
            notes.append("Two units reported at one Sportland branch. Use one unit per listing.")
        else:
            action = "LIST " + best
            if len(available_venues) == 2:
                notes.append("Both venues qualify. Choose one unless you verify two units.")
        choices = profitable if action == "LIST BOTH" else (best,)
        sale_rank, evidence = max(
            sale_evidence(candidate, venue, x if venue == "StockX" else a, now)
            for venue in choices
        )
        notes.append(f"Demand: {evidence}.")
    else:
        action = "WAIT"
    if xp and not meets_floor(xp, floor):
        notes.append("StockX below the pilot floor.")
    if ap and not meets_floor(ap, floor):
        notes.append("Alias below the pilot floor.")
    # Only show venue economics that meet the floor. The actual ask's loss
    # still goes to Changes and the Discord outbox.
    xp, ap = profitable.get("StockX"), profitable.get("Alias")
    row = [action, pair, sku, size, ", ".join(branches), retail,
           before if retail is not None and before != retail else old.get("previous_retail"),
           x if xp else None, round(xp.profit, 2) if xp else None, xp.roic if xp else None,
           a if ap else None, round(ap.profit, 2) if ap else None, ap.roic if ap else None,
           stock_at, stockx_at, alias_at, " ".join(notes), candidate["url"],
           candidate["stockx_url"], candidate.get("alias_url"), key, store_name,
           action.removeprefix("LIST ") if action.startswith("LIST ") else None]
    state = dict(candidate=candidate, action=action, stock=stock, sale_rank=sale_rank, branches=branches,
                 last_stock=stock if stock != "unknown" else last_stock,
                 retail=retail if retail is not None else before, previous_retail=row[6],
                 risks=list(risks) if retail is not None else old.get("risks", []))
    return row, state, events


def pickup_alerts(row, old, item, events, now):
    """Keep transient missing observations from re-announcing an unchanged ask."""
    action, pair, sku, size, branches, price = row[:6]
    last = old.get("last_list_action", old.get("action"))
    listing = action.startswith("LIST ")
    if item["stock"] == "unknown" or action == "WATCH" or (action == "WAIT" and not any(
            item["candidate"].get(k) for k in ("stockx_ask", "alias_ask"))):
        item["last_list_action"] = last
    else:
        item["last_list_action"] = action if listing else None
    for event in events:
        if event["cells"][4] in ("STOCK RETURNED", "RETAIL PRICE"):
            event["notify"] = True
            event["cells"][5] += f" {row[21]} {branches} {row[17]}"
    if listing and action != last:
        detail = [f"{branches} · €{price:.2f} online. Verify pickup and price.",
                  "Possible ask only. Sale is not guaranteed."]
        for venue, currency, ask, profit in (("StockX", "€", row[7], row[8]),
                                               ("Alias", "$", row[10], row[11])):
            if ask and row[22] in (venue, "BOTH"):
                detail.append(f"{venue} {currency}{ask:g} → estimated €{profit:+.2f}")
        detail.append(row[16])
        for shop, labels in item.get("size_run", {}).items():
            detail.append(f"{shop} · all observed EU sizes {', '.join(labels)}")
        detail.append(row[17])
        at = now.isoformat()
        key = row[20]
        events.append(dict(id=hashlib.sha256(f"{key}|{action}|{at}".encode()).hexdigest()[:18],
                           cells=[at, pair, sku, size, action, "\n".join(detail)],
                           notify=True, delivered=False, opportunity=key))


async def refresh(market, previous, controls, *, retail_db=None, pickup_budget=None, inputs=None):
    tracked = previous.get("tracked", {})
    listed = index_listings(controls)
    shadow = previous.get("shadow", {})
    urgent = watch_keys(shadow, listed, utcnow())
    policy = market.get("ghost", {})
    pricing = dict(market["pricing"], local_cost=policy.get("collection_eur", 0) + policy.get("risk_eur", 0),
                   net_floor=policy.get("min_net_eur", 0))
    current = {pair["key"]: pair for pair in market["candidates"]}
    targets = {shop: {} for shop in ("ballzy", "sportland", "outlet_ee", "rademar", "reede", "teamsport")}
    research = {"sportland": {}, "outlet_ee": {}}
    # Keep watching listed and formerly available sizes even when a market
    # quote expires. Do not use old quote data to create an opportunity.
    for key, item in tracked.items():
        if key in urgent or item.get("last_stock") == "available":
            # Earlier worker snapshots only supported EU branch feeds.
            current.setdefault(key, {"system": "EU", **item["candidate"],
                                     "stockx_ask": None, "alias_ask": None})
    for key in urgent - current.keys():
        if key in previous.get("extra", {}):
            current[key] = dict(previous["extra"][key], stockx_ask=None, alias_ask=None)
    for pair in current.values():
        targets[pair.get("retailer", "ballzy")].setdefault(pair["slug"], []).append(pair)
    cursor = catalog_batch(retail_db, previous, targets)
    fetcher = PoliteFetcher(2.5, db=retail_db)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + pickup_budget if pickup_budget is not None else None

    def remaining():
        return None if deadline is None else max(0, deadline - loop.time())

    async def check_ballzy():
        def priority(entry):
            _, pairs = entry
            if pairs[0].get("catalog_only"):
                return (3, "", 0)
            keys = [pair["key"] for pair in pairs]
            # Keep today's shortlist warm even while the paper portfolio
            # considers more branches and charges its own collection allowance.
            if any(key in urgent for key in keys):
                tier = 0
            elif any(tracked.get(key, {}).get("last_list_action") for key in keys):
                tier = 1
            elif any(tracked.get(key, {}).get("last_stock") == "available" for key in keys):
                tier = 2
            else:
                tier = 4
            last_checked = min(tracked.get(key, {}).get("attempted_at", "") for key in keys)
            return (tier, last_checked, -max(p.get("profit", 0) for p in pairs))

        results = {}
        for slug, pairs in sorted(targets["ballzy"].items(), key=priority):
            timeout = remaining()
            if timeout == 0:
                break
            try:
                results[slug] = await asyncio.wait_for(
                    observe(fetcher, slug, None if pairs[0].get("catalog_only") else
                            {pair["size"] for pair in pairs}), timeout)
            except TimeoutError:
                results[slug] = None, {}, None
                break
        return results

    async def check_sportland(shop):
        results = {}
        products = [(slug, pairs[0]["sku"]) for slug, pairs in sorted(targets[shop].items(),
                    key=lambda item: not any(p.get("key") in urgent for p in item[1]))]
        for offset in range(0, len(products), 12):
            try:
                batch = dict(products[offset:offset + 12])
                results.update(await asyncio.wait_for(pickup_batch(
                    fetcher, batch, approved_only=True, outlet=shop=="outlet_ee",
                    research=research[shop]), remaining()))
            except TimeoutError:
                break
            except (KeyError, TypeError, ValueError, OverflowError):
                continue  # Missing products are unknown, not out of stock.
        return results

    async def check_rademar():
        attempts = previous.get("rademar_attempts", {})
        products = sorted(targets["rademar"].items(), key=lambda item: (
            not any(p["key"] in urgent for p in item[1]), attempts.get(item[0], "")))
        try:
            return await rademar_batch(fetcher, [(s, ps[0]["sku"]) for s, ps in products],
                                       policy.get("rademar_products", 0), remaining())
        except TimeoutError:
            return {}

    try:
        ballzy, sportland, outlet, rademar = await asyncio.gather(
            check_ballzy(), check_sportland("sportland"), check_sportland("outlet_ee"), check_rademar())
    finally:
        await fetcher.close()
    now = utcnow()
    research.update(ballzy=ballzy, rademar=rademar)
    account = market.get("account", {})
    committed = {r["variant"] for r in account.get("items", [])} if (
        account.get("status") == "verified" and fresh(account.get("at"), now, STOCK_TTL)) else set()
    if not fresh(market.get("fx_at"), now, timedelta(hours=24)) and "ghost" in market:
        pricing["net_fx"] = None
    changes = list(previous.get("changes", []))
    rows, state, updates = [], {}, {}
    records = recent_map(previous, now)
    coverage = market.get("coverage", {})
    for retailer, observations in (("ballzy", ballzy), ("sportland", sportland), ("outlet_ee", outlet)):
        stats = coverage.setdefault(retailer, {})
        stats["pickup_products_checked"] = len(observations)
        stats["exact_sizes_checked"] = 0
        stats["exact_sizes_unknown"] = 0
        for slug, pairs in targets[retailer].items():
            stock_at, branches, price = observations.get(
                slug, (None, {}, {} if retailer != "ballzy" else None))
            if fresh(stock_at, now, STOCK_TTL):
                update_map(records, pairs[0], stock_at, branches, price)
            else:
                price = None if retailer == "ballzy" else {}
            if pairs[0].get("catalog_only"):
                continue
            for pair in pairs:
                key = pair["key"]
                retail = price.get(pair["size"]) if retailer != "ballzy" else price
                old = tracked.get(key, {})
                if "branches" not in old and key not in listed:
                    # Pre-allowlist records could have been available only at an excluded store.
                    old = {}
                row, item, events = evolve(pair, old, (stock_at, branches, retail),
                                           listed.get(key, {}), pricing, now)
                if key not in listed and not old.get("last_list_action"):
                    # Keep exploratory losses in Changes. No delist warning for a size
                    # that was never recommended or entered in My listings.
                    for event in events:
                        if event["cells"][4] == "STOCK LOST":
                            event["notify"] = False
                updates[key] = (row, old, events)
                item["attempted_at"] = (now.isoformat() if slug in observations
                                        else tracked.get(key, {}).get("attempted_at", ""))
                # Keep watch and delist states in the ledger. The sheet is
                # reserved for profitable, currently available new asks.
                if row[0].startswith("LIST "):
                    if pair.get("stockx_id") in committed:
                        item["action"] = row[0] = "WATCH"
                    else:
                        rows.append(row)
                stats["exact_sizes_checked"] += slug in observations
                stats["exact_sizes_unknown"] += item["stock"] == "unknown"
                state[key] = item
    rows.sort(key=lambda row: (
        *(-metric for metric in state[row[20]]["sale_rank"]),
        -max(row[8] or 0, row[11] or 0), row[2], row[3],
    ))
    selected = choose_rows(rows, state)
    rows = [r for r in rows if r[20] in selected]
    order = [row[20] for row in rows] + [k for k in updates if k not in selected]
    for key in order:
        row, old, events = updates[key]
        item = state[key]
        if key in selected:
            stock = records.get(row[17], {}).get("shops", {})
            item["size_run"] = {shop: sorted([s for s,v in stock.get(shop, {}).items()
                                              if fresh(v["at"], now, STOCK_TTL)], key=size_order)
                                for shop in item["branches"]}
            row[16] += " Shortlisted at " + ", ".join(selected[key]) + "."
        elif row[0].startswith("LIST "):
            item["action"] = row[0] = "WATCH"
        pickup_alerts(row, old, item, events, now)
        changes.extend(events)
    for event in changes:
        key = event.get("opportunity")
        if key and event["notify"] and not event["delivered"] and (
                state.get(key, {}).get("action") != event["cells"][4]
                or not fresh(event["cells"][0], now, STOCK_TTL)):
            event["notify"] = False
            if key in state and not any(e.get("opportunity") == key and e["notify"]
                                        and not e["delivered"] for e in changes):
                state[key]["last_list_action"] = None
    held = []
    for key, venues in listed.items():
        if key in state:
            entry = state[key]
            pair = entry["candidate"]
            status = {"MONITOR LISTED":"In stock", "DELIST":"Delist", "REPRICE / DELIST":"Price risk",
                      "VERIFY PRICE":"Check price"}.get(entry["action"], "Check stock")
            held.append(dict(sku=pair["sku"], size=pair["size"], venue=" / ".join(venues), status=status))
    saved = {"tracked": state, "changes": changes, "inventory": records, "catalog_cursor": cursor}
    if "ghost" in market:
        saved["rademar_attempts"] = {slug: now.isoformat() if slug in rademar else
            previous.get("rademar_attempts", {}).get(slug, "") for slug in targets["rademar"]}
        saved["extra"] = {k: p for k, p in current.items() if k not in state}
        saved["shadow"], paper = simulate(market, current, research, shadow, listed, now, inputs)
        for row in rows:
            row[16] += " Gross before local costs. See Ghost simulation for net estimates."
    else:
        paper = {}
    return saved, {
        "at": now.isoformat(), "rows": rows,
        "shadow": paper,
        "listed": held,
        "stores": store_map(records, rows, selected, now),
        "coverage": coverage,
        "changes": [event["cells"] for event in changes[-100:]][::-1],
        "pending": [event for event in changes if event["notify"] and not event["delivered"]],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--market", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--controls", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--ack", nargs="*", default=None)
    args = parser.parse_args()
    state = load(args.state, {})
    if args.ack is not None:
        for event in state.get("changes", []):
            if event["id"] in args.ack:
                event["delivered"] = True
        save(args.state, state)
        return
    state, report = asyncio.run(refresh(load(args.market, {}), state,
                                       load(args.controls, [])))
    save(args.state, state)
    save(args.output, report)
    print(json.dumps({"rows": len(report["rows"]), "pending": len(report["pending"])}))


if __name__ == "__main__":
    main()
