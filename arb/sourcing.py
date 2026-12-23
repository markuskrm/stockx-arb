"""Join demand to independent retail, pickup and supplier observations. Never transacts."""
from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from .ghost_inventory import observe
from .inventory_store import digest
from .matching import normalize_style_code
from .product_codes import brand_consistent, code_for, market_code
from .models import RetailSize, StockXVariant, utcnow
from .retail import apply_policy, valid_price
from .regions import live_bid_retailers
from .ghost_stores import BALLZY as BRANCHES
from .retailers.base import PoliteFetcher
from .retailers.sportland_store import pickup_batch
from .scanner import _product_from_row
from .sourcing_market import eu_label, recent, targets
from .sourcing_plan import Inputs, bulk_scenario, cents, plan_units
from .sourcing_regional import SHOPS, LOCAL_ONLY, delivery

log = logging.getLogger(__name__)


def _retail(conn, cfg, styles, counts, now, *, shop=None):
    """A catalog timestamp alone cannot renew yesterday's size evidence."""
    names = {n for n, r in cfg.retailers.items() if r.enabled and getattr(r, "mode", "live") == "live"}
    if cfg.sourcing.regional:
        names.update(SHOPS)
    names.update(cfg.sourcing.discovery_retailers)
    live_shops = live_bid_retailers(cfg)      # their stock is confirmed by the live queue
    if shop is not None:
        names.intersection_update({shop})
    state = conn.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_state'").fetchone()
    join = ("LEFT JOIN inventory_state i USING(retailer,url)" if state else
            "LEFT JOIN (SELECT NULL stock_checked_at,NULL stock_error,NULL stock_hash) i ON 0")
    for row in conn.execute(f"""
        SELECT r.*,i.stock_checked_at,i.stock_error,i.stock_hash,
               CASE WHEN json_valid(r.product_json) THEN json_extract(r.product_json,'$.retailer_sku') END AS shop_sku
        FROM retail_products r {join}
        WHERE r.retailer IN (SELECT value FROM json_each(?)) AND style_code IS NOT NULL
    """, (json.dumps(list(names)),)):
        code = normalize_style_code(market_code(row["retailer"], row["style_code"], row["brand"],
                                                row["name"], row["shop_sku"]))
        if not code or (styles is not None and code not in styles):
            continue
        try:
            p = apply_policy(_product_from_row(dict(row)), cfg)
            if (not valid_price(p, cfg) or p.url != row["url"] or p.retailer != row["retailer"]
                    or normalize_style_code(code_for(p) or "") != code):
                continue
            at = row["stock_checked_at"]
            verified = (not row["stock_error"] and recent(at, now, cfg.inventory.stock_refresh_minutes)
                        and digest(p) == row["stock_hash"])
            if ((p.retailer in cfg.sourcing.discovery_retailers and p.retailer not in live_shops)
                    or p.retailer in SHOPS) and row["product_json"]:
                at = row["last_seen"]
                verified = (json.loads(row["product_json"]).get("price_verified") is True
                            and recent(at, now, cfg.inventory.stock_refresh_minutes))
            conflicts = set()
            if styles is None:
                # Inventory-only pass for missing books. Exact chart and GTIN
                # checks still run when joining bids to these listings.
                yield p, None, at, verified, conflicts
                continue
            if code_for(p) != p.style_code and any(
                    not brand_consistent(p, target) or
                    (target.alias and styles[code].goat and not brand_consistent(p, styles[code].goat))
                    for target in styles[code].targets):
                counts["brand_conflicts"] += 1
                continue
            for size in p.sizes:
                if size.ean:
                    gtin = re.sub(r"\D", "", size.ean)
                    cached = conn.execute("SELECT variant_json FROM stockx_gtins WHERE gtin=? AND found=1",
                                          (gtin,)).fetchone()
                    if cached:
                        v = StockXVariant.model_validate_json(cached[0])
                        matched = styles[code].match(size)
                        if not matched or not matched.variant or (
                                v.product_id, v.variant_id) != (matched.variant.product_id, matched.variant.variant_id):
                            conflicts.add((size.system, size.label))
                            counts["barcode_conflicts"] += 1
            yield p, styles[code], at, verified, conflicts
        except (ValueError, KeyError, TypeError):
            counts["invalid_retail"] += 1


def _today(conn, now):
    zone = ZoneInfo("Europe/Tallinn")
    date = now.astimezone(zone).date()
    rows = [(paid, payout) for at, paid, payout in conn.execute(
        "SELECT sold_at, paid_eur, payout_eur FROM sales WHERE sold_at>=?",
        ((now - timedelta(days=2)).isoformat(),))
        if datetime.fromisoformat(at).astimezone(zone).date() == date and paid and payout is not None]
    paid = sum(p for p, _ in rows)
    profit = sum(v - p for p, v in rows)
    return dict(date=str(date), sold=len(rows), paid=round(paid, 2), profit=round(profit, 2),
                return_pct=round(100 * profit / paid, 1) if paid else None)


