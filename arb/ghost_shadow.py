"""One hypothetical ask per exact size. No marketplace writes, notifications or sales ledger entries."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from .config import GhostConfig
from .ghost_pricing import Inputs, net, quote, rank, recent, reliability
from .matching import normalize_style_code
from .retailers.ballzy_store import BRANCHES

WINDOW = 14 * 24 * 60
CHECKS = (30, 60, 180)


def observe_size(pair, observation, inputs, now):
    shop = pair["retailer"]
    size = pair["size"]
    at, raw, price = observation
    if shop in ("reede", "teamsport"):
        hold = inputs.pickups.get(pair["key"])
        if (hold and hold.sku == pair["sku"] and hold.size == size
                and hold.system == pair["system"] and recent(hold.at, now, 5)):
            return (hold.at.isoformat(), {hold.branch: hold.quantity} if hold.quantity else {},
                    hold.price, "available" if hold.quantity else "out")
        if recent(pair.get("web_at"), now, 60):
            return pair["web_at"], {}, pair["web_price"], "web only"
        return None, {}, None, "unknown"
    if not recent(at, now, 5):
        return at, {}, None, "unknown"
    if shop == "ballzy":
        stores = {name: None for k, name in BRANCHES.items() if size in raw.get(k, ())}
        known = BRANCHES.keys() <= raw.keys()
    else:
        stores = raw.get(size, {})
        known = size in raw
        price = price.get(size)
    return at, stores, price, "available" if stores else "out" if known else "unknown"


def _identity(p):
    return p.get("stockx_id") or p.get("alias_id") or (
        normalize_style_code(p["sku"]) + ":" + p["system"] + ":" + p["size"])


def _reason(stock, retail, score, q, cfg, floor):
    if stock == "out":
        return "Out of stock"
    if stock != "available":
        return "Verify branch" if stock == "web only" else "Stock unknown"
    if not retail:
        return "Price unknown"
    if not q or not q["ask"]:
        return "No fresh ask"
    if q["net"] is None:
        return "FX unknown"
    if q["net"] < floor:
        return "Below floor"
    if score < cfg.min_score:
        return "Low reliability"
    return "Eligible"


def _check(stock, shops, retail, at, trade, pricing):
    if stock == "out":
        return dict(status="Lost", at=at)
    if stock != "available" or not retail:
        return dict(status="Unknown", at=at)
    value = net(pricing, trade["venue"], trade["ask"], retail)
    status = ("Unknown" if value is None else "Below floor" if value < pricing["floor"]
              else "Available" if set(shops).intersection(trade["shops"]) else "Backup only")
    return dict(status=status, at=at, net=value, retail=retail, shops=list(shops))


def _evidence(old, q, sales, now):
    """Only observations after the previous live interval can hit the previous ask."""
    if not q or q["id"] != old["id"] or not recent(old["checked"], now, 12):
        return None
    checked = datetime.fromisoformat(old["checked"])
    when = datetime.fromisoformat(q["at"])
    if when > checked and (q["bid"] or 0) >= old["ask"] and old["ahead"] == 0:
        return "Bid crossed", when.isoformat()
    # A provider may surface a dated sale several cycles late. Keep the queue
    # cursor with the continuous ask, rather than consuming the same sale twice.
    cursor = datetime.fromisoformat(old.get("consumed", old["opened"]))
    for stamp, price in sorted(sales.get(old["id"], {}).items()):
        event = datetime.fromisoformat(stamp)
        if cursor < event <= now and price >= old["ask"]:
            old["consumed"] = stamp
            if old["ahead"] is None:
                return "Possible only", stamp
            if old["ahead"] == 0:
                return "Sale at ask", stamp
            old["ahead"] -= 1
    if when > checked and (q["bid"] or 0) >= old["ask"]:
        return "Possible only", when.isoformat()
    return None


def watch_keys(previous, controls, now):
    """Keep collecting source facts for three hours after a simulated match."""
    keys = set(controls)
    keys.update(item["key"] for item in previous.get("open", {}).values())
    keys.update(t["key"] for t in previous.get("hits", []) if recent(t["at"], now, 195))
    return keys


def simulate(market, candidates, observations, previous, listed, now, inputs=None):
    cfg = GhostConfig(**market["ghost"])
    inputs = inputs or Inputs()
    stamp = now.isoformat()
    pricing = dict(market["pricing"], costs=cfg.collection_eur + cfg.risk_eur,
                   floor=max(.01, cfg.min_net_eur))
    if not recent(market.get("fx_at"), now, 1440):
        pricing["net_fx"] = None
    sales = {k: {t: price for t, price in trades.items() if recent(t, now, 72 * 60)}
             for k, trades in previous.get("sales", {}).items()}
    hits = [dict(t, checks=dict(t["checks"])) for t in previous.get("hits", []) if recent(t["at"], now, WINDOW)]
    log = [e for e in previous.get("log", []) if recent(e["at"], now, WINDOW)]
    prior = {k: dict(v) for k, v in previous.get("open", {}).items()}
    active = {}
    groups = defaultdict(list)
    facts, checks, by_quote, rows, alerts = {}, {}, {}, [], []
    account = market.get("account", {"status": "off"})
    account_ok = account["status"] == "verified" and recent(account.get("at"), now, 5)
    commitments = defaultdict(list)
    if account_ok:
        for record in account["items"]:
            commitments[record["variant"]].append(record)
    held = {_identity(p) for key, p in candidates.items() if key in listed}
    counts = defaultdict(Counter)
    for key, p in candidates.items():
        shop = p["retailer"]
        identity = _identity(p)
        observation = observations.get(shop, {}).get(p["slug"], (None, {}, {}))
        at, shops, retail, stock = observe_size(p, observation, inputs, now)
        facts[key] = (stock, shops, retail, at)
        score, factors = reliability(stock, shops, at, retail, previous.get("checks", {}).get(key), now)
        if stock == "available":
            checks[key] = dict(at=at, shops=list(shops), retail=retail)
        counts[shop][stock] += 1
        base = dict(key=key, sku=p["sku"], name=p["pair"], size=p["size"], system=p["system"],
                    shop=shop, shops=shops, checked=at, retail=retail, url=p["url"], stock=stock,
                    score=score, factors=factors)
        actual = dict(listed.get(key, {}))
        own = commitments.get(identity, [])
        if own:
            amounts = [i["amount"] for i in own if i["status"] == "ACTIVE"]
            if amounts:
                actual["StockX"] = min(amounts) if all(amounts) else None
        for venue in ("StockX", "Alias"):
            q = quote(p, venue, retail, pricing, cfg, now, sales, inputs)
            if q:
                by_quote[key, venue] = q
            if not q and venue not in actual:
                continue
            reason = _reason(stock, retail, score, q, cfg, pricing["floor"])
            if venue in actual:
                value = net(pricing, venue, actual[venue], retail)
                if own and key not in listed and stock != "available":
                    status = "Verify source"
                elif stock == "out":
                    status = "Delist"
                elif stock != "available" or value is None:
                    status = "Verify"
                elif value < pricing["floor"]:
                    status = "Reprice or delist"
                elif len(actual) + max(0, len(own)-1) > max((n or 1 for n in shops.values()), default=0):
                    status = "Check quantity"
                else:
                    status = "Monitor"
                alerts.append(dict(base, venue=venue, ask=actual[venue], net=value, status=status,
                                   minimum=q["minimum"] if q else None))
            if not q:
                continue
            if identity in held or own:
                reason = "Already committed"
            elif reason == "Eligible" and venue == "StockX" and cfg.stockx_read and not account_ok:
                reason = "Account unknown"
            row = dict(base, quote=q, reason=reason)
            if reason == "Eligible":
                groups[identity].append(row)
            if stock != "unknown" or key in listed or identity in prior:
                rows.append(row)
    for key in listed.keys() - candidates.keys():
        alerts.append(dict(key=key, status="Unknown pair ID", venue=" / ".join(listed[key])))
    mapped = {_identity(p) for p in candidates.values()}
    for variant, items in commitments.items():
        if variant not in mapped:
            for item in items:
                alerts.append(dict(key=variant, status="Unmapped " + item["status"].lower(),
                                   venue="StockX", ask=item["amount"]))
    for trade in hits:
        for minutes in CHECKS:
            slot = str(minutes)
            if slot in trade["checks"]:
                continue
            due = datetime.fromisoformat(trade["at"]) + timedelta(minutes=minutes)
            if now > due + timedelta(minutes=12):
                trade["checks"][slot] = {"status": "Missed"}
            elif now >= due and trade["key"] in facts:
                stock, shops, retail, at = facts[trade["key"]]
                if at and due <= datetime.fromisoformat(at) <= now:
                    trade["checks"][slot] = _check(stock, shops, retail, at, trade, pricing)

    for identity in sorted(groups.keys() | prior.keys()):
        old = prior.get(identity)
        if old:
            q = by_quote.get((old["key"], old["venue"]))
            blocked = (identity in held or commitments.get(identity)
                       or (old["venue"] == "StockX" and cfg.stockx_read and not account_ok))
            evidence = None if blocked else _evidence(old, q, sales, now)
            if evidence:
                kind, when = evidence
                trade = dict(old, at=when, kind=kind, checks={})
                fact = facts[old["key"]]
                trade["checks"]["0"] = (_check(*fact, trade, pricing)
                    if recent(when, now, 12) and fact[3] and datetime.fromisoformat(fact[3]) >= datetime.fromisoformat(when)
                    else {"status": "Missed"})
                hits.append(trade)
                log.append(dict(at=stamp, key=old["key"], action=kind, ask=old["ask"]))
                continue
        if not groups.get(identity):
            if old:
                reason = next((r["reason"] for r in rows if r["key"] == old["key"]
                               and r["quote"]["venue"] == old["venue"]), "Evidence expired")
                log.append(dict(at=stamp, key=old["key"], action="Pause", reason=reason, ask=old["ask"]))
            continue
        chosen = max(groups[identity], key=rank)
        for other in groups[identity]:
            other["reason"] = "Paper ask" if other is chosen else "Alternative"
        q = chosen["quote"]
        unchanged = (old and old["key"] == chosen["key"] and old["id"] == q["id"]
                     and old["ask"] == q["ask"] and recent(old["checked"], now, 12))
        if not unchanged:
            log.append(dict(at=stamp, key=chosen["key"], action="Replace" if old else "Open",
                            venue=q["venue"], ask=q["ask"], previous=old["ask"] if old else None))
        active[identity] = dict(key=chosen["key"], sku=chosen["sku"], size=chosen["size"],
            shop=chosen["shop"], shops=list(chosen["shops"]), system=chosen["system"],
            opened=old["opened"] if unchanged else stamp, checked=stamp, id=q["id"],
            consumed=old.get("consumed", old["opened"]) if unchanged else stamp,
            venue=q["venue"], ask=q["ask"], net=q["net"],
            ahead=old["ahead"] if unchanged and old["ahead"] is not None else q["ahead"])
    for row in rows:
        if row["reason"] == "Eligible":
            row["reason"] = "Match observed"
    rows.sort(key=lambda r: (r["reason"] != "Paper ask", -(r["quote"]["net"] or 0), r["sku"]))
    summary = summarize(hits, log, active)
    data = dict(start=previous.get("start", stamp), open=active, log=log[-25000:], hits=hits,
                checks=checks, sales={k: v for k, v in sales.items() if v})
    report = dict(start=data["start"], summary=summary, rows=rows, counts=counts, controls=alerts,
                  account=dict(status=("verified" if account_ok else "unknown" if
                               account["status"] == "verified" else account["status"]),
                               at=account.get("at"), records=len(account.get("items", []))),
                  config=cfg.model_dump(), hits=hits[::-1], recent=log[-100:][::-1])
    return data, report


def summarize(hits, log, active):
    strong = [h for h in hits if h["kind"] != "Possible only"]
    totals = {}
    for minute in ("0", "30", "60", "180"):
        checks = [h["checks"].get(minute, {"status": "Pending"}) for h in strong]
        totals[minute] = dict(status=Counter(c["status"] for c in checks),
                              net=round(sum(c["net"] for c in checks if c["status"] == "Available"), 2))
    return dict(open=len(active), changes=Counter(e["action"] for e in log),
                matches=len(strong), possible=len(hits) - len(strong), checkpoints=totals)
