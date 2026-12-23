"""Rademar and Overkill in the live queue: full delivery cost, few requests."""
import asyncio
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, load_config
from arb.db import Database
from arb.inventory import HOSTS, refresh_stock, sync_catalog
from arb.inventory_store import InventoryStore
from arb.regions import can_price, live_bid_retailers
from arb.retail import apply_policy
from arb.retailers import create_scraper
from arb.retailers.overkill import OverkillScraper
from arb.retailers.rademar import API
from arb.sourcing import prepare
from arb.sourcing_plan import Inputs

PAGES = {'rademar': 'https://www.rademar.ee/toode/', 'overkill': 'https://www.overkillshop.com/products/'}


@pytest.fixture
def store():
    with closing(Database(':memory:')) as db:
        yield InventoryStore(db)


def shoe(shop, slug='shoe'):
    return fixtures.retail_products()[0].model_copy(deep=True, update={
        'retailer': shop, 'url': PAGES[shop] + slug})


def answer(scraper, pages):
    """Serve saved pages, 404 for the rest, and list what was asked."""
    asked = []

    async def get(url):
        asked.append(url)
        scraper.fetcher.last_status[url] = 200 if url in pages else 404
        return pages.get(url)
    scraper.fetcher.get = get
    return asked


@pytest.mark.parametrize('shop, delivery', [('rademar', 2.9), ('overkill', 13)])
def test_a_shop_joins_the_live_queue_only_when_enabled_and_pays_delivery(shop, delivery):
    cfg = load_config()
    assert shop not in live_bid_retailers(cfg)
    cfg.retailers[shop].enabled = True
    assert shop in live_bid_retailers(cfg)
    p = apply_policy(shoe(shop), cfg)
    assert can_price(p, cfg)
    assert p.for_size(p.sizes[0]).landed_cost == pytest.approx((p.sizes[0].price or p.price) + delivery)


def test_cooldowns_are_read_from_the_host_that_is_asked():
    assert HOSTS['rademar'] == API.removeprefix('https://')
    assert HOSTS['overkill'] == 'www.overkillshop.com'


def test_seeding_leaves_out_rows_from_an_old_crawl(store):
    for slug in ('recent', 'old'):
        store.db.upsert_retail_product(shoe('overkill', slug))
    with store.db.conn as c:
        c.execute('UPDATE retail_products SET last_seen=? WHERE url LIKE ?',
                  ((datetime.now(timezone.utc) - timedelta(days=40)).isoformat(), '%/old'))
    store.seed(['overkill'])
    assert store.state('overkill', PAGES['overkill'] + 'recent')
    assert store.state('overkill', PAGES['overkill'] + 'old') is None
    store.catalog(shoe('overkill', 'old'))          # the shop lists it again
    assert store.state('overkill', PAGES['overkill'] + 'old')


def test_overkill_reads_the_sale_page_and_a_few_products_slowly(store):
    async def run():
        scraper = OverkillScraper(RetailerConfig(categories=['/collections/sale'], sitemap_slice_per_scan=500,
                                                 request_delay_seconds=1, slug_filters=['nike']), store.db)
        sale = ''.join(f'<a href="/products/nike-{n:03}">x</a>' for n in range(30)) + '<a href="/products/cap-1">x</a>'
        asked = answer(scraper, {'https://www.overkillshop.com/collections/sale': sale})
        try:
            assert scraper.fetcher.base_delay_s == 15
            for _ in range(3):
                assert [p async for p in scraper.iter_catalog()] == []
        finally:
            await scraper.close()
        products = [u for u in asked if '/products/' in u]
        assert len(asked) == 3 * 13 and len(set(products)) == 30
        assert not any('sitemap' in u or 'cap-1' in u for u in asked)
    asyncio.run(run())


@pytest.mark.parametrize('shop', ['rademar', 'overkill'])
def test_a_removed_page_is_recorded_as_missing(store, shop):
    async def run():
        cfg = AppConfig(retailers={shop: RetailerConfig()})
        p = shoe(shop)
        store.catalog(p)
        scraper = create_scraper(shop, cfg.retailers[shop], store.db)
        answer(scraper, {})
        try:
            assert await refresh_stock(shop, cfg, store, scraper) == 0
        finally:
            await scraper.close()
        assert store.state(shop, p.url)['stock_error'].startswith('HTTP 404')
        assert store.db.conn.execute('SELECT count(*) FROM inventory_missing WHERE url=?', (p.url,)).fetchone()[0] == 1
    asyncio.run(run())


def test_rademar_stock_needs_a_quantity_before_it_counts(store):
    slug, page = 'nike-shoe', PAGES['rademar'] + 'nike-shoe'
    product = json.dumps({'title': 'Nike shoe', 'product_code': 'HQ2010-005', 'brands': [{'title': 'Nike'}],
        'prices': [{'type': 'default', 'value': 120}, {'type': 'sale', 'value': 89}], 'in_stock': 1,
        'variations': [{'type': 'size', 'enabled': 1, 'value': v, 'in_stock': 1} for v in ('42', '43')]})
    pages = {f'{API}/api/products/{slug}?variations=true&lang=et': product,
             f'{API}/api/products/{slug}/quantities?lang=et': json.dumps([
                 {'variation': {'type': 'size', 'value': '42'}, 'quantity': 2},
                 {'variation': {'type': 'size', 'value': '43'}, 'quantity': 0}])}

    async def run():
        cfg = AppConfig(retailers={'rademar': RetailerConfig()})
        store.db.kv_set('sitemap:rademar', json.dumps({
            'fetched_at': datetime.now(timezone.utc).timestamp(), 'slugs': [slug]}))
        catalog, stock = (create_scraper('rademar', cfg.retailers['rademar'], store.db) for _ in range(2))
        answer(catalog, pages)
        answer(stock, pages)
        try:
            assert (await sync_catalog('rademar', cfg, store, catalog))[0] == 1
            assert store.state('rademar', page)['stock_checked_at'] is None
            assert await refresh_stock('rademar', cfg, store, stock) == 1
        finally:
            await stock.close()
        assert store.state('rademar', page)['stock_checked_at']
        assert {s.label: s.in_stock for s in store.product('rademar', page).sizes} == {'42': True, '43': False}
    asyncio.run(run())


def test_sourcing_uses_the_live_stock_check_of_a_live_shop(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / 'live.db'), retailers={'rademar': RetailerConfig(extra_cost_eur=2.9)})
    cfg.sourcing.discovery_retailers = ['rademar']
    cfg.profit.shipping_to_stockx_eur, cfg.filters.min_profit_eur = 10, 0
    with closing(Database(cfg.db_file)) as db:
        fixtures.seed_catalog(db)
        for pid, book in fixtures.market_data().items():
            for m in book.values():
                db.put_market_data(pid, m)
        live, p = InventoryStore(db), shoe('rademar')

        def units():
            return prepare(cfg, Inputs()).report()['estimate']['units']
        p.price_verified = False
        live.catalog(p)
        assert units() == 0                          # listed, not confirmed
        live.detail(p.model_copy(deep=True, update={'price_verified': True}), 3600)
        confirmed = units()
        assert confirmed > 0
        live.catalog(p)                              # the next catalog pass is not a new check
        assert units() == confirmed
        live.stock_failed('rademar', p.url, 'timeout', 60)
        assert units() == 0
