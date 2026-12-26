"""Alias EU Sell Now bids sourced from Packet (pckt.sh).

Packet support confirmed on 2026-11-20 that Estonia sellers use Alias region 2
and highest_offer_cents maps to Sell Now. The validated, fresh response contract
can qualify; unscoped/legacy data and Sell Fast/Global Lowest never qualify.

Alias prices are USD cents (its unsuffixed *_cents fields equal the *_usd
ones in Packet's own examples). They are converted at a live USD->EUR rate,
less fx_spread_pct for what the bank or PayPal takes converting the payout.
No rate = no GOAT price: a guessed rate is still a guess.

Same rules as the StockX side:
- the product match is an exact style-code match on the SKU, never fuzzy;
- the size match is exact (US number and gender tag both equal), never a
  conversion guess — a size with no exact counterpart has no GOAT price;
- every failure degrades to "no GOAT data", never to an exception in the
  scan: StockX pricing must keep working when Packet is down or out of credits.
"""
from __future__ import annotations

import logging
import asyncio
import math
import re
import time
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Optional
from xml.etree.ElementTree import ParseError

import httpx

from ..config import GoatConfig
from ..db import Database
from .operations import PacketOperations
from . import ecb
from ..matching import _letter, normalize_style_code, style_ids_match
from ..product_codes import remember_search, search_text
from ..models import GoatProduct, GoatSizeQuote, RetailSize, StockXProduct, StockXVariant
from .client import (AliasPrices, PacketBudgetExhausted, PacketDiscoveryDeferred,
                     PacketProviderCreditsExhausted, PacketClient, PacketError,
                     PacketUnavailable, validate_alias_prices)

log = logging.getLogger(__name__)

BUDGET_LOG_EVERY_S = 3600
# After Packet stops answering at all (network failure or 5xx after every
# retry), stay away this long. Without it each near-miss product sat through
# ~100 s of retries during an outage, stalling the StockX side of the scan.
OUTAGE_PAUSE_S = 900
FX_KV_KEY = "fx:USD:EUR"
FX_RETRY_KEY = FX_KV_KEY + ":retry"
FX_SOURCE_KEY = FX_KV_KEY + ":source"
FX_MAX_STALE = timedelta(hours=24)     # on a failed refresh, an older rate
                                       # still beats no GOAT data at all


def packet_snapshot_key(product_id: str) -> str:
    """Never reuse a global/legacy snapshot as an explicitly scoped EU quote."""
    return f"packet:EU:USD:new:good:sell-now-v3:{product_id}"


def _goat_product_from_hit(hit: dict) -> Optional[GoatProduct]:
    slug = hit.get("slug")
    raw_id = hit.get("product_template_id") or hit.get("id")
    if not slug or raw_id in (None, ""):
        return None                    # the prices endpoint needs the slug
    if isinstance(raw_id, float) and raw_id.is_integer():
        raw_id = int(raw_id)
    genders = hit.get("gender") if isinstance(hit.get("gender"), list) else []
    gender = hit.get("single_gender") or (genders[0] if len(genders) == 1 else None)
    return GoatProduct(product_id=str(raw_id), slug=slug,
                       sku=hit.get("sku") or None,
                       name=hit.get("name") or hit.get("nickname") or None,
                       gender=str(gender).lower() if gender else None)


def match_goat_hits(code: str, hits: Iterable[dict]) -> tuple[Optional[GoatProduct], int]:
    """The ONE GOAT product whose SKU is exactly this style code.

    Returns (product, number of distinct matching products). More than one
    distinct match is ambiguous and returns no product: GOAT sometimes keeps
    separate templates for a reissue under one code, and pricing against the
    wrong one is the same error as buying the wrong shoe."""
    found: dict[str, GoatProduct] = {}
    for hit in hits:
        if not style_ids_match(code, hit.get("sku"), hit.get("name")):
            continue
        gp = _goat_product_from_hit(hit)
        if gp is not None:
            found.setdefault(gp.product_id, gp)
    if len(found) == 1:
        return next(iter(found.values())), 1
    return None, len(found)


# --- parsing ------------------------------------------------------------------

def _cents(value: Any) -> Optional[float]:
    """Packet sends money as string cents ("15500"). None if absent or <= 0."""
    if isinstance(value, bool) or value in (None, ""):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return amount / 100.0 if math.isfinite(amount) and amount > 0 else None


