"""Shared scraper interface + a polite HTTP fetcher.

Anti-block hygiene (deliberate, keep it):
- robots.txt is fetched, parsed, and obeyed; a robots.txt that answers
  401/403 counts as disallow-everything for that host.
- per-domain delay = max(config delay, robots Crawl-delay) with jitter.
- honest User-Agent with contact address; no fingerprinting tricks.
- refusals create a shared, persisted cooldown; no immediate retry on 429.
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import urllib.robotparser
from abc import ABC, abstractmethod
from weakref import WeakKeyDictionary
from typing import Optional, TYPE_CHECKING
from urllib.parse import urlparse

import httpx

from ..config import RetailerConfig
from ..db import (SPORTLAND_GROUP_DELAY_S, SPORTLAND_REFUSAL_STREAK, SPORTLAND_SITEMAP_HOURS,
                  pacing_host, sportland_refusal_pause)
from ..models import Product
from ..stockx.client import _retry_after_seconds

if TYPE_CHECKING:
    from ..db import Database

log = logging.getLogger(__name__)

USER_AGENT = ("sneaker-arb-scanner/0.1 (personal hobby price comparison; "
              "contact: kaarmamarkus@gmail.com)")

# Five of our retailers (weekend, reede, ballzy, sportland, teamsport) sit
# behind Cloudflare, which scores bot reputation PER IP ACROSS ITS WHOLE
# NETWORK. Per-host politeness is therefore not sufficient: each scraper paced
# itself correctly while the machine as a whole fired 4+ requests at once
# (run_loop gathers every retailer, and some crawl categories in parallel).
# Cloudflare read that aggregate burst as a bot and challenged the strictest
# sites — weekend.ee and reede.ee 403'd on the FIRST request of every scan and
# contributed nothing for a day, while working perfectly standalone.
#
# This caps simultaneous outbound requests for the entire process. It is
# deliberately low: the work is IO-bound and already delay-paced, so the cost
# is a slightly longer cycle, and the benefit is not looking like a bot.
# At most two independent hosts may be in flight. Per-host locks still
# serialize each shop, and persisted start delays/robots/cooldowns remain
# unchanged. One slow bulk response must not freeze every other retailer.
# This stays below the historical 4+ request bursts that caused refusals.
MAX_CONCURRENT_REQUESTS = 2
_REQUEST_SLOT = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
_HOST_LOCKS = WeakKeyDictionary()
_HOST_STATE: dict[str, dict[str, float]] = {}


class ScrapeError(RuntimeError):
    """The catalog could not be read; this is not a successful empty scan."""


def _ray_id(resp: httpx.Response) -> Optional[str]:
    ray = resp.headers.get('cf-ray', '')
    return ray if re.fullmatch(r'[a-fA-F0-9]{12,32}-[A-Z]{3}', ray) else None


class PoliteFetcher:
    # stop pestering a host that is refusing us: after this many consecutive
    # failed responses the host is dropped for the rest of the run
    MAX_CONSECUTIVE_FAILURES = 5

    def __init__(self, base_delay_s: float, db: "Optional[Database]" = None):
        self.base_delay_s = base_delay_s
        self.db = db
        self._http = httpx.AsyncClient(
            timeout=httpx.Timeout(30, connect=12), follow_redirects=True, headers={"User-Agent": USER_AGENT})
        self._robots: dict[str, Optional[urllib.robotparser.RobotFileParser]] = {}
        self._consecutive_failures: dict[str, int] = {}
        self._given_up: set[str] = set()
        self.failures: list[str] = []
        self.last_status: dict[str, int] = {}

    def _cooldown(self, host: str, seconds: float = 0) -> float:
        until = time.time() + seconds if seconds else 0
        if self.db is not None:
            return self.db.retailer_host_cooldown(host, until)
        state = _HOST_STATE.setdefault(pacing_host(host), {})
        state["until"] = max(state.get("until", 0), until)
        return state["until"]

    def _refusal_streak(self, host: str, *, refused: bool) -> int:
        """Count Sportland-group refusals once per quiet period; clear on success."""
        get, put = getattr(self.db, 'kv_get', None), getattr(self.db, 'kv_set', None)
        if pacing_host(host) != 'sportland.ee' or get is None or put is None:
            return 1
        try:
            streak = int(get(SPORTLAND_REFUSAL_STREAK) or 0)
        except (TypeError, ValueError):
            streak = 0
        if not refused:
            if streak:
                put(SPORTLAND_REFUSAL_STREAK, '0')
            return 0
        # Two requests already in flight can both be refused. That is one refusal.
        if self._cooldown(host) <= time.time():
            streak += 1
            put(SPORTLAND_REFUSAL_STREAK, str(streak))
        return max(streak, 1)

    def _refused(self, host: str, resp: httpx.Response, *, robots=False) -> None:
        # Repeated scans must not reset the server's requested quiet period.
        floor = _retry_after_seconds(resp.headers.get("Retry-After")) or 0
        seconds = max(3600 if resp.status_code in (401, 403) else 1800, floor)
        if resp.status_code in (401, 403, 429) and pacing_host(host) == 'sportland.ee':
            seconds = max(seconds, sportland_refusal_pause(self._refusal_streak(host, refused=True)))
        until = self._cooldown(host, seconds)
        self._note_failure(host, f"HTTP {resp.status_code}; cooldown {seconds:.0f}s")
        self._given_up.add(host)
        if host == "sportland.ee":
            # Keep only support-safe metadata. Never log query strings,
            # response bodies, cookies or credentials for this status.
            info = dict(status=resp.status_code, resource='robots.txt' if robots else 'storefront',
                        checked_at=time.time(), retry_at=until, ray=_ray_id(resp),
                        challenge=resp.headers.get('cf-mitigated') == 'challenge')
            log.warning("Sportland access refusal %s", json.dumps(info))
            if self.db is not None:
                self.db.kv_set('sportland:last_refusal', json.dumps(info))

    def _note_failure(self, host: str, why: str) -> None:
        self.failures.append(f"{host}: {why}")
        n = self._consecutive_failures.get(host, 0) + 1
        self._consecutive_failures[host] = n
        if n >= self.MAX_CONSECUTIVE_FAILURES and host not in self._given_up:
            self._given_up.add(host)
            log.warning("%s failed %d requests in a row (%s) — giving up on it "
                        "for this run", host, n, why)

    def _note_success(self, host: str) -> None:
        self._consecutive_failures[host] = 0
        if pacing_host(host) == 'sportland.ee':
            self._refusal_streak(host, refused=False)

    async def close(self) -> None:
        await self._http.aclose()

    async def _robots_for(self, host: str
                          ) -> Optional[urllib.robotparser.RobotFileParser]:
        """RobotFileParser for host; None means 'everything disallowed'."""
        if host in self._robots:
            return self._robots[host]
        # Stock, catalog and bid workers create separate short-lived clients.
        # Reuse only successful policy reads for the same scanner connection.
        policies = getattr(self.db, 'robots_cache', None)
        if policies is not None:
            saved = policies.get(host)
            if saved and time.monotonic() - saved[0] < 300:
                return saved[1]
        rp = urllib.robotparser.RobotFileParser()
        try:
            resp = await self._request(f"https://{host}/robots.txt", host, None)
            if resp is None:
                return None
            if resp.status_code in (401, 403, 429):
                self._refused(host, resp, robots=True)
            if resp.status_code in (401, 403):
                self._note_failure(host, f"robots HTTP {resp.status_code}")
                log.warning("%s robots.txt answered %s — treating as disallow-all",
                            host, resp.status_code)
                self._robots[host] = None
                return None
            if resp.status_code == 404:
                rp.parse([])
            elif resp.status_code >= 400:
                self._note_failure(host, f"robots HTTP {resp.status_code}")
                self._given_up.add(host)
                self._cooldown(host, 120)
                self._robots[host] = None
                return None
            else:
                rp.parse(resp.text.splitlines())
        except httpx.HTTPError as e:
            self._note_failure(host, "robots unreachable")
            # A network failure on robots is a host failure. Do not copy it
            # onto every product in this batch or keep reusing this session.
            self._given_up.add(host)
            self._cooldown(host, 120)
            log.warning("%s robots.txt unreachable (%s) — treating as disallow-all",
                        host, type(e).__name__)
            self._robots[host] = None
            return None
        if policies is not None:
            policies[host] = time.monotonic(), rp
        else:
            self._robots[host] = rp
        return rp

    async def _wait_turn(self, host: str, rp) -> bool:
        """Compatibility helper for callers only waiting on a host's pace."""
        delay = self._delay(rp, host)
        while True:
            if self._cooldown(host) > time.time():
                return False
            wait = self._claim_turn(host, delay)
            if wait <= 0:
                return True
            await asyncio.sleep(wait)

    def _delay(self, rp, host=None):
        delay = self.base_delay_s
        if rp is not None:
            crawl_delay = rp.crawl_delay(USER_AGENT) or rp.crawl_delay("*")
            if crawl_delay:
                delay = max(delay, float(crawl_delay))
        # Every Sportland hostname draws from one turn, so the gap is the
        # whole group's request rate. A zero delay is an offline test client.
        if delay > 0 and host and pacing_host(host) == 'sportland.ee':
            delay = max(delay, SPORTLAND_GROUP_DELAY_S)
        return delay * (1 + random.random() * 0.3)

    def _claim_turn(self, host, delay):
        now = time.time()
        if self.db is not None:
            return self.db.retailer_host_turn(host, delay, now)
        state = _HOST_STATE.setdefault(pacing_host(host), {})
        delay = max(delay, state.get("delay", 0))
        wait = state.get("last", 0) + delay - now
        if wait <= 0:
            state["last"] = now
            state["delay"] = delay
        return wait

    async def _request(self, url, host, rp):
        """Serialize actual HTTP, while a host's quiet period blocks only it.

        Claim the persisted turn immediately before sending, not before
        waiting for the global slot, so pacing also holds across processes.
        """
        delay = self._delay(rp, host)
        while True:
            if self._cooldown(host) > time.time():
                self._note_failure(host, "shared host cooldown")
                return None
            async with _REQUEST_SLOT:
                # A different process can establish a refusal while this
                # task waits for the slot; do not send through that cooldown.
                if self._cooldown(host) > time.time():
                    return None
                wait = self._claim_turn(host, delay)
                if wait <= 0:
                    return await self._http.get(url)
            await asyncio.sleep(wait)

    async def get(self, url: str) -> Optional[str]:
        response = await self.get_response(url)
        return response.text if response is not None else None

    async def get_response(self, url: str) -> Optional[httpx.Response]:
        """Fetch the response and its freshness headers through the same pacing rules."""
        host = urlparse(url).netloc.lower()
        locks = _HOST_LOCKS.setdefault(asyncio.get_running_loop(), {})
        async with locks.setdefault(host, asyncio.Lock()):
            return await self._get(url, host)

    async def _get(self, url: str, host: str) -> Optional[httpx.Response]:
        """Fetch a page politely. None on any refusal — caller skips, never retries
        harder."""
        # A timeout or pause must not repeat this page's previous answer.
        self.last_status.pop(url, None)
        if host in self._given_up:
            return None
        if host == 'sportland.ee' and self.db is not None:
            from ..sportland_browser import active
            if active(self.db):
                self._note_failure(host, "browser worker owns this turn")
                return None
        if self._cooldown(host) > time.time():
            self._note_failure(host, "shared host cooldown")
            return None
        rp = await self._robots_for(host)
        if rp is None:
            return None
        path = url[url.find(host) + len(host):] or "/"
        if not rp.can_fetch(USER_AGENT, url):
            log.info("robots.txt disallows %s — skipping", path)
            return None
        try:
            resp = await self._request(url, host, rp)
            if resp is None:
                return None
            self.last_status[url] = resp.status_code
            if len(self.last_status) > 512:
                self.last_status.pop(next(iter(self.last_status)))
        except httpx.HTTPError as e:
            log.warning("request failed for %s: %s", url, type(e).__name__)
            self._note_failure(host, type(e).__name__)
            return None
        if resp.status_code in (401, 403):
            self._refused(host, resp)
            body = resp.text[:2000].lower()
            challenge = "just a moment" in body or "cf-chl" in body
            log.warning("%s returned %d (cloudflare_challenge=%s, cf_ray=%s) "
                        "— not retrying this run", host, resp.status_code, challenge,
                        _ray_id(resp) or "none")
            return None
        if resp.status_code == 429:
            self._refused(host, resp)
            log.warning("%s rate-limited us (429) — shared cooldown, no retry", host)
            return None
        if resp.status_code != 200:
            log.info("%s returned HTTP %s", url, resp.status_code)
            if resp.status_code in (404, 410):
                # The shop answered: this one page is gone. A crawl that hits
                # it is still partial, but the host itself is not failing.
                self.failures.append(f"{host}: HTTP {resp.status_code}")
                return None
            self._note_failure(host, f"HTTP {resp.status_code}")
            return None
        self._note_success(host)
        return resp


