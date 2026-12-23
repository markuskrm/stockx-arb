"""A page the shop removed is one missing page, not a failing shop or a sellout."""
import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import ConfirmingScraper, refresh_stock
from arb.inventory_store import InventoryStore
from arb.retailers.ballzy import BallzyScraper
from arb.retailers.base import PoliteFetcher

GONE = 'HTTP 404: listing URL unavailable; stock UNKNOWN'
SEARCH = 'Product URL returned search results; availability UNKNOWN'


@pytest.fixture
def store():
    with closing(Database(':memory:')) as db:
        yield InventoryStore(db)


def shoe(n=1):
    return fixtures.retail_products()[1].model_copy(deep=True, update={'url': f'https://ballzy.eu/gone-{n}'})


def ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def age(store, url, first=None, seen=None):
    """Move this page's evidence into the past and make it due again."""
    with store.db.conn as c:
        if first is not None:
            c.execute('UPDATE inventory_missing SET first_missing=?,last_missing=? WHERE url=?',
                      (ago(first), ago(first), url))
        if seen is not None:
            c.execute('UPDATE inventory_state SET catalog_seen_at=? WHERE url=?', (ago(seen), url))
        c.execute("UPDATE inventory_state SET next_stock_at='',next_bid_at='' WHERE url=?", (url,))


def missing(store, url):
    return store.db.conn.execute('SELECT * FROM inventory_missing WHERE url=?', (url,)).fetchone()


def retire(store, p, error=GONE):
    store.catalog(p)
    store.stock_failed(p.retailer, p.url, error, 0)
    age(store, p.url, first=25, seen=49)
    store.stock_failed(p.retailer, p.url, error, 0)
    with store.db.conn as c:
        c.execute("UPDATE inventory_state SET next_stock_at='',next_bid_at='' WHERE url=?", (p.url,))


async def fetch_statuses(statuses):
    fetcher = PoliteFetcher(0)
    host = f'{"-".join(map(str, statuses[:1]))}-{len(statuses)}.mock.test'
    fetcher._http.get = AsyncMock(side_effect=[httpx.Response(200, text='User-agent: *\nAllow: /')] +
        [s if isinstance(s, Exception) else httpx.Response(s, text='x') for s in statuses])
    try:
        pages = [await fetcher.get(f'https://{host}/{i}') for i in range(len(statuses))]
        return fetcher, host, pages
    finally:
        await fetcher.close()


@pytest.mark.parametrize('status', [404, 410])
def test_missing_pages_never_drop_the_shop_but_stay_reported(status):
    count = PoliteFetcher.MAX_CONSECUTIVE_FAILURES * 2
    fetcher, host, pages = asyncio.run(fetch_statuses([status] * count + [200]))
    assert pages[-1] == 'x' and host not in fetcher._given_up
    assert fetcher.failures == [f'{host}: HTTP {status}'] * count   # the crawl is still partial


def test_server_errors_still_drop_the_shop():
    count = PoliteFetcher.MAX_CONSECUTIVE_FAILURES
    fetcher, host, _ = asyncio.run(fetch_statuses([500] * count))
    assert host in fetcher._given_up


def test_missing_pages_between_server_errors_do_not_hide_a_failing_shop():
    count = PoliteFetcher.MAX_CONSECUTIVE_FAILURES
    fetcher, host, _ = asyncio.run(fetch_statuses([500, 404] * (count - 1) + [500]))
    assert host in fetcher._given_up


def test_a_timeout_does_not_repeat_an_earlier_404():
    async def run():
        scraper = BallzyScraper(RetailerConfig())
        p = shoe()
        scraper.fetcher._cooldown = lambda *_: 0          # other tests share the in-memory pause
        scraper.fetcher._robots_for = AsyncMock(return_value=AsyncMock(can_fetch=lambda *_: True))
        scraper.fetcher._request = AsyncMock(side_effect=[httpx.Response(404), httpx.ReadTimeout('offline')])
        try:
            assert await scraper.enrich(p) is None and '404' in scraper.detail_errors[p.url]
            assert await scraper.enrich(p) is None and p.url not in scraper.detail_errors
        finally:
            await scraper.close()
    asyncio.run(run())


@pytest.mark.parametrize('error', [GONE, SEARCH])
def test_retired_page_leaves_both_queues_and_keeps_its_history(store, error):
    p = shoe()
    retire(store, p, error)
    assert missing(store, p.url)['retired_at']
    for fair in (False, True):
        assert not store.due_stock('ballzy', 4, fair=fair)
        assert not store.due_bids('ballzy', 4, fair=fair)
    assert store.product('ballzy', p.url).in_stock          # unknown, never a sellout
    assert store.state('ballzy', p.url)['stock_error'] == error
    assert store.state('ballzy', p.url)['stock_checked_at'] is None