def _size_label(value: Any) -> Optional[str]:
    if isinstance(value, bool) or value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return f"{value:g}"            # 10.0 -> "10", 10.5 -> "10.5"
    return str(value).strip() or None


def parse_alias_prices(raw: Any, usd_to_eur: float,
                       fx_spread_pct: float) -> list[GoatSizeQuote]:
    """Highest offer per size from /v1/alias/prices, converted to EUR.

    Rows for any condition other than new + good box are skipped even though
    the request already filters on them: a used or no-box offer prices a
    different item than the sealed pair bought at retail."""
    rows = raw.get("availability") if isinstance(raw, dict) else None
    best: dict[str, float] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        v = row.get("variant") or {}
        if v.get("product_condition") not in (None, "", "PRODUCT_CONDITION_NEW"):
            continue
        if v.get("packaging_condition") not in (
                None, "", "PACKAGING_CONDITION_GOOD_CONDITION"):
            continue
        size = _size_label(v.get("size"))
        usd = _cents(row.get("highest_offer_cents"))
        if size is None or usd is None:
            continue
        best[size] = max(best.get(size, 0.0), usd)
    keep = usd_to_eur * (1 - fx_spread_pct)
    return [GoatSizeQuote(size=s, offer_usd=round(usd, 2), usd_to_eur=keep,
                          source="packet_alias_prices",
                          highest_offer=round(usd * keep, 2), currency="EUR")
            for s, usd in best.items()]


def parse_alias_sell_now(raw: AliasPrices, usd_to_eur: float,
                         fx_spread_pct: float) -> list[GoatSizeQuote]:
    """Use the documented Alias seller bid, never Sell Fast/Global Lowest.

    Packet support's EE account and field mapping confirmed this contract on
    2026-11-20. GOAT's buyer-side highest offers are a different market view.
    Untyped legacy input intentionally remains ineligible.
    """
    if not isinstance(raw, AliasPrices):
        return parse_alias_prices(raw, usd_to_eur, fx_spread_pct)
    validated = validate_alias_prices(raw, raw.slug)
    if not (math.isfinite(usd_to_eur) and .2 < usd_to_eur < 5
            and math.isfinite(fx_spread_pct) and 0 <= fx_spread_pct < 1):
        return []
    keep = usd_to_eur * (1 - fx_spread_pct)
    quotes = []
    for row in validated['availability']:
        usd = _cents(row.get('highest_offer_cents'))
        if usd is None:
            continue
        v = row['variant']
        quotes.append(GoatSizeQuote(size=_size_label(v['size']),
            offer_usd=usd, usd_to_eur=keep, highest_offer=round(usd * keep, 2),
            source='packet_alias_eu_sell_now_v1', country_code='EE',
            alias_region_id='2', product_slug=raw.slug,
            product_condition=v['product_condition'], packaging_condition=v['packaging_condition'],
            price_field='highest_offer_cents', fetched_at=raw.fetched_at, response_date=raw.response_date))
    return quotes


def parse_fx(raw: Any, base: str, quote: str) -> Optional[float]:
    """Units of `quote` per 1 `base` from Packet's Yahoo FX body.

    Reads the direction from the symbol, never from the request: Packet's own
    example answers from=USD&to=EUR with symbol EURUSD=X (USD per EUR), so
    trusting the parameter order would invert the rate."""
    try:
        meta = raw["chart"]["result"][0]["meta"]
        price = float(meta["regularMarketPrice"])
        m = re.fullmatch(r"([A-Z]{3})([A-Z]{3})=X", meta.get("symbol") or "")
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    if price <= 0:
        return None
    # Yahoo also writes USD/EUR as EUR=X. Accept that shorthand only when
    # BOTH the output currency and an explicit pair name corroborate it.
    if (not m and base == "USD" and meta.get("symbol") == f"{quote}=X"
            and meta.get("currency") == quote
            and f"{base}/{quote}" in (meta.get("shortName"), meta.get("longName"))):
        rate = price
    elif m and m.groups() == (base, quote):
        rate = price
    elif m and m.groups() == (quote, base):
        rate = 1 / price
    else:
        return None
    return rate if 0.2 < rate < 5 else None


# --- size matching ------------------------------------------------------------

_SIZE_RE = re.compile(
    r"^(?:(?P<pre>[A-Z]{1,2})\s*)?(?P<num>\d{1,2}(?:\.\d)?)\s*(?P<suf>[A-Z]{1,2})?$")