class Board:
    def __init__(self, cfg, inputs, now):
        self.cfg, self.inputs, self.now = cfg, inputs, now
        self.depth = {b.key: b for b in inputs.depth}
        self.live_shops = live_bid_retailers(cfg)
        self.quotes = {}
        self.counts = Counter()
        self.rows = {}
        self.bulk = {}
        self.pickups = defaultdict(list)

    def offer(self, target, shop, channel, at, cost, quantity=None, *, url=None,
              location=None, minimum=1, promo=None, expires=None, tags=()):
        if cost <= 0 or cost < (target.msrp or 0) * self.cfg.filters.min_price_vs_stockx_retail_pct:
            return
        quotes = [q for q in target.quotes if q.venue != "Alias" or target.msrp
                  or q.price * q.fx <= cost * self.cfg.goat.max_offer_vs_reference]
        if not quotes:
            return
        self.quotes[target.key] = target.quotes
        plan = plan_units(self.cfg, quotes, self.depth, self.now, cost, quantity, minimum)
        # A bid can clear the live scanner's floor but miss the higher sourcing
        # target. Do not send the same size as an ask-only lead in that case.
        live_bid_at = None
        if channel == "web" and not promo and shop in self.live_shops:
            live_bid_at = max((q.at for q in quotes if q.price
                               and (profit := q.pnl(self.cfg, cost).profit) > 0
                               and profit >= self.cfg.filters.min_profit_eur), default=None)
        if channel == "web" and not promo and shop in ("sportland", "ballzy", "teamsport", "reede"):
            for q in quotes:
                if q.venue == "StockX" and q.price and recent(q.at, self.now, 5) and recent(at, self.now, 5):
                    profit = q.pnl(self.cfg, cost).profit
                    if q.key not in self.bulk or self.bulk[q.key]["profit"] < profit:
                        self.bulk[q.key] = dict(key=q.key, shop=shop, cost=cost, profit=profit)
        if minimum > 1 and not plan["units"]:
            # An MOQ cannot be justified with speculative asks.
            plan["asks"] = []
        self.rows[target.key]["offers"].append(dict(
            shop=shop, channel=channel, location=location, observed_at=at, url=url, cost=cost,
            quantity=quantity, minimum=minimum, promotion=promo, expires=expires, tags=tags,
            live_bid_at=live_bid_at.isoformat() if live_bid_at else None,
            eligible=[q.key for q in quotes], **plan))

    def retail(self, target, product, channel, at, location=None, quantity=None):
        if product.retailer in SHOPS:
            product = product.model_copy(update={"extra_cost_eur":delivery(product.retailer, product.price),
                                                 "discount_pct":0, "sale_discount_pct":0})
        if not valid_price(product, self.cfg, target.msrp):
            return
        tags = []
        if product.on_sale:
            tags.append("Clearance")
        if channel == "web" and sum(s.in_stock is True for s in product.sizes) == 1:
            tags.append("Last size")
        cost = cents(product.landed_cost)
        self.offer(target, product.retailer, channel, at, cost, quantity, url=product.url,
                   location=location, tags=tags)
        for rule in self.inputs.promotions:
            discounted = rule.cost(product, channel, self.now)
            if discounted and discounted < cost:
                # A personal coupon may only work once. Never multiply its value.
                self.offer(target, product.retailer, channel, at, discounted, 1,
                           url=product.url, location=location, promo=rule.name,
                           expires=rule.ends.isoformat(), tags=tags + [rule.kind])

    def add_product(self, p, style, at, verified, conflicts):
        mapped = defaultdict(list)
        for size in p.sizes:
            target = style.match(size)
            if target:
                mapped[target.key].append(size)
        for target in style.targets:
            row = self.rows[target.key]
            matches = mapped[target.key]
            size = matches[0] if len(matches) == 1 else None
            if size and (size.system, size.label) in conflicts:
                continue
            exact = p.for_size(size) if size else p
            if not valid_price(exact, self.cfg, target.msrp):
                continue
            has_stock = verified and size and size.in_stock is True and p.in_stock
            if has_stock:
                if p.retailer in LOCAL_ONLY:
                    row["references"].append(dict(shop=p.retailer,url=p.url,status="local pickup / verify transport",
                                                  cost=exact.price,at=at,local=True))
                    row["tags"].append("Regional lead")
                    continue
                qty = p.units_by_size.get(size.label) if p.retailer == "rademar" else None
                self.retail(target, exact, "web", at, quantity=qty)
            else:
                status = ("unverified" if not verified else "out" if not p.in_stock
                          or (size and size.in_stock is False) else "unknown size")
                row["references"].append(dict(shop=p.retailer, url=p.url, status=status,
                                              cost=cents(exact.landed_cost), at=at))
            if p.retailer not in ("sportland", "ballzy"):
                continue
            label = eu_label(size.label) if size and size.system.upper() == "EU" else target.eu
            if not label or len(matches) > 1:
                continue
            if not size:
                # Missing online sizes need a unique EU conversion, never a guess.
                if any(eu_label(s.label) == label for s in p.sizes if s.system.upper() == "EU"):
                    continue
                if style.match(RetailSize(label=label)) is not target:
                    continue
            costs = [exact.landed_cost]
            for promo in self.inputs.promotions:
                value = promo.cost(exact, "branch", self.now)
                if value:
                    costs.append(value)
            gap = row["max_cost"] - min(costs)
            # Favor missing online sizes. Check close calls too, since branch prices can differ.
            if gap >= -10 or any(q.ask and q.ceiling(self.cfg, q.ask) >= min(costs)
                                 for q in target.quotes):
                self.pickups[p.retailer, p.url].append((not has_stock, gap, target, exact, label))

    def add_lots(self, styles):
        for lot in self.inputs.lots:
            if not lot.observed_at <= self.now < lot.expires_at:
                self.counts["inactive_lots"] += 1
                continue
            style = styles.get(normalize_style_code(lot.sku))
            t = style.match(RetailSize(system=lot.system, label=lot.size)) if style else None
            if not t:
                self.counts["unmatched_lots"] += 1
                continue
            self.offer(t, lot.source, "lot", lot.observed_at.isoformat(), float(lot.landed_eur),
                       lot.quantity, location=lot.lot, url=str(lot.url) if lot.url else None,
                       minimum=lot.minimum, expires=lot.expires_at.isoformat(), tags=[lot.source])

    def prepare(self, conn):
        styles = targets(conn, self.cfg, self.now, self.counts)
        discontinued = {normalize_style_code(code) for code in self.inputs.discontinued}
        for code, style in styles.items():
            for t in style.targets:
                self.rows.setdefault(t.key, dict(t.summary(self.cfg), offers=[], references=[]))
                if code in discontinued:
                    self.rows[t.key]["tags"].append("Discontinued")
        for args in _retail(conn, self.cfg, styles, self.counts, self.now):
            self.add_product(*args)
        self.add_lots(styles)
        self.today = _today(conn, self.now)
        return self

    def choose(self, limit, cursor):
        ranked = sorted(self.pickups, key=lambda k: (max((x[0], x[1]) for x in self.pickups[k]), k),
                        reverse=True)
        self.counts["pickup_candidates"] = len(ranked)
        if len(ranked) <= limit:
            return ranked, 0
        hot = limit // 2
        rotation = ranked[hot:]
        i = cursor % len(rotation)
        return ranked[:hot] + (rotation[i:] + rotation[:i])[:limit-hot], (i + limit-hot) % len(rotation)

    def branches(self, entries, at, stock, amounts):
        if not recent(at, utcnow(), 5):
            self.counts["pickup_unknown"] += 1
            return
        self.counts["pickup_checked"] += 1
        for _, _, t, p, label in entries:
            by_size = stock.get(label)
            price = amounts.get(label)
            state = "unknown" if by_size is None else "out" if not by_size else "signal"
            self.rows[t.key]["references"].append(dict(shop=p.retailer, url=p.url,
                status="branch " + state, cost=price, at=at, locations=list(by_size or {})))
            for location, qty in (by_size or {}).items():
                if price:
                    current = p.model_copy(update={"price": price, "on_sale": bool(
                        p.list_price and price < p.list_price) if p.price != price else p.on_sale})
                    self.retail(t, current, "branch", at, location, qty)

    def report(self, previous=None):
        """One mutually exclusive supply plan per target. Never add alternate sources."""
        stats = self.counts.copy()
        prev = {r["key"]: r for r in (previous or {}).get("rows", [])}
        rows, used = [], set()
        total, capital, units = 0, 0, 0
        fresh_profit, fresh_units = 0, 0
        bulk = bulk_scenario(self.cfg, self.bulk)
        if bulk:
            for item in bulk["items"]:
                row = self.rows[item["key"]]
                row["bulk"] = item
                row["tags"].append("Bulk scenario")
        for row in self.rows.values():
            offers = row["offers"]
            if self.depth:
                quotes = self.quotes.get(row["key"], [])
                for q in quotes:
                    _, book = q.levels(self.depth, self.now, 1)
                    if book:
                        market = next(m for m in row["markets"] if m["key"] == q.key)
                        market["depth"] = [[float(b.price), b.quantity] for b in sorted(
                            book.bids, key=lambda x: -x.price)[:10]]
                        market["depth_at"] = book.observed_at.isoformat()
                for o in offers:
                    if (o["quantity"] or 1) > 1:
                        allowed = [q for q in quotes if q.key in o["eligible"]]
                        plan = plan_units(self.cfg, allowed, self.depth, self.now,
                                          o["cost"], o["quantity"], o["minimum"])
                        if o["minimum"] > 1 and not plan["units"]:
                            plan["asks"] = []
                        o.update(plan)
            offers.sort(key=lambda o: (not bool(o["units"]), not (o["units"] or o["asks"]),
                                        o["promotion"] is not None, -o["total"], o["cost"]))
            best = offers[0] if offers else None
            kind = ("target" if not best else "promotion" if best["promotion"] and (best["units"] or best["asks"])
                    else "bid" if best["units"] else "ask" if best["asks"] else "watch")
            row["kind"] = kind
            stats[kind] += 1
            row["tags"] = sorted(set(row["tags"]).union(*(o["tags"] for o in offers)))
            old = prev.get(row["key"])
            row["change"] = None
            row["included"] = False
            if kind == "bid":
                markets = {m["key"] for m in row["markets"]}
                if not used.intersection(markets):
                    row["included"] = True
                    used.update(markets)
                    total += best["total"]
                    capital += best["capital"]
                    units += len(best["units"])
                    if best["channel"] == "web" and recent(best["observed_at"], self.now, 5):
                        for unit in best["units"]:
                            if any(m["venue"] == unit["venue"] and recent(m["at"], self.now, 5)
                                   for m in row["markets"]):
                                fresh_units += 1
                                fresh_profit += unit["profit"]
                if old and old["kind"] != "bid":
                    row["change"] = "Now within target"
                elif old and old.get("offers") and old["offers"][0]["cost"] > best["cost"]:
                    row["change"] = "Lower cost"
                elif not old:
                    row["change"] = "New"
            rows.append(row)
        order = ["bid", "promotion", "ask", "watch", "target"]
        rows.sort(key=lambda r: (order.index(r["kind"]),
            -r["offers"][0]["total"] if r["offers"] else 0, -r["max_cost"], r["key"]))
        active = [p.name for p in self.inputs.promotions if p.starts <= self.now < p.ends]
        return dict(at=self.now.isoformat(), rows=rows, counts=dict(stats), promotions=active,
                    interval=self.cfg.sourcing.refresh_minutes, bulk=bulk,
                    today=self.today, floor=max(self.cfg.sourcing.min_profit_eur,
                                                self.cfg.filters.min_profit_eur),
                    fresh_web=dict(units=fresh_units, profit=round(fresh_profit, 2)),
                    estimate=dict(units=units, profit=round(total, 2), capital=round(capital, 2)))


