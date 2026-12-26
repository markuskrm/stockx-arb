"""Sportland's hostnames share one request turn and one quiet period. After a
refusal the hosted browser asks once a day and nothing else asks at all.

On 2026-12-18 every Sportland-group hostname began answering 403 two days
after the scanner started pacing seven of them independently.
"""
import asyncio
import json
import time

import httpx

from arb.config import RetailerConfig
from arb.db import (Database, SPORTLAND_GROUP_DELAY_S, SPORTLAND_REFUSAL_STREAK,
                    pacing_host)
from arb.retailers import base
from arb.retailers.base import PoliteFetcher
from arb.retailers.sportland import SportlandScraper

GROUP = ['sportland.ee', 'sportland.lv', 'sportland.lt', 'sportland.fi',
         'outlet.sportland.ee', 'outlet.sportland.lv', 'outlet.sportland.lt']


def mocked(fetcher, respond):
    fetcher._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    return fetcher


def test_group_hostnames_share_one_pacing_key():
    assert {pacing_host(h) for h in GROUP + ['ru.sportland.ee']} == {'sportland.ee'}
    for other in ('ballzy.eu', 'www.teamsport.ee', 'notsportland.ee',
                  'sportland.ee.example.com', 'sportland.com', ''):
        assert pacing_host(other) == other


def test_turn_and_quiet_period_are_shared_in_the_database():
    db = Database(':memory:')
    try:
        assert db.retailer_host_turn('sportland.ee', 10, 1000) == 0
        assert db.retailer_host_turn('sportland.ee', 10, 1004) == 6
        assert db.retailer_host_turn('ballzy.eu', 10, 1004) == 0
        db.retailer_host_cooldown('sportland.fi', 5000)
        assert db.retailer_host_cooldown('sportland.ee') == 5000
        # Only the Estonian shop is open, with or without a refusal.
        for host in GROUP[1:]:
            assert db.retailer_host_turn(host, 10, 9000) == 86400
            assert db.retailer_host_cooldown(host) > time.time() + 86000
        assert not db.retailer_host_cooldown('ballzy.eu')
    finally:
        db.close()


def test_group_gap_applies_to_paced_sportland_clients_only(monkeypatch):
    monkeypatch.setattr(base.random, 'random', lambda: 0)

    async def scenario():
        paced, offline = PoliteFetcher(4.0), PoliteFetcher(0)
        try:
            assert paced._delay(None, 'outlet.sportland.lt') == SPORTLAND_GROUP_DELAY_S
            assert paced._delay(None, 'sportland.ee') == SPORTLAND_GROUP_DELAY_S
            assert paced._delay(None, 'ballzy.eu') == 4.0
            assert paced._delay(None) == 4.0
            assert offline._delay(None, 'sportland.ee') == 0
        finally:
            await paced.close()
            await offline.close()
    asyncio.run(scenario())


def test_group_stays_at_or_below_100_requests_an_hour():
    db = Database(':memory:')
    try:
        at, sent = 1000.0, 0
        while at < 1000 + 3600:
            wait = db.retailer_host_turn('sportland.ee', SPORTLAND_GROUP_DELAY_S, at)
            sent += not wait
            at += wait or .5
        assert 90 <= sent <= 100
    finally:
        db.close()


def test_a_refusal_closes_every_hostname_to_ordinary_clients():
    async def scenario():
        db = Database(':memory:')
        seen = []

        def refuse(request):
            seen.append(request.url.host)
            return httpx.Response(403)

        def allow(request):
            if request.url.path == '/robots.txt':
                return httpx.Response(200, text='User-agent: *\nAllow: /\n')
            return httpx.Response(200, text='ok')
        try:
            fetcher = mocked(PoliteFetcher(0, db), refuse)
            try:
                assert await fetcher.get('https://sportland.ee/product/x') is None
                assert len(seen) == 1 and db.kv_get(SPORTLAND_REFUSAL_STREAK) == '1'
                assert 86395 < db.retailer_host_cooldown('sportland.ee') - time.time() <= 86400
                # The next attempt belongs to the browser, even when it is due.
                for passed in (False, True):
                    if passed:
                        db.kv_set('retailer:host:sportland.ee', json.dumps({'until': time.time() - 1}))
                        db.kv_set('sportland:last_refusal', json.dumps({'checked_at': time.time() - 90000}))
                        assert db.sportland_next_attempt() < time.time()
                    for host in GROUP:
                        assert await fetcher.get('https://' + host + '/product/x') is None
                assert len(seen) == 1
            finally:
                await fetcher.close()

            db.kv_set(SPORTLAND_REFUSAL_STREAK, '0')
            fetcher = mocked(PoliteFetcher(0, db), allow)
            try:
                assert await fetcher.get('https://sportland.ee/product/x') == 'ok'
            finally:
                await fetcher.close()
            assert db.kv_get(SPORTLAND_REFUSAL_STREAK) == '0'
        finally:
            db.close()
    asyncio.run(scenario())


def test_sportland_rate_limit_defers_to_the_next_daily_check():
    async def scenario():
        db = Database(':memory:')
        fetcher = mocked(PoliteFetcher(0, db), lambda request: httpx.Response(429))
        try:
            assert await fetcher.get('https://sportland.ee/product/x') is None
            assert db.sportland_refused()
            assert db.sportland_next_attempt() > time.time() + 86390
        finally:
            await fetcher.close()
            db.close()
    asyncio.run(scenario())


def test_other_shops_keep_their_own_refusal_rules():
    async def scenario():
        db = Database(':memory:')
        fetcher = mocked(PoliteFetcher(0, db), lambda request: httpx.Response(403))
        try:
            assert await fetcher.get('https://ballzy.eu/en/product/x') is None
            wait = db.retailer_host_cooldown('ballzy.eu') - time.time()
            assert 3595 < wait <= 3600
            assert db.kv_get(SPORTLAND_REFUSAL_STREAK) is None
            assert not db.retailer_host_cooldown('sportland.ee')
        finally:
            await fetcher.close()
            db.close()
    asyncio.run(scenario())


def test_sportland_sitemap_is_not_reread_within_six_hours():
    async def scenario():
        db = Database(':memory:')
        scraper = SportlandScraper(RetailerConfig(request_delay_seconds=0,
                                                  sitemap_refresh_hours=0.25), db)
        calls = []

        async def get(url):
            calls.append(url)
            return '<loc>https://sportland.ee/product/new_shoe_1</loc>'
        scraper.fetcher.get = get
        sitemap = ['https://sportland.ee/media/sitemap_EE.xml']
        pattern = r'https://sportland\.ee/product/([a-z0-9_\-]{3,120})$'

        def saved(age_hours):
            db.kv_set('sitemap:sportland', json.dumps(
                {'fetched_at': time.time() - age_hours * 3600, 'slugs': ['old_shoe']}))
        try:
            saved(1)
            assert await scraper.cached_sitemap_slugs(sitemap, pattern) == ['old_shoe']
            assert calls == []
            saved(7)
            assert await scraper.cached_sitemap_slugs(sitemap, pattern) == ['new_shoe_1']
            assert calls == sitemap
            # Other shops keep the interval from their own configuration.
            saved(1)
            assert await scraper.cached_sitemap_slugs(
                ['https://shop.test/sitemap.xml'], r'https://shop\.test/([a-z_]+)$') == []
            assert len(calls) == 2
        finally:
            await scraper.close()
            db.close()
    asyncio.run(scenario())