class RetailerScraper(ABC):
    """One instance per retailer per scan cycle."""

    name: str = "unnamed"
    detail_batch_size: int = 1

    def note_missing_page(self, url):
        status = getattr(self.fetcher, 'last_status', {})
        if isinstance(status, dict) and status.get(url) in (404, 410):
            self.detail_errors[url] = f'HTTP {status[url]}: listing URL unavailable; stock UNKNOWN'

    async def iter_catalog(self):
        for product in await self.scan():
            yield product

    async def enrich_many(self, products):
        return [(p, await self.enrich(p)) for p in products]

    async def iter_details(self, products):
        """Publish each page immediately; true bulk adapters keep their batch."""
        if self.detail_batch_size > 1:
            for pair in await self.enrich_many(products):
                yield pair
        else:
            for p in products:
                yield p, await self.enrich(p)

    def __init__(self, cfg: RetailerConfig, db: "Optional[Database]" = None):
        self.cfg = cfg
        self.db = db          # for sitemap caches / rotation state; may be None
        self.detail_errors: dict[str, str] = {}
        self.fetcher = PoliteFetcher(cfg.request_delay_seconds, db)

    # -- sitemap helpers (for retailers whose catalog comes from sitemaps) ----
    async def cached_sitemap_slugs(self, sitemap_urls: list[str],
                                   loc_pattern: str,
                                   max_sitemaps: int = 20) -> list[str]:
        """Product slugs from sitemaps, cached in SQLite for
        cfg.sitemap_refresh_hours so big XML files aren't refetched per scan.
        Capped: some stores paginate into dozens of sitemap files."""
        key = f"sitemap:{self.name}"
        if self.db is not None and (raw := self.db.kv_get(key)):
            data = json.loads(raw)
            hours = self.cfg.sitemap_refresh_hours
            if any(pacing_host(urlparse(u).netloc.lower()) == 'sportland.ee' for u in sitemap_urls):
                hours = max(hours, SPORTLAND_SITEMAP_HOURS)
            if time.time() - data["fetched_at"] < hours * 3600:
                return data["slugs"]
        slugs: list[str] = []
        for url in sitemap_urls[:max_sitemaps]:
            xml = await self.fetcher.get(url)
            if not xml:
                continue
            for loc in re.findall(r"<loc>([^<]+)</loc>", xml):
                m = re.search(loc_pattern, loc)
                if m:
                    slugs.append(m.group(1))
        slugs = list(dict.fromkeys(slugs))
        if slugs and self.db is not None:
            self.db.kv_set(key, json.dumps(
                {"fetched_at": time.time(), "slugs": slugs}))
        return slugs

    def rotation_slice(self, slugs: list[str], per_scan: int,
                       state_suffix: str = "") -> list[str]:
        """Rotating window over the backlog so the whole catalog gets revisited
        across scans without hammering it in one go."""
        if not slugs or per_scan <= 0:
            return []
        # Never ask for more than exists: with per_scan=100 over an 8-item list
        # the wrap-around below returned all 8 twice, doubling page fetches for
        # every small catalog.
        per_scan = min(per_scan, len(slugs))
        offset = 0
        key = f"rotation:{self.name}{state_suffix}"
        if self.db is not None and (raw := self.db.kv_get(key)):
            offset = int(raw) % len(slugs)
        window = (slugs[offset:offset + per_scan]
                  + slugs[:max(0, offset + per_scan - len(slugs))])
        if self.db is not None:
            self.db.kv_set(key, str((offset + per_scan) % len(slugs)))
        return window

    def slug_wanted(self, slug: str) -> bool:
        if not self.cfg.slug_filters:
            return True
        return any(f in slug for f in self.cfg.slug_filters)

    async def close(self) -> None:
        await self.fetcher.close()

    @abstractmethod
    async def scan(self) -> list[Product]:
        """Sweep the catalog (category grids). Cheap per product; prices may be
        grid-level estimates (price_verified=False)."""

    @abstractmethod
    async def enrich(self, product: Product) -> Optional[Product]:
        """Fetch the product page for an alert candidate: authoritative price,
        per-size stock, size mappings. None if the page refuses or the product
        is gone. Sets price_verified=True on success."""
