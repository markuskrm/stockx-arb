"""Product-only Discord delivery. No diagnostics, no scanner test transport."""
from datetime import datetime
import hashlib
import json
from urllib.parse import urlsplit

from .models import utcnow
from .sourcing_market import recent

LEDGER = "sourcing:discord:v1"


def safe_url(url):
    try:
        if url and urlsplit(url).scheme == "https" and not any(c in url for c in "<>\r\n "):
            return f"<{url}>"
    except ValueError:
        pass
    return ""


def source_key(row, o):
    return hashlib.sha256(json.dumps([row["key"], o["shop"], o.get("channel","web"),
        o.get("location"), o.get("promotion"), o.get("url")]).encode()).hexdigest()[:24]


def opportunities(report, now, cfg):
    """Yield distinct priced supply options, including conditional and ask-only leads."""
    if not recent(report["at"], now, 10):
        return
    for row in report["rows"]:
        markets = {m["venue"]:m for m in row["markets"] if recent(m["at"], now, cfg.sourcing.market_age_minutes)}
        if not markets:
            continue
        heading = f'{row["name"][:110]} · {row["sku"]} · ' + (
            f'EU {row["eu"]}' if row["eu"] else f'US {row["us"]}')
        for o in row["offers"]:
            if o.get("expires") and datetime.fromisoformat(o["expires"]) <= now:
                continue
            if o["channel"] != "lot" and not recent(o["observed_at"],now,
                    5 if o["channel"] == "branch" else cfg.inventory.stock_refresh_minutes):
                continue
            units = o["units"]
            asks = o["asks"]
            if any(u["venue"] not in markets or (u["depth_at"] and not recent(u["depth_at"],now,5))
                   for u in units):
                continue
            asks = [a for a in asks if a["venue"] in markets]
            if not units and not asks:
                continue
            kind = "Discount scenario" if o["promotion"] else "Bid lead" if units else "Ask opportunity"
            if (units and not o["promotion"] and o["channel"] == "web"
                    and recent(o["observed_at"], now, 5)
                    and all(recent(markets[u["venue"]]["at"], now, 5) for u in units)):
                kind = "Sell now"
                asks = []  # keep the live bid channel free of listing scenarios
            lines = [f'{o["shop"]} · {o.get("location") or "online"} · €{o["cost"]:.2f} per pair']
            if o["channel"] == "branch":
                lines.append("Shelf signal only. Check availability and the branch price.")
            if o["channel"] == "lot":
                lines.append("Supplier lot. Verify authenticity, condition and all costs.")
            if o["channel"] == "web" and o["shop"] in ("overkill", "beamhill_fi", "sportpoint_lt", "outlet_ee"):
                lines.append("Delivery included in estimated cost. Check arrival before committing to a sale.")
            if o["promotion"]:
                lines.append("Conditional on " + o["promotion"][:90])
            if units:
                lines.append(f'{len(units)} pair(s) · estimated total €{o["total"]:+.2f}')
                for u in units[:3]:
                    lines.append(f'{u["venue"]} bid {u["currency"]} {u["price"]:g} → €{u["profit"]:+.2f}')
            if asks:
                lines.append("Possible ask, sale not guaranteed")
                for a in asks:
                    lines.append(f'{a["venue"]} {a["currency"]} {a["price"]:g} → €{a["profit"]:+.2f}')
            venues = sorted({x["venue"] for x in units+asks})
            if any(not recent(markets[name]["at"], now, 5) for name in venues):
                lines.append("Cached market evidence only. Verify the current price.")
            lines.append("Recheck before buying · " + " / ".join(
                f'{name} {markets[name]["at"][11:16]} UTC' for name in venues))
            lines.extend([safe_url(o["url"]), *(safe_url(markets[name]["url"]) for name in venues)])
            value = o["total"] if units else max(a["profit"] for a in asks)
            yield source_key(row,o), [kind,venues,len(units)], value, o["cost"], (
                f"Sourcing · {kind}\n{heading}\n" + "\n".join(filter(None,lines)))[:1950]
        for ref in row["references"]:
            if not ref.get("local") or not recent(ref["at"],now,cfg.inventory.stock_refresh_minutes):
                continue
            cap = max(m["max_cost"] for m in markets.values())
            if ref["cost"] > cap:
                continue
            text = (f'Sourcing · regional pickup lead\n{heading}\n{ref["shop"]} · €{ref["cost"]:.2f} '
                    f'onsite · €{cap:.2f} maximum including transport to Estonia.\n'
                    f'Check collection, bid and delivery before buying.\n{safe_url(ref["url"])}')
            yield source_key(row,ref), ["pickup"], cap-ref["cost"], ref["cost"], text
    bulk = report.get("bulk")
    if bulk and recent(report["at"],now,5):
        rows = {r["key"]: r for r in report["rows"]}
        details = []
        for item in bulk["items"]:
            r = rows[item["key"]]
            details.append(f'{item["shop"]} · {r["sku"]} · ' +
                           (f'EU {r["eu"]}' if r["eu"] else f'US {r["us"]}') +
                           f' · €{item["cost"]:.2f} → €{item["profit"]:+.2f}')
        key = hashlib.sha256(str(sorted(i["key"] for i in bulk["items"])).encode()).hexdigest()[:24]
        yield key, ["bulk"], bulk["savings"], 0, (
            f'Sourcing · bulk shipping scenario · €{bulk["savings"]:.2f} potential saving\n'
            'Requires all these eligible StockX sales in the same parcel. Check bids first.\n' +
            "\n".join(details))


async def deliver(cfg, db, report, notifier, *, monitor=None):
    if (not cfg.sourcing.discord or cfg.notifications.method != "discord" or not (notifier or monitor)
            or cfg.alerts.max_per_scan <= 0
            or cfg.execution_country != "EE" or cfg.operator_profile_id):
        return 0
    now = utcnow()
    sent = {k:v for k,v in json.loads(db.kv_get(LEDGER) or "{}").items()
            if recent(v["at"],now,7*1440)}
    count = 0
    for key, state, value, cost, text in opportunities(report,now,cfg):
        if not recent(report["at"],utcnow(),10):
            break
        old = sent.get(key)
        if old and old["state"] == state and cost >= old["cost"] and (
                value <= old["value"] or value - old["value"] < cfg.alerts.re_alert_profit_delta_eur):
            continue
        destination = monitor if state[0] == "Sell now" else notifier
        if not destination:
            continue
        if not await destination.send(text):
            # One failed webhook must not block the other channel.
            if destination is monitor:
                monitor = None
            else:
                notifier = None
            continue
        sent[key] = dict(state=state,value=value,cost=cost,at=utcnow().isoformat())
        db.kv_set(LEDGER,json.dumps(sent))
        count += 1
        if count >= cfg.alerts.max_per_scan:
            break
    return count