@pytest.mark.parametrize('first,seen', [(23, 49), (25, 47)])
def test_one_day_and_a_quiet_catalog_are_both_required(store, first, seen):
    p = shoe()
    store.catalog(p)
    store.stock_failed('ballzy', p.url, GONE, 0)
    age(store, p.url, first=first, seen=seen)
    store.stock_failed('ballzy', p.url, GONE, 0)
    assert missing(store, p.url)['retired_at'] is None
    age(store, p.url)
    assert store.due_stock('ballzy', 4)                     # still checked
    assert not store.due_bids('ballzy', 4)                  # but not worth a bid request


def test_other_failures_never_retire_a_page(store):
    p = shoe()
    store.catalog(p)
    store.stock_failed('ballzy', p.url, 'HTTP 403', 0)
    age(store, p.url, seen=99)
    assert missing(store, p.url) is None and store.due_bids('ballzy', 4)


def test_catalog_sighting_restores_a_retired_page_even_when_unchanged(store):
    p = shoe()
    retire(store, p)
    with store.db.conn as c:
        c.execute("UPDATE inventory_state SET next_stock_at='2999',next_bid_at='2999' WHERE url=?", (p.url,))
    store.catalog(p)
    assert missing(store, p.url) is None
    assert [r['url'] for r in store.due_stock('ballzy', 4)] == [p.url]
    assert [r['url'] for r in store.due_bids('ballzy', 4)] == [p.url]


def test_catalog_sighting_reopens_bids_without_restarting_the_clock(store):
    p = shoe()
    store.catalog(p)
    store.stock_failed('ballzy', p.url, GONE, 0)
    age(store, p.url, first=5)
    store.catalog(p)
    assert store.due_bids('ballzy', 4) and missing(store, p.url)


def test_a_working_page_clears_the_evidence(store):
    p = shoe()
    retire(store, p)
    store.detail(p, 0)
    assert missing(store, p.url) is None and store.state('ballzy', p.url)['stock_error'] is None


def test_known_missing_pages_are_adopted_once_and_wait_a_full_day(store):
    old, listed, other = shoe(1), shoe(2), shoe(3)
    for p, error, seen in ((old, GONE, 200), (listed, GONE, 1), (other, 'HTTP 403', 200)):
        store.catalog(p)
        with store.db.conn as c:
            c.execute('UPDATE inventory_state SET stock_error=?,catalog_seen_at=? WHERE url=?',
                      (error, ago(seen), p.url))
    assert store.track_missing(['ballzy']) == 1
    assert store.track_missing(['ballzy']) == 0
    assert missing(store, old.url)['retired_at'] is None
    assert missing(store, listed.url) is None and missing(store, other.url) is None
    assert {r['url'] for r in store.due_bids('ballzy', 9)} == {listed.url, other.url}
    store.stock_failed('ballzy', old.url, GONE, 0)
    assert missing(store, old.url)['retired_at'] is None


def test_a_full_batch_of_missing_pages_is_worked_through(store):
    async def run():
        cfg = AppConfig(retailers={'ballzy': RetailerConfig()})
        cfg.inventory.stock_batch = 9
        for i in range(9):
            store.catalog(shoe(i))
        scraper = BallzyScraper(cfg.retailers['ballzy'], store.db)
        scraper.fetcher._robots_for = AsyncMock(return_value=AsyncMock(can_fetch=lambda *_: True))
        scraper.fetcher._request = AsyncMock(return_value=httpx.Response(404))
        try:
            await refresh_stock('ballzy', cfg, store, scraper)
            assert scraper.fetcher._request.await_count == 9
        finally:
            await scraper.close()
        assert store.db.conn.execute('SELECT count(*) FROM inventory_missing').fetchone()[0] == 9
        assert json.loads(store.db.kv_get('inventory:stock_progress:ballzy'))['attempted'] == 9
    asyncio.run(run())


def test_failed_confirmation_on_a_missing_page_waits_instead_of_repeating(store):
    p = shoe()
    store.catalog(p)
    scraper = AsyncMock()
    scraper.enrich.return_value = None
    scraper.detail_errors = {p.url: GONE}
    at = datetime.now(timezone.utc)
    assert asyncio.run(ConfirmingScraper(scraper, AppConfig(), store).enrich(p)) is None
    due = datetime.fromisoformat(store.state('ballzy', p.url)['next_stock_at'])
    assert (due - at).total_seconds() >= 6 * 3600 and missing(store, p.url)
    assert not store.db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()