def size_key(label: Optional[str]) -> Optional[tuple]:
    """Comparable identity of a US size label, or None if it can't be read.

    '10' == 'US 10' == '10M' (men's is the unmarked default); '7W' == 'W 7';
    '7W' != '7' and '5Y' != '5'. A women's or youth tag that one side shows
    and the other omits is a mismatch, not an equivalence — those are
    different pairs in different boxes."""
    if not label:
        return None
    s = re.sub(r"^US\s*", "", label.strip().upper().replace(",", "."))
    if (letter := _letter(s)) is not None:
        return ("letter", letter)
    m = _SIZE_RE.match(s)
    if not m or (m.group("pre") and m.group("suf")):
        return None
    tag = m.group("pre") or m.group("suf") or ""
    if tag == "M":
        tag = ""
    return ("us", float(m.group("num")), tag)


def _stockx_key_for(variant: StockXVariant, gender: Optional[str]) -> Optional[tuple]:
    """The StockX variant's size in the system Alias labels this product in,
    keyed like an untagged Alias label — or None when there is no exact one.

    Alias writes plain numbers in the product's own gender system (verified
    live 2026-10-27: on the women's Dunk DD1503-101, "9" = women's 9 = men's
    7.5). So a women's product is compared against StockX's typed "us w"
    conversion, never against variantValue, whose gender is not explicit.
    Youth/kids products are not compared at all."""
    primary = size_key(variant.size)
    if primary and primary[0] == 'letter':
        return primary
    if gender == "women":
        key = size_key(variant.conversions.get("us w"))
        if key is None or key[0] != "us" or key[2] not in ("", "W"):
            return None
        return ("us", key[1], "")
    if gender not in (None, "men", "unisex"):
        return None
    return size_key(variant.size)


def quote_for_variant(variant: StockXVariant, quotes: Iterable[GoatSizeQuote],
                      gender: Optional[str] = None, size_map=None) -> Optional[GoatSizeQuote]:
    """The GOAT quote for exactly this StockX size, or None. Only US-system
    StockX variants are compared (Alias labels shoes in US); two GOAT labels
    that read as the same size are ambiguous and match nothing. `gender` is
    the Alias product's (GoatProduct.gender)."""
    if (variant.size_system or "US").upper() not in {"US", "LETTER"}:
        return None
    if size_map:
        from .sizes import label_key
        want = label_key(variant.size, numeric=True)
        if (variant.size or '').strip().upper() in {'', 'MISC'} and len(size_map) == 1 and set(size_map.values()) == {'OS'}:
            want = 'OS'
        if want is None:
            return None
        hits = [q for q in quotes if label_key(size_map.get(q.size), numeric=True) == want]
        return hits[0] if len(hits) == 1 else None
    want = _stockx_key_for(variant, gender)
    if want is None:
        return None
    hits = [q for q in quotes if size_key((size_map or {}).get(q.size, q.size)) == want]
    return hits[0] if len(hits) == 1 else None


def quote_for_retail_size(size: RetailSize, quotes: Iterable[GoatSizeQuote],
                          product: GoatProduct) -> Optional[GoatSizeQuote]:
    """Exact retailer-published US size on the same SKU, without an EU guess."""
    if size.uk_size:
        return None  # Only the matched StockX chart can resolve a UK suffix.
    system = (size.system or "").upper().replace(" ", "")
    from .sizes import label_key
    want = label_key(size.label, numeric=system == 'LETTER')
    if (size.label.strip().upper() == 'MISC' and product.category in {'bags', 'accessories'}
            and len(product.size_map) == 1 and set(product.size_map.values()) == {'OS'}):
        want = 'OS'
    if want is not None:
        if not product.size_map:
            return None
        hits = [q for q in quotes if label_key(product.size_map.get(q.size), numeric=True) == want]
        return hits[0] if len(hits) == 1 else None
    label = size.us_size or (size.label if system in {"US", "USM", "USW"} else None)
    if not label or product.gender not in (None, "men", "women", "unisex"):
        return None
    key = size_key(label)
    if key is None or key[0] != "us":
        return None
    raw_label = re.sub(r'^US\s*', '', label.upper()).strip()
    explicit_mens = raw_label.startswith('M') or raw_label.endswith('M')
    tag = key[2] or ('M' if explicit_mens else {"USM": "M", "USW": "W"}.get(system, ""))
    if tag and tag != ("W" if product.gender == "women" else "M"):
        return None
    hits = [q for q in quotes if size_key(q.size) == ("us", key[1], "")]
    return hits[0] if len(hits) == 1 else None


