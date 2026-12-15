"""Build size targets from market observations, even without a purchasable retailer."""
from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from .ghost_pilot_market import anchored_ask, positive_cents
from .goat.client import validate_alias_prices
from .goat.market import packet_snapshot_key, quote_for_retail_size, quote_for_variant, size_key
from .matching import normalize_style_code, style_ids_match
from .models import GoatProduct, GoatSizeQuote, MarketData, RetailSize, StockXProduct, StockXVariant
from .scanner import _liquidity_ok, _match_retail_size
from .sourcing_plan import Quote, categories


def recent(at, now, minutes):
    try:
        if isinstance(at, str):
            at = datetime.fromisoformat(at)
        return timedelta(0) <= now - at <= timedelta(minutes=minutes)
    except (ValueError, TypeError):
        return False


def eu_label(label):
    label = re.sub(r"^EU\s*", "", label.strip().upper()).replace(",", ".")
    for glyph, text in (("⅓", " 1/3"), ("⅔", " 2/3"), ("½", ".5")):
        label = label.replace(glyph, text)
    label = " ".join(label.split()).replace(" 1/2", ".5").removesuffix(".0")
    return label if re.fullmatch(r"[1-5]\d(?:\.5| [12]/3)?", label) else None


def chart_eu(v):
    c = v.conversions
    return eu_label(c.get("eu") or c.get("eu w") or c.get("eu m") or "")


@dataclass
class Target:
    sku: str
    title: str
    gender: str | None
    msrp: float | None
    variant: StockXVariant | None
    eu: str | None
    alias: GoatSizeQuote | None
    quotes: list[Quote]

    @property
    def key(self):
        return self.quotes[0].key

    def summary(self, cfg):
        return dict(key=self.key, sku=self.sku, name=self.title, eu=self.eu,
                    us=self.variant.size if self.variant else self.alias.size,
                    tags=categories(self.title, self.gender, self.eu),
                    max_cost=max(q.ceiling(cfg) for q in self.quotes),
                    markets=[dict(key=q.key, venue=q.venue, bid=q.price or None,
                                  currency=q.currency, at=q.at.isoformat(), url=q.url,
                                  ask=q.ask, max_cost=q.ceiling(cfg)) for q in self.quotes])


@dataclass
class Style:
    variants: list[StockXVariant]
    goat: GoatProduct | None
    targets: list[Target]

    def match(self, size: RetailSize):
        """Use only the retailer's own US label or a unique exact chart mapping."""
        system = size.system.replace(" ", "").upper()
        if system == "EU":
            if not eu_label(size.label):
                return None
        elif system not in ("US", "USW", "USM"):
            return None
        if size.us_size and not size_key(size.us_size):
            return None
        if system != "EU" and not size_key(size.label):
            return None
        if system in ("USM", "USW"):
            # Match explicit gender conversions, never bare variant numbers.
            tag = system[-1]
            key = size_key(size.label)
            if key[0] != "us" or key[2] not in ("", tag):
                return None
            matches = [v for v in self.variants
                       if (mapped := size_key(v.conversions.get("us " + tag.lower())))
                       and mapped[0] == "us" and mapped[1] == key[1] and mapped[2] in ("", tag)]
            if matches:
                return next((t for t in self.targets if t.variant == matches[0]), None) if len(matches) == 1 else None
        variant, confidence = _match_retail_size(size, self.variants)
        if variant:
            if confidence != 1:
                return None
            return next((t for t in self.targets if t.variant == variant), None)
        if not self.goat:
            return None
        # A conflicting chart must never turn an ambiguous EU size into a hit.
        if system == "EU" and any(chart_eu(v) == eu_label(size.label) for v in self.variants):
            return None
        hits = [t for t in self.targets if not t.variant and t.alias]
        q = quote_for_retail_size(size, [t.alias for t in hits], self.goat)
        return next((t for t in hits if t.alias is q), None)


def _catalog(conn, cfg, counts):
    styles = defaultdict(dict)
    for payload, in conn.execute(
            "SELECT product_json FROM stockx_products WHERE found=1 AND confidence>=?",
            (max(.95, cfg.filters.alert_min_confidence),)):
        try:
            p = StockXProduct.model_validate_json(payload)
        except (ValueError, TypeError):
            counts["invalid_catalog"] += 1
            continue
        if p.style_id and (p.product_type or "sneakers").lower() in {"sneakers", "shoes", "footwear"}:
            for sku in re.split(r"[/,]", p.style_id):
                if style_ids_match(sku, p.style_id, p.title):
                    styles[normalize_style_code(sku)][p.product_id] = p
    aliases = defaultdict(dict)
    if cfg.alias.enabled and cfg.goat.enabled:
        for payload, in conn.execute("SELECT product_json FROM goat_products WHERE found=1"):
            try:
                gp = GoatProduct.model_validate_json(payload)
            except (ValueError, TypeError):
                counts["invalid_catalog"] += 1
                continue
            if gp.sku and gp.slug and style_ids_match(gp.sku, gp.sku, gp.name):
                aliases[normalize_style_code(gp.sku)][gp.product_id] = gp
    for code in sorted(styles.keys() | aliases.keys()):
        sx, gp = styles.get(code, {}), aliases.get(code, {})
        if len(sx) > 1 or len(gp) > 1:
            counts["ambiguous_styles"] += 1
        if code:
            yield code, (next(iter(sx.values())) if len(sx) == 1 else None), (
                next(iter(gp.values())) if len(gp) == 1 else None)


