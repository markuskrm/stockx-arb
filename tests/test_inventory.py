"""Inventory changes, provenance, fair independent rechecks and restart recovery."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, load_config
from arb.dashboard import collect_inventory
from arb.db import Database
from arb.inventory import ObservedGoat, price_inventory, refresh_stock, sync_catalog
from arb.inventory_store import InventoryStore
from arb.models import RetailSize
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket


def product(name='ballzy', price=110):
    return fixtures.retail_products()[1].model_copy(deep=True, update={'retailer': name, 'price': price})


@pytest.fixture
def store(tmp_path):
    db = Database(tmp_path / 'inventory.db')
    try:
        yield InventoryStore(db)
    finally:
        db.close()


def cfg():
    c = AppConfig(retailers={n: RetailerConfig() for n in ('ballzy','sportland','teamsport','reede')})
    c.goat.enabled = True
    c.filters.min_profit_eur = 0
    c.goat.refresh_minutes_hot = c.goat.refresh_minutes_warm = 0
    return c


def test_seed_preserves_historical_rows_without_claiming_fresh_stock(store):
    p = product()
    store.db.upsert_retail_product(p)
    store.seed(['ballzy'])
    state = store.state(p.retailer,p.url)
    assert state['backfill_pending'] == 1 and state['stock_checked_at'] is None
    assert store.product(p.retailer,p.url).sizes == p.sizes


def test_reede_bulk_catalog_keeps_the_existing_request_cap_and_real_urls():
    from arb.retailers.reede import ReedeScraper
    async def run():
        scraper=ReedeScraper(RetailerConfig(catalog_api=True,max_pages=1,graphql_batch_size=2))
        scraper.cached_sitemap_slugs=AsyncMock(return_value=['first-shoe','second-shoe','third-shoe'])
        scraper._graphql=AsyncMock(return_value={'products':{'items':[{
            'sku':'KJ1033','url_key':'first-shoe','name':'Campus','stock_status':'IN_STOCK',
            'price_range':{'minimum_price':{'final_price':{'value':99,'currency':'EUR'}}}}]}})
        try:
            rows=await scraper.scan()
            assert len(rows)==1 and rows[0].url=='https://reede.ee/first-shoe'
            assert rows[0].retailer=='reede' and not rows[0].price_verified
            assert scraper._graphql.await_count==1
        finally: await scraper.close()
    asyncio.run(run())


def test_catalog_without_sizes_does_not_erase_confirmed_sizes(store):
    p = product('teamsport')
    store.catalog(p)
    store.detail(p,3600)
    grid = p.model_copy(update={'sizes': [], 'price_verified': False})
    store.catalog(grid)
    assert store.product(p.retailer,p.url).sizes == p.sizes
    assert store.state(p.retailer,p.url)['stock_checked_at'] is not None


def test_reede_rejects_a_cached_api_row_for_another_requested_product():
    from arb.retailers.reede import ReedeScraper
    async def run():
        scraper=ReedeScraper(RetailerConfig(catalog_api=True,max_pages=1,graphql_batch_size=2))
        scraper.cached_sitemap_slugs=AsyncMock(return_value=['requested-shoe'])
        scraper._graphql=AsyncMock(return_value={'products':{'items':[{
            'sku':'WRONG-001','url_key':'unrelated-shoe','name':'Other shoe','stock_status':'IN_STOCK',
            'price_range':{'minimum_price':{'final_price':{'value':99,'currency':'EUR'}}}}]}})
        try: assert await scraper.scan()==[]
        finally: await scraper.close()
    asyncio.run(run())


def test_removed_sizes_and_restock_are_persisted_and_requeue_bids(store):
    p = product()
    store.catalog(p)
    store.detail(p,3600)
    state = store.state(p.retailer,p.url)
    store.priced(state,'no_offer',None,1800)
    gone = p.model_copy(deep=True)
    gone.sizes[0].in_stock = False
    gone.in_stock = False
    store.detail(gone,3600)
    assert store.state(p.retailer,p.url)['next_bid_at'] == ''
    assert not store.product(p.retailer,p.url).in_stock
    store.detail(p,3600)
    assert store.product(p.retailer,p.url).in_stock
    assert store.db.conn.execute('SELECT count(*) FROM inventory_events').fetchone()[0] >= 3


def test_removed_size_rearms_a_real_restock_alert(store):
    p = product()
    p.sizes = [RetailSize(label='42',us_size='8.5'),RetailSize(label='43',us_size='9.5')]
    store.catalog(p)
    store.detail(p,3600)
    key = 'ballzy|variant|42'
    store.db.record_alert(key,20,True,json.dumps({'retail':p.model_dump(mode='json'),
                                               'size_label':'42','size_system':'EU'}))
    fewer = p.model_copy(deep=True,update={'sizes':[p.sizes[1]]})
    store.detail(fewer,3600)
    assert store.db.should_alert(key,20,True,10) == (True,'restock')


def test_sportland_bulk_stock_keeps_exact_identity_checks():
    from arb.retailers.sportland import SportlandScraper
    p = product('sportland')
    p.style_code='KJ1033'
    p.url='https://sportland.ee/product/campus-kj1033'
    item={'sku':'KJ1033','url_key':'campus-kj1033','stock_status':'IN_STOCK',
          'price_range':{'minimum_price':{'final_price':{'value':99,'currency':'EUR'}}}}
    async def run():
        scraper=SportlandScraper(RetailerConfig())
        scraper._graphql=AsyncMock(return_value={'products':{'items':[item]}})
        try:
            [(old,confirmed)]=await scraper.enrich_many([p])
            assert old is p and confirmed.price_verified and confirmed.price==99
            assert 'pageSize: 1' in scraper._graphql.call_args.args[0]
            item['sku']='OTHER_999'
            assert (await scraper.enrich_many([p]))[0][1] is None
        finally: await scraper.close()
    asyncio.run(run())


def test_missing_size_is_sold_out_only_for_complete_product_response(store):
    p = product()
    store.catalog(p)
    store.detail(p,3600)
    fewer = p.model_copy(update={'sizes': [], 'size_stock_unverified': True})
    store.detail(fewer,3600)
    rows = store.db.conn.execute('SELECT in_stock FROM inventory_sizes').fetchall()
    assert all(r[0] is None for r in rows)
    store.detail(fewer.model_copy(update={'size_stock_unverified': False, 'sizes': []}),3600)
    assert all(r[0] == 0 for r in store.db.conn.execute('SELECT in_stock FROM inventory_sizes'))


def test_partial_catalog_and_failed_detail_do_not_invent_sellout(store):
    p, other = product(),product('teamsport')
    store.catalog(p)
    store.catalog(other)
    store.catalog(p.model_copy(update={'price': 99}))
    store.stock_failed(other.retailer,other.url,'HTTP 403',900)
    assert store.product(other.retailer,other.url).in_stock
    assert store.state(other.retailer,other.url)['stock_error'] == 'HTTP 403'


def test_unchanged_no_bid_product_becomes_due_again(store):
    p = product()
    store.catalog(p)
    item = store.state(p.retailer,p.url)
    store.priced(item,'no_offer',None,1800)
    assert store.due_bids('ballzy',1) == []
    store.db.conn.execute("UPDATE inventory_state SET next_bid_at=''")
    store.db.conn.commit()
    assert store.due_bids('ballzy',1)[0]['goat_status'] == 'no_offer'


def test_stock_change_during_bid_request_is_not_lost(store):
    p = product()
    store.catalog(p)
    old = store.state(p.retailer,p.url)
    store.detail(p.model_copy(update={'price': 90}),3600)
    store.priced(old,'no_offer',None,1800)
    current = store.state(p.retailer,p.url)
    assert current['revision'] != current['priced_revision'] and current['next_bid_at'] == ''


def test_existing_backfill_does_not_block_new_products_at_other_stores(store):
    p = product()
    store.db.upsert_retail_product(p)
    store.seed(['ballzy'])
    new = product('teamsport')
    store.catalog(new)
    assert store.due_bids('teamsport',1)[0]['url'] == new.url
    assert store.state(p.retailer, p.url)['backfill_pending'] == 1
    store.priced(store.state(p.retailer,p.url),'no_match',None,1800)
    reopened = InventoryStore(store.db)
    assert reopened.due_bids('teamsport',1)


def test_request_error_is_not_recorded_as_no_bid(store):
    p = product()
    store.db.upsert_retail_product(p)
    store.seed(['ballzy'])
    store.priced(store.state(p.retailer,p.url),'unavailable','HTTP 503',900)
    item = store.state(p.retailer,p.url)
    assert item['backfill_pending'] == 1 and item['priced_revision'] == 0
    assert item['goat_status'] == 'unavailable' and item['bid_error']


def test_market_worker_rechecks_inventory_without_running_a_catalog_crawl(store):
    c = cfg()
    fixtures.seed_catalog(store.db)
    p = product()
    store.db.upsert_retail_product(p)
    store.seed(['ballzy'])
    fake = LiveAliasPacket()
    goat = ObservedGoat(fake,store.db,c.goat)
    scraper = AsyncMock()
    scraper.enrich.return_value = p
    scraper.enrich_many.return_value = [(p, p)]
    notifier = AsyncMock()
    notifier.send.return_value = True
    with patch('arb.inventory.create_scraper',return_value=scraper):
        asyncio.run(price_inventory(c,store,CatalogResolver(None,store.db,3),
            FixtureProvider(fixtures.market_data()),goat,notifier,['ballzy'],once=True))
        assert fake.price_calls == 0 and notifier.send.await_count == 0
        assert store.state('ballzy',p.url)['goat_status'] == 'stock_pending'
        asyncio.run(refresh_stock('ballzy', c, store, scraper))
        asyncio.run(price_inventory(c,store,CatalogResolver(None,store.db,3),
            FixtureProvider(fixtures.market_data()),goat,notifier,['ballzy'],once=True))
    assert fake.price_calls == 1 and notifier.send.await_count == 1
    assert store.state('ballzy',p.url)['goat_status'] == 'available'
    scraper.scan.assert_not_awaited()


def test_catalog_stream_persists_products_before_next_page(store):
    p = product()
    scraper = AsyncMock()
    scraper.fetcher.failures = []
    async def stream():
        yield p
        assert store.product(p.retailer,p.url) is not None
        yield p.model_copy(update={'url':p.url+'?next=1'})
    scraper.iter_catalog = stream
    assert asyncio.run(sync_catalog('ballzy',cfg(),store,scraper)) == (2,2)


def test_stock_worker_records_sizes_and_checks_no_market_prices(store):
    p = product()
    store.catalog(p)
    scraper = AsyncMock()
    scraper.enrich_many.return_value = [(p,p)]
    assert asyncio.run(refresh_stock('ballzy',cfg(),store,scraper)) == 1
    assert store.state(p.retailer,p.url)['stock_checked_at']


def test_shared_cooldown_does_not_fail_every_inventory_item(store):
    import time
    p=product('reede')
    store.catalog(p)
    store.db.retailer_host_cooldown('reede.ee',time.time()+3600)
    scraper=AsyncMock()
    assert asyncio.run(refresh_stock('reede',cfg(),store,scraper))==0
    scraper.enrich_many.assert_not_awaited()
    assert store.state('reede',p.url)['stock_error'] is None


def test_stock_map_only_contains_active_pickup_stores(store):
    for name in ('ballzy','teamsport','sportland','sns'):
        store.catalog(product(name))
    c = cfg()
    c.db_path = store.db.conn.execute('PRAGMA database_list').fetchone()[2]
    result = collect_inventory(c,{})
    assert {p['retailer'] for p in result['items']} == {'ballzy','teamsport','sportland'}
    assert result['overlaps'][0]['shops'] == 3
    with pytest.raises(ValueError):
        collect_inventory(c,{'retailer':['sns']})


def test_checked_in_scope_keeps_estonia_live_and_new_countries_inventory_only():
    c = load_config()
    assert c.inventory.enabled
    assert {n for n,r in c.retailers.items() if r.enabled and r.mode=='live'} == {'ballzy','teamsport','sportland','reede'}
    assert {n for n,r in c.retailers.items() if r.enabled and r.mode=='inventory_only'} == {'sportland_lv','sportland_lt','beamhill_fi'}