def drop_implausible(quotes: list[GoatSizeQuote], reference: Optional[float],
                     max_multiple: float, label: str) -> list[GoatSizeQuote]:
    """Backstop: an offer far above anything StockX shows for the product
    (MSRP, ask, bid) is a data error, not a windfall. Without a reference
    there is nothing to check against, so nothing is trusted."""
    if not reference or reference <= 0:
        return []
    ceiling = reference * max_multiple
    kept = [q for q in quotes
            if q.highest_offer is None or q.highest_offer <= ceiling]
    if len(kept) < len(quotes):
        log.warning("GOAT offers for %s: dropped %d above EUR %.0f "
                    "(%.0fx the StockX reference) as implausible",
                    label, len(quotes) - len(kept), ceiling, max_multiple)
    return kept


class GoatMarket:
    """Resolution + offers + FX with SQLite caching, budget and failures."""

    def __init__(self, client: PacketClient, db: Database, cfg: GoatConfig):
        self.client = client
        self.db = db
        self.cfg = cfg
        self.operations = PacketOperations(db)
        self.deferred_reason = None
        self.disabled_reason: Optional[str] = None
        self._budget_logged_at = 0.0
        self._paused_until = 0.0
        self.last_error: Optional[str] = None
        paused = db.kv_get("packet:provider_pause_until")
        if not paused and cfg.daily_credit_budget is not None:
            paused = db.kv_get("packet:pause_until")
        if paused:
            remaining = (datetime.fromisoformat(paused) - datetime.now(timezone.utc)).total_seconds()
            self._paused_until = time.monotonic() + max(0, remaining)

    @property
    def active(self) -> bool:
        return (self.disabled_reason is None
                and time.monotonic() >= self._paused_until)

    async def close(self) -> None:
        await self.client.close()

    async def prepare_product(self, product, retail):
        from .sizes import prepare_sizes
        return await prepare_sizes(self, product, retail)

    def _handle(self, e: Exception, what: str) -> None:
        self.last_error = str(e)
        if isinstance(e, PacketUnavailable):
            self.disabled_reason = f"{e.status}: {e.message}"
            log.error("Packet refused %s (%s) — GOAT pricing disabled for "
                      "this run; StockX pricing continues. 401 = bad "
                      "PACKET_API_KEY", what, self.disabled_reason)
        elif isinstance(e, PacketDiscoveryDeferred):
            # A discovery limit must never pause the independent confirmation pool.
            return
        elif isinstance(e, PacketBudgetExhausted):
            now = time.monotonic()
            self._paused_until = max(self._paused_until, now + e.retry_after_s)
            key = ("packet:provider_pause_until" if isinstance(e, PacketProviderCreditsExhausted)
                   else "packet:pause_until")
            self.db.kv_set(key, (datetime.now(timezone.utc)
                           + timedelta(seconds=e.retry_after_s)).isoformat())
            if now - self._budget_logged_at > BUDGET_LOG_EVERY_S:
                self._budget_logged_at = now
                log.warning("%s — skipping GOAT until it frees up", e)
        elif isinstance(e, PacketError) and e.status == 0:
            self._paused_until = time.monotonic() + OUTAGE_PAUSE_S
            log.warning("Packet unreachable on %s (%s) — pausing GOAT for "
                        "%d min, StockX continues", what, e.message,
                        OUTAGE_PAUSE_S // 60)
        else:
            log.warning("GOAT %s failed: %s", what, e)

    async def resolve(self, sx_product: Optional[StockXProduct],
                      codes: list[str]) -> Optional[GoatProduct]:
        """GOAT product for a resolved StockX product, cached per StockX id.
        Transient failures are not cached, so they are retried next time."""
        self.last_error = None
        self.deferred_reason = None
        if not self.operations.allowed(codes):
            self.deferred_reason = 'Outside the bounded GOAT pilot cohort'
            return None
        cache_key = sx_product.product_id if sx_product else "sku:" + (codes[0] if codes else "")
        requested = [c for c in codes if c] or ([sx_product.style_id] if sx_product and sx_product.style_id else [])
        if not requested:
            self.last_error = 'Missing product SKU; GOAT match UNKNOWN'
            return None
        canonical_key = 'sku:' + requested[0]

        def exact(product):
            return any(style_ids_match(code, product.sku, product.name) for code in requested)

        # StockX sometimes groups several manufacturer codes under one id.
        # GOAT's seller listing must match the actual retailer code, so a
        # per-SKU result takes precedence over the grouped StockX cache.
        cached = self.db.get_goat_product(canonical_key, self.cfg.negative_cache_days)
        if cached is not None and cached[0] is not None and not exact(cached[0]):
            cached = None
        if cached is None and canonical_key != cache_key:
            legacy = self.db.get_goat_product(cache_key, self.cfg.negative_cache_days)
            if legacy is not None:
                if legacy[0] is not None and exact(legacy[0]):
                    cached = legacy
                elif (legacy[0] is None and sx_product and sx_product.style_id
                      and not re.search(r'[/,]', sx_product.style_id)
                      and any(style_ids_match(code, sx_product.style_id, sx_product.title) for code in requested)):
                    cached = legacy  # retain safe, identity-specific negative-cache savings
        if cached is not None:
            self.operations.reuse('catalog')
            return cached[0]
        if not self.active:
            return None
        tried: list[str] = []
        # Do not fall back from the retailer SKU to another code inside a
        # grouped StockX listing when GOAT has no listing for the actual SKU.
        for code in requested:
            for part in re.split(r"[/,]", code):
                part = part.strip()
                if part and part not in tried:
                    tried.append(part)
        ambiguous = False
        for code in tried[:2]:       # one search almost always settles it
            try:
                query = search_text(self.db, code, "alias")
                hits = await self.client.alias_search(query)
                remember_search(self.db, code, "alias", query)
            except (PacketError, PacketBudgetExhausted) as e:
                self._handle(e, "search")
                return None
            product, n = match_goat_hits(code, hits)
            ambiguity_key = "alias:ambiguous:" + normalize_style_code(code)
            if n > 1:
                self.db.kv_set(ambiguity_key, "1")
            elif product and self.db.kv_get(ambiguity_key):
                self.db.kv_set(ambiguity_key, "")
            if product is not None:
                self.db.put_goat_product(cache_key, product)
                if canonical_key != cache_key:
                    self.db.put_goat_product(canonical_key, product)
                return product
            ambiguous = ambiguous or n > 1
        if ambiguous:
            log.info("GOAT: %s matches several GOAT products — not pricing "
                     "against any", tried[0])
        self.db.put_goat_product(cache_key, None)
        if canonical_key != cache_key:
            self.db.put_goat_product(canonical_key, None)
        return None

    def _cached_fx(self):
        now = datetime.now(timezone.utc)
        try:
            value, at = (self.db.kv_get(FX_KV_KEY) or "").split("|", 1)
            rate = float(value)
            age = now - datetime.fromisoformat(at)
            source = self.db.kv_get(FX_SOURCE_KEY) or "packet"
            if source.startswith("ecb:"):
                published = datetime.fromisoformat(source[4:]).date()
                if not 0 <= (now.date() - published).days <= 4:
                    return None, False
            if 0.2 < rate < 5 and timedelta(0) <= age < FX_MAX_STALE:
                return rate, age < timedelta(minutes=self.cfg.fx_refresh_minutes)
        except (ValueError, TypeError):
            pass
        return None, False

    def _fx_waiting(self):
        try:
            return time.time() < float(self.db.kv_get(FX_RETRY_KEY) or 0)
        except ValueError:
            return False

    async def usd_to_eur(self) -> Optional[float]:
        """One shared refresh for every SKU, including during provider outages."""
        rate, fresh = self._cached_fx()
        if fresh or not self.active or self._fx_waiting():
            return rate
        owner = self.operations.acquire(FX_KV_KEY)
        if not owner:
            return self._cached_fx()[0]
        try:
            rate, fresh = self._cached_fx()
            if fresh or self._fx_waiting():
                return rate
            source = "packet"
            try:
                value = parse_fx(await self.client.fx_rate("USD", "EUR"), "USD", "EUR")
            except (PacketUnavailable, PacketBudgetExhausted) as e:
                self._handle(e, "FX rate")
                return None
            except PacketError as e:
                # FX endpoint failures alone must not disable Alias prices.
                log.warning("Packet FX failed (status %s)", e.status)
                value = None
            if value is None:
                try:
                    value, published = await ecb.fetch_daily()
                    source = f"ecb:{published}"
                except (httpx.HTTPError, ParseError, ValueError, LookupError) as e:
                    self.db.kv_set(FX_RETRY_KEY, str(time.time() + 900))
                    log.warning("Packet and ECB FX unavailable (%s), retry in 15 min",
                                type(e).__name__)
                    return self._cached_fx()[0]
            with self.db.conn:
                self.db.conn.executemany("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)", [
                    (FX_KV_KEY, f"{value}|{datetime.now(timezone.utc).isoformat()}"),
                    (FX_SOURCE_KEY, source), (FX_RETRY_KEY, "0")])
            log.info("USD->EUR rate refreshed from %s", source)
            return value
        finally:
            self.operations.release(FX_KV_KEY, owner)

    async def quotes(self, product: GoatProduct, max_age_minutes: int
                     ) -> tuple[Optional[list[GoatSizeQuote]], bool]:
        """Share each product response across shops and concurrent processes.

        Background observations may screen candidates; only recent validated
        bids can satisfy a confirmation request. Empty success is cached too.
        """
        self.last_error = None
        key = packet_snapshot_key(product.product_id)

        def cached():
            if max_age_minutes < 0:
                return None  # explicit manual recheck; never used by the background scanner
            changed = max_age_minutes > 0 and getattr(self, 'inventory_signal', False)
            age = max_age_minutes if max_age_minutes > 0 else self.cfg.confirmation_max_age_seconds / 60
            if changed:
                # Share just-fetched product reads, including other shops' sizes.
                age = min(age, 1)
            rows = self.db.get_goat_snapshot(key, age)
            if max_age_minutes > 0 and not changed and rows is None:
                empty_for = self.cfg.refresh_minutes_nobid
                if not getattr(self, 'new_listing', False):
                    empty_for = self.db.empty_book_minutes(key, empty_for)
                no_bid = self.db.get_goat_snapshot(key, empty_for)
                if no_bid == []:
                    rows = no_bid
            if rows is None or any(q.usd_to_eur is None for q in rows):
                return None
            if max_age_minutes == 0 and any(not q.execution_verified for q in rows):
                return None
            return rows

        rows = cached()
        if rows is not None:
            self.operations.reuse('confirmation' if max_age_minutes == 0 else 'quotes')
            return rows, max_age_minutes == 0
        if not self.active or not product.slug:
            return None, False
        owner = None
        for _ in range(225):
            owner = self.operations.acquire(key)
            if owner:
                break
            await asyncio.sleep(.2)
            rows = cached()
            if rows is not None:
                self.operations.reuse('shared_quotes')
                return rows, max_age_minutes == 0
        if owner is None:
            self.last_error = 'Another process is checking this GOAT product; deferred'
            return None, False
        try:
            # Another process may have completed just before we acquired its lease.
            rows = cached()
            if rows is not None:
                self.operations.reuse('shared_quotes')
                return rows, max_age_minutes == 0
            return await self._fetch_quotes(product, max_age_minutes)
        finally:
            self.operations.release(key, owner)

    async def _fetch_quotes(self, product: GoatProduct, max_age_minutes: int
                            ) -> tuple[Optional[list[GoatSizeQuote]], bool]:
        """(quotes in EUR, newly fetched rather than cached).

        Cached within max_age_minutes; None on failure. The boolean only
        distinguishes a new provider response from our local cache.
        """
        self.last_error = None
        snapshot_key = packet_snapshot_key(product.product_id)
        if not self.active or not product.slug:
            return None, False
        try:
            with (self.client.confirmation() if max_age_minutes <= 0
                  and isinstance(self.client, PacketClient) else nullcontext()):
                rate = await self.usd_to_eur()
                if rate is None:
                    return None, False
                if isinstance(self.client, PacketClient) and getattr(self, 'inventory_signal', False):
                    raw = await self.client.alias_prices(product.slug, stock_changed=True)
                else:
                    raw = await self.client.alias_prices(product.slug)
        except PacketDiscoveryDeferred as e:
            self._handle(e, "offers")
            # Historical validated bids can ONLY trigger a fresh confirmation.
            # Model freshness checks still exclude them from live opportunities.
            return self.db.get_goat_snapshot(snapshot_key, 24 * 60), False
        except (PacketError, PacketBudgetExhausted) as e:
            self._handle(e, "offers")
            return None, False
        quotes = parse_alias_sell_now(raw, rate, self.cfg.fx_spread_pct)
        self.db.put_goat_snapshot(snapshot_key, quotes, raw)
        return quotes, True
