"""Low-level Packet (pckt.sh) client for GOAT/Alias data: Bearer key, paced
requests across processes, a daily credit budget, backoff on rate limits.

Packet bills weighted credits per request from a monthly allowance (Alias
prices and search: 1 credit, the Yahoo FX rate: 0.5). Its 426 status means
"rate limited OR out of credits"; the second is not worth retrying.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Optional

import httpx

from ..config import PROJECT_ROOT, GoatConfig, data_dir
from ..db import Database
from . import budget as shared
from .operations import PacketOperations, PilotDeferred, OperatingBudgetDeferred
from ..stockx.client import (RETRY_AFTER_CAP_S, CrossProcessThrottle,
                             _retry_after_seconds)

log = logging.getLogger(__name__)

BASE_URL = "https://api.pckt.sh"
MAX_RETRIES = 3

# credits per call, from Packet's endpoint catalog (pckt.sh/docs, 2026-10-26)
COST_ALIAS = 1.0
COST_FX = 0.5
_CONFIRMATION = ContextVar("packet_confirmation", default=False)

ALIAS_NEW = "ALIAS_PRODUCT_CONDITION_NEW"
ALIAS_GOOD_BOX = "ALIAS_PACKAGING_CONDITION_GOOD_CONDITION"
# Packet support confirmed an Estonia seller address maps to Alias region 2
# (2026-11-20). This is the SELLER market, not GOAT's buyer-facing country view.
ALIAS_EU = "ALIAS_REGION_EU"
ALIAS_EU_ID = "2"


class PacketError(RuntimeError):
    def __init__(self, status: int, message: str, path: str):
        super().__init__(f"HTTP {status} on {path}: {message}")
        self.status = status
        self.message = message


class PacketUnavailable(PacketError):
    """401 (key rejected) or 403 (endpoint not on this plan). Every further
    call would fail the same way."""


class PacketBudgetExhausted(RuntimeError):
    def __init__(self, message: str, retry_after_s: float = 3600):
        super().__init__(message)
        self.retry_after_s = retry_after_s


class PacketResponseError(PacketError):
    """HTTP success with unusable data: market state remains UNKNOWN."""

    def __init__(self, status, message, path, *, reason="invalid_response"):
        super().__init__(status, message, path)
        self.reason = reason


class PacketDiscoveryDeferred(PacketBudgetExhausted):
    """Discovery allocation spent; confirmation credits remain usable."""


class PacketProviderCreditsExhausted(PacketBudgetExhausted):
    """Packet itself refused a request because the account has no credits."""


@dataclass(frozen=True)
class PacketResponse:
    body: Any
    received_at: datetime
    date: str
    age: str


class AliasPrices(dict):
    """Validated EU/new/good-box response with actual HTTP observation times."""

    def __init__(self, raw: dict, slug: str, fetched_at: datetime, response_date: datetime):
        super().__init__(raw)
        self.slug = slug
        self.fetched_at = fetched_at
        self.response_date = response_date


def validate_alias_prices(body: Any, slug: str) -> dict:
    """Require exact identity, EU response scope and new/good-box rows.

    A provider 200 {} also occurs for nonexistent products. It must never
    become a successful empty market or overwrite a previous snapshot.
    Only highest_offer_cents is a Sell Now bid. Other price fields are ignored.
    """
    path = "/v1/alias/prices"
    raw = _unwrap(body)
    rows = raw.get("availability")
    if not isinstance(rows, list) or not rows:
        reason = ("empty_body" if body == {} or body == {"response": {}} else
                  "empty_availability" if rows == [] else "missing_availability")
        raise PacketResponseError(200, "missing availability; offers UNKNOWN", path, reason=reason)
    seen = set()
    sized = []
    for row in rows:
        variant = row.get("variant") if isinstance(row, dict) else None
        if not isinstance(variant, dict):
            raise PacketResponseError(200, "missing variant; offers UNKNOWN", path, reason="missing_variant")
        if (variant.get("id") != slug
                or variant.get("product_condition") != "PRODUCT_CONDITION_NEW"
                or variant.get("packaging_condition") != "PACKAGING_CONDITION_GOOD_CONDITION"
                or str(variant.get("region_id")) != ALIAS_EU_ID):
            raise PacketResponseError(200, "identity/condition/region mismatch; offers UNKNOWN", path,
                                      reason="scope_mismatch")
        # Packet can prepend a scoped row without either a size or a bid.
        # It represents no actionable size. Never use it to establish a market
        # on its own, and never discard a bid with an ambiguous size.
        if "size" not in variant and row.get("highest_offer_cents") is None:
            continue
        size = variant.get("size")
        if (isinstance(size, bool) or not isinstance(size, (int, float))
                or not math.isfinite(size) or size <= 0 or size in seen):
            raise PacketResponseError(200, "invalid/duplicate US size; offers UNKNOWN", path,
                                      reason="invalid_size")
        seen.add(size)
        cents = row.get("highest_offer_cents")
        if cents is not None and (isinstance(cents, bool)
                or not isinstance(cents, (int, str))
                or not re.fullmatch(r"\d{1,12}", str(cents))):
            raise PacketResponseError(200, "invalid bid amount; offers UNKNOWN", path, reason="invalid_bid")
        sized.append(row)
    if not sized:
        raise PacketResponseError(200, "no sized rows; offers UNKNOWN", path, reason="no_sized_rows")
    return {**raw, "availability": sized}


def _error_message(resp: httpx.Response) -> str:
    try:
        body = resp.json()
        return (body.get("message") or body.get("detail")
                or body.get("error") or resp.text[:200])
    except Exception:
        return resp.text[:200]


class PacketClient:
    def __init__(self, api_key: str, db: Database, cfg: GoatConfig):
        self.api_key = api_key
        self.db = db
        self.cfg = cfg
        self.operations = PacketOperations(db)
        # short connect timeout: an unreachable edge must fail fast, not hold
        # a scan for minutes (2026-10-26: the UK edge dropped every connection)
        self._reservation = None
        self._http = httpx.AsyncClient(base_url=cfg.base_url or BASE_URL,
                                       timeout=httpx.Timeout(30, connect=10),
                                       event_hooks={"request": [self._require_reservation]})
        self._lock = asyncio.Lock()
        # the plan's req/s limit is per key, shared with any other arb process
        self._throttle = CrossProcessThrottle(
            str(data_dir() / ".packet_ratelimit"), cfg.min_request_interval_s)

    async def _require_reservation(self, request):
        """Last check before the real HTTP transport, even on an unconfigured host."""
        from ..packet_credentials import service_key
        if (not self.api_key or self.api_key != service_key()
                or request.url.scheme != "https" or request.url.port not in (None, 443)
                or request.url.host not in {"api.pckt.sh", "va.edge.api.pckt.sh", "kr.edge.api.pckt.sh"}
                or not shared.is_authority(self.db.conn) or self._reservation is None
                or not self.db.conn.execute(
                    "SELECT 1 FROM packet_usage WHERE id=? AND endpoint=? "
                    "AND estimated_credits>0 AND completed_at IS NULL",
                    (self._reservation, request.url.path)).fetchone()):
            raise PacketBudgetExhausted("Live Packet access requires a reservation on Railway", 300)

    async def close(self) -> None:
        await self._http.aclose()

    @contextmanager
    def confirmation(self):
        token = _CONFIRMATION.set(True)
        try:
            yield
        finally:
            _CONFIRMATION.reset(token)

    async def get(self, path: str, params: Optional[dict] = None,
                  cost: float = COST_ALIAS, *, include_metadata: bool = False) -> Any:
        """GET with pacing/budget/retry. Returns parsed JSON, None on 404.

        Every physical attempt reserves its credits atomically first, so two
        processes cannot both slip under the budget (the StockX client's A7
        rule); Packet does not bill non-2xx, so those reservations are refunded."""
        backoff = 2.0
        last = "no response"
        async with self._lock:
            for attempt in range(MAX_RETRIES + 1):
                paused = self.db.kv_get("packet:provider_pause_until")
                provider_paused = bool(paused)
                if not paused and self.cfg.daily_credit_budget is not None:
                    paused = self.db.kv_get("packet:pause_until")
                if paused:
                    remaining = (datetime.fromisoformat(paused) - datetime.now(timezone.utc)).total_seconds()
                    if remaining > 0:
                        error = PacketProviderCreditsExhausted if provider_paused else PacketBudgetExhausted
                        raise error("Packet credit cooldown active", remaining)
                if shared.configured() and not shared.is_authority(self.db.conn):
                    raise PacketBudgetExhausted("Packet cannot use a different Railway ledger", 300)
                if not self.db.goat_budget_available(cost, self.cfg.daily_credit_budget):
                    raise PacketBudgetExhausted("daily Packet credit budget reached", 300)
                await self._throttle.wait_turn()
                priority = _CONFIRMATION.get() or path == "/v1/yahoo/fx"
                limit = self.cfg.daily_credit_budget
                if limit is not None and not priority:
                    limit *= self.cfg.discovery_budget_fraction
                reservation = self.db.reserve_goat_api_request(
                    cost, limit, hourly_limit=None if priority or limit is None else max(cost, limit / 24))
                if reservation is None:
                    if not priority:
                        raise PacketDiscoveryDeferred("GOAT discovery allocation used; preserving confirmation credits", 300)
                    raise PacketBudgetExhausted(
                        f"daily Packet budget ({self.cfg.daily_credit_budget:g} "
                        "credits) reached", 300)
                usage_id = None
                try:
                    purpose = ('fx' if path == '/v1/yahoo/fx' else 'metadata' if path == '/v1/alias/product'
                               else 'discovery' if path.endswith('/search')
                               else 'confirmation' if _CONFIRMATION.get() else 'refresh')
                    try:
                        usage_id = self.operations.begin(path, purpose,
                            (params or {}).get('slug') or (params or {}).get('query'), cost)
                    except OperatingBudgetDeferred as exc:
                        error = PacketDiscoveryDeferred if exc.catalog_only else PacketBudgetExhausted
                        raise error(str(exc), exc.retry_after_s) from None
                    except PilotDeferred as exc:
                        raise PacketDiscoveryDeferred(str(exc), 900) from None
                    self._reservation = usage_id
                    try:
                        resp = await self._http.get(path, params=params, headers={
                            "Authorization": f"Bearer {self.api_key}",
                            "Accept": "application/json",
                        })
                    finally:
                        self._reservation = None
                except httpx.HTTPError as e:
                    self.operations.finish(usage_id, 0, error_kind=type(e).__name__)
                    last = f"network: {type(e).__name__}"
                    resp = None
                except BaseException as exc:
                    self.db.release_goat_api_request(reservation)
                    if usage_id is not None:
                        self.operations.finish(usage_id, 0, error_kind=(
                            "not_sent" if isinstance(exc, PacketBudgetExhausted) else "interrupted"))
                    raise
                if resp is not None:
                    self._last_usage_id = usage_id
                    self.operations.finish(usage_id, resp.status_code,
                        resp.headers.get('x-pckt-credits-remaining'))
                    if resp.status_code != 200:
                        self.db.kv_set('packet:last_error', json.dumps({'at': datetime.now(timezone.utc).isoformat(),
                            'status': resp.status_code, 'endpoint': path,
                            'reason': 'out_of_credits' if resp.status_code == 426 else 'provider_request_failed'}))
                    else:
                        self.db.kv_set('packet:last_request_success_at', datetime.now(timezone.utc).isoformat())
                if resp is None or resp.status_code != 200:
                    self.db.release_goat_api_request(reservation)
                if resp is not None:
                    if resp.status_code == 200:
                        try:
                            body = resp.json()
                        except ValueError:
                            self.operations.finish(usage_id, 200, resp.headers.get('x-pckt-credits-remaining'), 'invalid_json')
                            raise PacketResponseError(200, "invalid JSON; response UNKNOWN", path) from None
                        if include_metadata:
                            return PacketResponse(body, datetime.now(timezone.utc),
                                                  resp.headers.get("date", ""),
                                                  resp.headers.get("age", "0"))
                        return body
                    if resp.status_code == 404:
                        return None
                    if resp.status_code in (401, 403):
                        raise PacketUnavailable(resp.status_code,
                                                "Packet denied access", path)
                    message = str(_error_message(resp))
                    if resp.status_code == 426 and "credit" in message.lower():
                        self.db.kv_set("packet:provider_pause_until", (datetime.now(timezone.utc)
                                       + timedelta(hours=1)).isoformat())
                        raise PacketProviderCreditsExhausted(
                            f"Packet account is out of credits: {message}")
                    if (400 <= resp.status_code < 500
                            and resp.status_code not in (426, 429)):
                        raise PacketError(resp.status_code, "Packet request rejected", path)
                    last = f"HTTP {resp.status_code}"
                if attempt == MAX_RETRIES:
                    break
                delay = backoff * (1 + random.random() * 0.25)
                if resp is not None:
                    floor = _retry_after_seconds(resp.headers.get("Retry-After"))
                    if floor is not None:
                        delay = max(delay, floor)
                delay = min(delay, RETRY_AFTER_CAP_S)
                log.warning("Packet %s on %s — backing off %.1fs", last, path, delay)
                await asyncio.sleep(delay)
                backoff *= 2
        raise PacketError(0, f"giving up after {MAX_RETRIES} retries ({last})", path)

    # -- typed endpoint wrappers --------------------------------------------
    async def alias_search(self, query: str, limit: int = 20) -> list[dict]:
        """Alias catalog search (Algolia hits: slug, sku, product_template_id)."""
        body = await self.get("/v1/alias/search", {"query": query, "limit": limit})
        hits = _unwrap(body).get("hits")
        if not isinstance(hits, list) or any(not isinstance(h, dict) for h in hits):
            self._invalid_response()
            raise PacketResponseError(200, "missing search hits; match UNKNOWN", "/v1/alias/search")
        return hits

    async def alias_product(self, slug: str):
        return await self.get('/v1/alias/product', {'slug': slug})

    async def alias_prices(self, slug: str, *, stock_changed=False) -> AliasPrices:
        """Alias EU Sell Now bids, new + good box, in USD cents."""
        path = "/v1/alias/prices"
        unknown_key = self._unknown_price_key(slug)
        deferred = self.db.kv_get(unknown_key)
        if deferred:
            try:
                state = json.loads(deferred)
                retry_at = datetime.fromisoformat(state['retry_at'])
                if (_CONFIRMATION.get() or stock_changed) and state.get('confirmation_retry_at'):
                    retry_at = datetime.fromisoformat(state['confirmation_retry_at'])
                # The old validator rejected entire books containing a bidless
                # placeholder. Re-evaluate those legacy market failures once,
                # through the ordinary budget. Never reset empty-body retries.
                legacy_market = (state.get('reason') == 'invalid_market'
                                 and 'validation_error' not in state)
                if not legacy_market and retry_at > datetime.now(timezone.utc):
                    self.operations.reuse('unknown_cooldown')
                    raise PacketResponseError(200, "product response remains UNKNOWN; "
                        f"retry after {retry_at.isoformat()}", path)
            except (ValueError, TypeError, KeyError):
                pass
        try:
            response = await self.get(path, {
                "slug": slug, "product_condition": ALIAS_NEW,
                "packaging_condition": ALIAS_GOOD_BOX, "region": ALIAS_EU}, include_metadata=True)
        except PacketResponseError:
            self._defer_unknown_price(slug, 'invalid_transport_response', 15)
            raise
        if not isinstance(response, PacketResponse):
            self._defer_unknown_price(slug, 'missing_metadata', 15)
            raise PacketResponseError(200, "missing response metadata; offers UNKNOWN", path)
        try:
            raw = validate_alias_prices(response.body, slug)
        except PacketResponseError as error:
            self._invalid_response(error.reason)
            missing = error.reason in {'empty_body', 'empty_availability', 'missing_availability'}
            self._defer_unknown_price(slug, 'missing_availability' if missing else 'invalid_market',
                                      360 if missing else 15, validation_error=error.reason)
            raise
        try:
            date = parsedate_to_datetime(response.date)
            age = int(response.age)
            if (date.tzinfo is None or age < 0 or age > 300
                    or not -timedelta(seconds=60) <= response.received_at - date <= timedelta(minutes=5)):
                raise ValueError("stale response")
        except (ValueError, TypeError, OverflowError):
            self._invalid_response('stale_http_metadata')
            self._defer_unknown_price(slug, 'stale_http_metadata', 15)
            raise PacketResponseError(200, "missing/stale HTTP date; offers UNKNOWN", path) from None
        if deferred:
            self.db.kv_set(unknown_key, '')
        self.db.kv_set('packet:last_price_success_at', response.received_at.isoformat())
        self.db.kv_set('packet:last_error', '')
        return AliasPrices(raw, slug, response.received_at, date)

    @staticmethod
    def _unknown_price_key(slug):
        return 'packet:unknown:alias-eu-new-good-v1:' + slug

    def _defer_unknown_price(self, slug, reason, minutes, *, validation_error=None):
        observed = datetime.now(timezone.utc)
        key = self._unknown_price_key(slug)
        state = {
            'observed_at': observed.isoformat(), 'reason': reason,
            'retry_at': (observed + timedelta(minutes=minutes)).isoformat()}
        if validation_error:
            state['validation_error'] = validation_error
        # A paid 200 can contain a permanently unusable region, variant or
        # condition. Back off only this slug after consecutive validation errors.
        # A missing availability field is also unknown. Only extend repeated
        # misses for a product without a recent valid response. Keep a valid
        # empty market separate and preserve confirmation and restock timing.
        if reason in ('invalid_market', 'missing_availability') and not _CONFIRMATION.get():
            missing = reason == 'missing_availability'
            horizon = timedelta(days=7 if missing else 1)
            cap = 3 if missing else 5
            try:
                previous = json.loads(self.db.kv_get(key) or '{}')
                age = observed - datetime.fromisoformat(previous['observed_at'])
                repeat = (previous['reason'] == reason and timedelta(0) <= age < horizon)
                count = min(cap, max(1, int(previous.get('failures', 1))) + 1) if repeat else 1
            except (TypeError, ValueError, KeyError, OverflowError):
                count = 1
            if count > 1 and self.db.conn.execute(
                    """SELECT 1 FROM packet_usage WHERE started_at>=? AND identity=?
                       AND endpoint='/v1/alias/prices' AND status=200 AND error_kind IS NULL LIMIT 1""",
                    ((observed-horizon).isoformat(), slug)).fetchone():
                count = 1  # Recently working product, retain the fast retry.
            state['failures'] = count
            state['confirmation_retry_at'] = state['retry_at']
            state['retry_at'] = (observed + timedelta(minutes=minutes * 2**(count-1))).isoformat()
        self.db.kv_set(key, json.dumps(state))

    def _invalid_response(self, reason='invalid_response'):
        request_id = getattr(self, '_last_usage_id', None)
        if request_id is not None:
            with self.db.conn:
                self.db.conn.execute('UPDATE packet_usage SET error_kind=? WHERE id=?', (reason, request_id))
        self.db.kv_set('packet:last_error', json.dumps({'at': datetime.now(timezone.utc).isoformat(),
            'reason': reason + '; bids unknown'}))

    async def fx_rate(self, base: str, quote: str) -> Any:
        """Yahoo Finance exchange rate, as Packet relays it."""
        return await self.get("/v1/yahoo/fx", {"from": base, "to": quote},
                              cost=COST_FX)


def _unwrap(body: Any) -> dict:
    """Packet's docs show bodies under a "response" key; accept both."""
    if isinstance(body, dict) and isinstance(body.get("response"), dict):
        return body["response"]
    return body if isinstance(body, dict) else {}