def _alias(conn, gp, now, age, counts):
    if not gp or getattr(gp, "size_map", None) or gp.gender not in (None, "men", "women", "unisex"):
        return [], {}
    row = conn.execute("SELECT fetched_at,quotes_json,raw_json FROM goat_snapshots "
                       "WHERE goat_product_id=?", (packet_snapshot_key(gp.product_id),)).fetchone()
    if not row or not recent(row[0], now, age):
        return [], {}
    try:
        raw = validate_alias_prices(json.loads(row[2]), gp.slug)["availability"]
        fields = {size_key(str(r["variant"]["size"])): r for r in raw}
        quotes = [GoatSizeQuote.model_validate(x) for x in json.loads(row[1])]
        valid = []
        for q in quotes:
            source = fields.get(size_key(q.size), {})
            if (q.validated_sell_now_source and q.product_slug == gp.slug
                    and q.offer_usd == positive_cents(source.get("highest_offer_cents"))
                    and recent(q.fetched_at, now, age) and recent(q.response_date, now, age)):
                valid.append(q)
        if len({size_key(q.size) for q in valid}) != len(valid):
            raise ValueError("duplicate Alias sizes")
        return valid, fields
    except (RuntimeError, ValueError, TypeError, KeyError, AttributeError):
        counts["invalid_alias"] += 1
        return [], {}


def _stockx(conn, sx, now, age, counts):
    variants, markets = [], {}
    if not sx:
        return variants, markets
    for vid, payload, at, market in conn.execute("""
        SELECT v.variant_id,v.variant_json,m.fetched_at,m.data_json FROM stockx_variants v
        LEFT JOIN market_snapshots m ON m.variant_id=v.variant_id AND m.product_id=v.product_id
        WHERE v.product_id=?""", (sx.product_id,)):
        try:
            v = StockXVariant.model_validate_json(payload)
            if v.product_id != sx.product_id or v.variant_id != vid or not v.size:
                continue
            variants.append(v)
            if not market or not recent(at, now, age):
                continue
            data = MarketData.model_validate_json(market)
            if (data.variant_id == vid and data.currency == "EUR" and "fetched_at" in data.model_fields_set
                    and recent(data.fetched_at, now, age)
                    and all(x is None or math.isfinite(x) and x >= 0
                            for x in (data.highest_bid, data.lowest_ask, data.last_sale))):
                markets[vid] = data
        except (TypeError, ValueError):
            counts["invalid_stockx"] += 1
    return variants, markets


def _alias_quote(gp, q, fields, now):
    row = fields[size_key(q.size)]
    last = (positive_cents(row.get("last_sold_price_cents"))
            if recent(row.get("last_sold_at"), now, 30 * 1440) else None)
    ask = anchored_ask(positive_cents(row.get("lowest_price_cents")), q.offer_usd, last)
    return Quote(f"Alias:{gp.product_id}:{q.size}", min(q.fetched_at, q.response_date),
                 q.offer_usd, gp.url, q.usd_to_eur, ask)


def targets(conn, cfg, now, counts):
    """Retain all variants for ambiguity checks, even ones without any bids."""
    age = cfg.sourcing.market_age_minutes
    result = {}
    seen = set()
    cutoff = (now - timedelta(minutes=age)).isoformat()
    active = {r[0] for r in conn.execute(
        "SELECT DISTINCT product_id FROM market_snapshots WHERE fetched_at>=?", (cutoff,))}
    for code, sx, gp in _catalog(conn, cfg, counts):
        rows, fields = _alias(conn, gp, now, age, counts)
        if not rows and (not sx or sx.product_id not in active):
            continue
        variants, data = _stockx(conn, sx, now, age, counts)
        if not rows and not data:
            continue
        style = Style(variants, gp, [])
        links = defaultdict(list)
        if rows:
            for v in variants:
                q = quote_for_variant(v, rows, gp.gender)
                if q:
                    links[q.size].append(v.variant_id)
        unique = {links[q.size][0]: q for q in rows if len(links[q.size]) == 1}
        for v in variants:
            quotes = []
            md = data.get(v.variant_id)
            if md and _liquidity_ok(md, cfg):
                ask = anchored_ask(md.lowest_ask, md.highest_bid, md.last_sale)
                if md.highest_bid or ask:
                    quotes.append(Quote("StockX:" + v.variant_id, md.fetched_at, md.highest_bid or 0,
                                        sx.url, ask=ask, sales=md.sales_72h, ahead=md.num_asks))
            q = unique.get(v.variant_id)
            if q:
                ref = max(sx.retail_price or 0, (md.highest_bid or 0) if md else 0,
                          (md.lowest_ask or 0) if md else 0)
                if not ref or q.highest_offer <= ref * cfg.goat.max_offer_vs_reference:
                    quotes.append(_alias_quote(gp, q, fields, now))
            if quotes:
                sku = next(s.strip() for s in re.split(r"[/,]", sx.style_id)
                           if normalize_style_code(s) == code)
                style.targets.append(Target(sku, sx.title or sku, sx.gender, sx.retail_price,
                                            v, chart_eu(v), q, quotes))
        for q in rows:
            if not links[q.size]:
                style.targets.append(Target(gp.sku, gp.name or gp.sku, gp.gender, None,
                                            None, None, q, [_alias_quote(gp, q, fields, now)]))
        style.targets = [t for t in style.targets if any(
            q.ceiling(cfg) or (q.ask and q.ceiling(cfg, q.ask)) for q in t.quotes)]
        if style.targets:
            result[code] = style
            for t in style.targets:
                if t.key not in seen:
                    counts["dual" if len(t.quotes) == 2 else t.quotes[0].venue] += 1
                    seen.add(t.key)
    return result
