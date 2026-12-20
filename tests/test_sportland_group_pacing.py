"""Sportland's hostnames share one request turn, one quiet period and a
lengthening pause after each refusal.

On 2026-12-18 every Sportland-group hostname began answering 403 two days
after the scanner started pacing seven of them independently.
"""
import asyncio
import json
import time

import httpx

from arb.config import RetailerConfig
from arb.db import (Database, SPORTLAND_GROUP_DELAY_S, SPORTLAND_REFUSAL_STREAK,
                    pacing_host, sportland_refusal_pause)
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
        assert db.retailer_host_turn('outlet.sportland.lv', 10, 1004) == 6
        assert db.retailer_host_turn('ballzy.eu', 10, 1004) == 0
        db.retailer_host_cooldown('sportland.fi', 5000)
        assert db.retailer_host_cooldown('sportland.ee') == 5000
        assert db.retailer_host_cooldown('outlet.sportland.lt') == 5000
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


def test_refusal_pause_steps():
    assert [sportland_refusal_pause(n) for n in (0, 1, 2, 3, 4, 9)] == [
        3600, 3600, 7200, 14400, 21600, 21600]


def test_refusal_quiets_every_hostname_and_each_repeat_waits_longer():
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
            for expected in (3600, 7200, 14400, 21600, 21600):
                fetcher = mocked(PoliteFetcher(0, db), refuse)
                try:
                    count = len(seen)
                    assert await fetcher.get('https://outlet.sportland.ee/product/x') is None
                    assert len(seen) == count + 1
                    wait = db.retailer_host_cooldown('sportland.ee') - time.time()
                    assert expected - 5 < wait <= expected
                    # No other hostname of the group asks during the quiet period.
                    for host in GROUP:
                        assert await fetcher.get('https://' + host + '/product/x') is None
                    assert len(seen) == count + 1
                finally:
                    await fetcher.close()
                db.kv_set('retailer:host:sportland.ee', json.dumps({'until': time.time() - 1}))
            assert db.kv_get(SPORTLAND_REFUSAL_STREAK) == '5'

            fetcher = mocked(PoliteFetcher(0, db), allow)
            try:
                assert await fetcher.get('https://sportland.ee/product/x') == 'ok'
            finally:
                await fetcher.close()
            assert db.kv_get(SPORTLAND_REFUSAL_STREAK) == '0'
        finally:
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
