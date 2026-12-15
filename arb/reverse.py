"""Durable, event-driven reverse sourcing for the main Estonian scanner."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import logging
import re
from uuid import uuid4

from .goat.market import size_key
from .goat.operations import packet_job
from .matching import normalize_style_code, style_ids_match
from .product_codes import code_for, stockx_matches
from .models import Opportunity, utcnow
from .regions import live_bid_retailers
from .reverse_discord import payload, sync
from .reverse_market import depth, groups, labels, refresh
from .reverse_plan import allocate, pool
from .reverse_search import search
from .reverse_supply import supplies
from .sourcing_market import recent
from .sourcing_plan import load_inputs

log = logging.getLogger(__name__)
QUEUE = "reverse:queue:v1"
REPORT = "reverse:results:v1"


def enabled(cfg):
    return (cfg.sourcing.enabled and cfg.sourcing.reverse_enabled
            and cfg.execution_country == "EE" and not cfg.operator_profile_id)


def eligible(cfg, opp):
    from .style_watch import watches
    sku = code_for(opp.retail)
    us = size_key(opp.us_size or (opp.variant.size if opp.variant else None))
    if (not sku or not re.fullmatch(r"[a-zA-Z0-9._ -]{4,36}", sku) or len(normalize_style_code(sku)) < 4
            or not us or us[0] != "us" or not opp.size_label or opp.retail.size_stock_unverified
            or opp.match_confidence < max(.95, cfg.filters.alert_min_confidence)
            or not opp.retail.price_verified or not opp.retail.in_stock
            or (opp.retail.retailer not in live_bid_retailers(cfg)
                and not watches(cfg, opp.retail.retailer, sku))):
        return False
    if opp.stockx and (not stockx_matches(sku, opp.stockx)
                       or opp.variant.product_id != opp.stockx.product_id
                       or opp.market.variant_id != opp.variant.variant_id):
        return False
    if opp.goat and not style_ids_match(sku, opp.goat.product.sku, opp.goat.product.name):
        return False
    return bool((opp.sell_now and opp.sell_now.profit > 0 and opp.market.currency == "EUR")
                or (opp.goat and opp.goat.quote.validated_sell_now_source
                    and opp.goat.quote.product_slug == opp.goat.product.slug))


def enqueue(cfg, db, opp, *, delivered=False):
    """The live worker owns the first pair. Duplicate checks may restart a closed watch."""
    if not enabled(cfg) or not eligible(cfg, opp):
        return
    code = normalize_style_code(code_for(opp.retail))
    queue = json.loads(db.kv_get(QUEUE) or "{}")
    entry = queue.setdefault(code, dict(keys=[], due=""))
    if not delivered and opp.key in entry["keys"]:
        return
    if opp.key not in entry["keys"]:
        entry["keys"].append(opp.key)
    # Two deliveries may land in one clock tick. Always invalidate an in-flight plan.
    entry.update(due="", version=uuid4().hex)
    db.kv_set(QUEUE, json.dumps(queue))


def on_card(cfg, db, opp):
    """A later web scan of a source already on a fresh card is not a new sale."""
    if not enabled(cfg) or not eligible(cfg, opp):
        return False
    code = normalize_style_code(code_for(opp.retail))
    record = json.loads(db.kv_get(REPORT) or "{}").get(code, {})
    if not record.get("published") or not recent(record.get("at"), utcnow(), 5):
        return False
    return any(pool(opp.retail.retailer) in s.get("allocated", [])
               and (opp.variant and opp.variant.variant_id == s.get("variant")
                    or opp.goat and opp.goat.product.product_id == s.get("alias")
                    and size_key(opp.goat.quote.size) == size_key(s.get("alias_size")))
               for s in record["sizes"])


def resume(cfg, db):
    """Pick up recent confirmed deliveries on the first run, never old bid prices."""
    cutoff = (utcnow() - timedelta(minutes=cfg.sourcing.market_age_minutes)).isoformat()
    history = json.loads(db.kv_get(REPORT) or "{}")
    for at, raw in db.conn.execute("""
        SELECT last_alerted,payload_json FROM opportunities
        WHERE was_in_stock=1 AND last_profit>0 AND last_alerted>=? ORDER BY last_alerted""", (cutoff,)):
        try:
            opp = Opportunity.model_validate_json(raw)
            code = normalize_style_code(code_for(opp.retail) or "")
            if history.get(code, {}).get("at", "") < at:
                enqueue(cfg, db, opp)
        except (ValueError, KeyError, TypeError):
            continue


def summaries(db, now):
    return {k: v for k, v in json.loads(db.kv_get(REPORT) or "{}").items()
            if recent(v.get("at"), now, 24 * 60)}


def originals(cfg, db, entry):
    rows = db.conn.execute("SELECT payload_json FROM opportunities WHERE key IN "
                           "(SELECT value FROM json_each(?))", (json.dumps(entry["keys"]),))
    return [o for raw, in rows if eligible(cfg, o := Opportunity.model_validate_json(raw))]


def watch_only(group, result, inputs):
    """Conservative precheck. Any possible extra pair keeps the normal refresh."""
    reserved = {pool(o.retail.retailer) for o in group}
    if inputs.lots or any(pool(p.retailer) not in reserved or p.units_by_size for p in result.products):
        return False
    if len(result.pickups) > 1:
        return False  # independent locations can appear on separate storefronts
    for _, stores, _ in result.pickups.values():
        if any(sum(stock.values()) > 1 for stock in stores.values()):
            return False
    return True


async def evaluate(cfg, db, resolver, provider, goat, origins, inputs):
    sku = code_for(origins[0].retail)
    result = await search(cfg, db, sku, [o.retail for o in origins],
                          {labels(o) for o in origins if labels(o)})
    sizes, plans, keep, used = [], {}, [], set()
    for group in groups(origins):
        demand = await refresh(cfg, db, resolver, provider, goat, group,
                               watch_only=watch_only(group, result, inputs))
        t = demand.target
        label = (f"EU {t.eu} · " if t.eu else "") + f"US {demand.us}"
        keys = {q.key for q in t.quotes}
        if demand.pending or keys:
            keep.extend(o.key for o in group)
        if used & keys or label in plans:
            raise ValueError("Overlapping market size identities")
        used.update(keys)
        offers = list(supplies(cfg, db, demand, result, inputs, utcnow()))
        books = await depth(cfg, goat, demand, offers, inputs)
        now = utcnow()
        units = allocate(cfg, offers, t.quotes, books, now, demand.reserved)
        if units:
            plans[label] = units
        cap = max((q.ceiling(cfg) for q in t.quotes), default=None)
        sizes.append(dict(label=label, ceiling=cap, reserved=sum(demand.reserved.values()),
            variant=t.variant.variant_id if t.variant else None,
            alias=demand.style.goat.product_id if t.alias and demand.style.goat else None,
            alias_size=t.alias.size if t.alias else None,
            quotes=len(keys), books=sum(bool(q.levels(books, now, 1)[1]) for q in t.quotes),
            offers=len(offers), extra=len(units), pending=demand.pending,
            sources=[dict(shop=o.source, cost=o.cost, quantity=o.quantity) for o in offers]))
    now = utcnow()
    # A slow size or provider must never renew previously observed bids.
    plans = {k: units for k, units in plans.items() if all(
        recent(u.bid.at, now, 5) and u.offer.active(now) for u in units)}
    for size in sizes:
        units = plans.get(size["label"], [])
        size["extra"] = len(units)
        size["allocated"] = sorted({u.offer.pool for u in units})
    report = dict(sku=sku, at=now.isoformat(), checked=result.checked, sizes=sizes,
                  pickups=len(result.pickups), leads=result.leads, active=bool(keep),
                  extra=sum(map(len, plans.values())))
    return keep, report, payload(sku, origins[0].retail.name, plans)


@packet_job("Reverse sourcing")
async def step(cfg, db, resolver, provider, goat, notifier):
    queue = json.loads(db.kv_get(QUEUE) or "{}")
    if not queue:
        return False
    code = min(queue, key=lambda k: queue[k]["due"])
    entry = queue[code]
    if entry["due"] > utcnow().isoformat():
        return False
    keep = entry["keys"]
    delay = 60
    try:
        origins = originals(cfg, db, entry)
        if origins:
            current, report, body = await evaluate(
                cfg, db, resolver, provider, goat, origins, load_inputs(cfg))
        else:
            current, report, body = [], None, None
        # A concurrent live sale can consume a bid while we are checking other shops.
        if json.loads(db.kv_get(QUEUE) or "{}").get(code) != entry:
            return True
        success = await sync(cfg, db, notifier, code, body)
        if success:
            keep = current
            delay = min(cfg.sourcing.refresh_minutes, 5) * 60
        if report:
            report["published"] = bool(success and body and notifier and cfg.sourcing.discord
                                       and cfg.notifications.method == "discord" and cfg.alerts.max_per_scan > 0)
            history = summaries(db, utcnow())
            history[code] = report
            db.kv_set(REPORT, json.dumps(history))
            log.info("Reverse %s checked %d sources, %d sizes, %d additional pairs, active=%s",
                     code, len(report["checked"]), len(report["sizes"]), report["extra"], report["active"])
    except Exception as exc:
        log.warning("Reverse watch %s deferred (%s)", code, type(exc).__name__)
        # Do not keep a stale recommendation live when evidence cannot be verified.
        await sync(cfg, db, notifier, code, None)
    finally:
        queue = json.loads(db.kv_get(QUEUE) or "{}")
        if queue.get(code) == entry:
            if keep:
                queue[code].update(keys=keep, due=(utcnow() + timedelta(seconds=delay)).isoformat())
            else:
                del queue[code]
            db.kv_set(QUEUE, json.dumps(queue))
    return True


async def run_reverse(cfg, db, resolver, provider, goat, notifier):
    started = False
    while True:
        try:
            if not started:
                resume(cfg, db)
                log.info("Reverse sourcing started with %d queued styles", len(json.loads(db.kv_get(QUEUE) or "{}")))
                started = True
            if await step(cfg, db, resolver, provider, goat, notifier):
                continue
        except Exception as exc:
            log.warning("Reverse sourcing deferred (%s)", type(exc).__name__)
        await asyncio.sleep(2)