def prepare(cfg, inputs: Inputs, now=None):
    with closing(sqlite3.connect(cfg.db_file.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        return Board(cfg, inputs, now or utcnow()).prepare(conn)


async def check_pickups(board, db, limit, cursor=0):
    """Never infer absence on errors. Only read fixed hosts, even for imported data."""
    chosen, cursor = board.choose(limit, cursor)
    for shop in ("sportland", "ballzy"):
        group = {url.split("?")[0].rstrip("/").rsplit("/", 1)[-1]: board.pickups[name, url]
                 for name, url in chosen if name == shop}
        if not group:
            continue
        fetcher = PoliteFetcher(board.cfg.retailers[shop].request_delay_seconds, db=db)
        try:
            if shop == "sportland":
                keys = {slug: items[0][3].style_code for slug, items in group.items()}
                result = await pickup_batch(fetcher, keys, include_shelf_signals=True, approved_only=True)
                for slug, entries in group.items():
                    board.branches(entries, *result.get(slug, (None, {}, {})))
            else:
                for slug, entries in group.items():
                    try:
                        labels = {item[-1] for item in entries}
                        at, stores, price = await observe(fetcher, slug, labels)
                        stock = {}
                        for label in labels:
                            hits = {BRANCHES[k]: None for k, sizes in stores.items() if label in sizes}
                            if hits or BRANCHES.keys() <= stores.keys():
                                stock[label] = hits
                        board.branches(entries, at, stock, dict.fromkeys(labels, price))
                    except (ValueError, TypeError, KeyError, OverflowError):
                        board.counts["pickup_unknown"] += 1
        except (ValueError, TypeError, KeyError, OverflowError, AttributeError):
            log.warning("Sourcing pickup response unavailable for %s", shop)
            board.counts["pickup_unknown"] += len(group)
        finally:
            await fetcher.close()
    return cursor
