"""Bound the real request plan and retain coverage when Reede is paced down."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from arb.config import RetailerConfig
from arb.db import Database
from arb.retailers.reede import ReedeScraper


def test_reede_bounds_fresh_and_backlog_requests_and_rotates_both():
    fresh = [f"nike-fresh-{i:03}" for i in range(70)]
    older = [f"nike-backlog-{i:03}" for i in range(50)]
    calls = []
    def respond(req):
        path = req.url.path
        calls.append(path)
        if path == '/robots.txt':
            return httpx.Response(200, text='User-agent: *\nAllow: /\n')
        if path == '/soodus':
            return httpx.Response(200, text=''.join(
                f'<a href="https://reede.ee/{slug}">shoe</a>' for slug in fresh))
        if path.startswith('/pub/media/'):
            return httpx.Response(200, text='<urlset>' + ''.join(
                f'<url><loc>https://reede.ee/{slug}</loc></url>'
                for slug in fresh + older) + '</urlset>')
        if path.lstrip('/') in fresh + older:
            return httpx.Response(200, text='''<title>Nike shoe</title>
                <span data-price-amount="99" data-price-type="finalPrice"></span>
                <div>Tootekood: IF4396-103</div>
                <script>{"jsonConfig":{"attributes":{"93":{"code":"size","options":[]}}}}</script>''')
        raise AssertionError(path)

    async def scenario():
        db = Database(':memory:')
        seen_fresh, seen_older = set(), set()
        try:
            for cycle in range(3):
                cfg = RetailerConfig(categories=['/soodus'], max_pages=30,
                    sitemap_slice_per_scan=6, request_delay_seconds=8,
                    slug_filters=['nike'])
                scraper = ReedeScraper(cfg, db)
                await scraper.fetcher._http.aclose()
                scraper.fetcher._http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
                # The HTTP slot now calls the non-sleeping atomic turn claim;
                # this request-plan test mocks pacing, not the HTTP transport.
                scraper.fetcher._claim_turn = lambda *args: 0
                before = len(calls)
                try:
                    products = await scraper.scan()
                finally:
                    await scraper.close()
                this_cycle = calls[before:]
                assert len(products) == 30
                assert len([p for p in this_cycle if p.lstrip('/') in fresh + older]) == 30
                assert len(this_cycle) == (34 if cycle == 0 else 32)
                urls = {p.url.rsplit('/', 1)[-1] for p in products}
                assert len(urls & set(fresh)) == 24
                assert len(urls & set(older)) == 6
                seen_fresh |= urls & set(fresh)
                seen_older |= urls & set(older)
                assert not scraper.fetcher.failures
            assert seen_fresh == set(fresh)
            assert len(seen_older) == 18
            assert db.kv_get('rotation:reede:fresh') != db.kv_get('rotation:reede')
        finally:
            db.close()
    asyncio.run(scenario())


@pytest.mark.parametrize('budget', [0, 1, 4, 30])
def test_reede_page_cap_also_applies_without_sitemap_backlog(budget):
    async def scenario():
        scraper = ReedeScraper(RetailerConfig(categories=['/soodus'],
            max_pages=budget, sitemap_slice_per_scan=0))
        slugs = [f'nike-fresh-{i:03}' for i in range(70)]
        scraper.fetcher.get = AsyncMock(return_value=''.join(
            f'<a href="https://reede.ee/{s}">shoe</a>' for s in slugs))
        scraper._fetch_product = AsyncMock(return_value=None)
        scraper.cached_sitemap_slugs = AsyncMock(side_effect=AssertionError('No backlog needed'))
        try:
            await scraper.scan()
            assert scraper._fetch_product.await_count == budget
            scraper.cached_sitemap_slugs.assert_not_awaited()
        finally:
            await scraper.close()
    asyncio.run(scenario())
