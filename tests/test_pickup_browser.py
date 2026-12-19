import asyncio
import json
import os
import time
import urllib.robotparser
from unittest.mock import AsyncMock

import pytest

from arb import fixtures, pickup_worker as worker, sportland_browser as bridge
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import price_inventory
from arb.inventory_store import InventoryStore, now
from arb.retailers.base import PoliteFetcher
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider


@pytest.fixture
def shop():
    db = Database(':memory:')
    cfg = AppConfig(retailers={'sportland':RetailerConfig(request_delay_seconds=0)})
    cfg.inventory.enabled = True
    store = InventoryStore(db)
    fixtures.seed_catalog(db)
    p = fixtures.retail_products()[0].model_copy(update=dict(
        retailer='sportland', retailer_sku='HQ2010_005', price_verified=False,
        url='https://sportland.ee/product/jordan_hq2010_005'))
    store.catalog(p)
    store.request_stock(store.state(p.retailer, p.url))
    store.retry_confirmation(p.retailer, p.url, now())
    try:
        yield db, cfg, store, p
    finally:
        db.close()


def observation(p):
    return dict(sku=p.retailer_sku,url=p.url,at=time.time(),grid=['42'],unavailable=['45'],
                prices={'42':79.0},branches={'42':['Sportland Viru']})


def consume(shop, notifier):
    db,cfg,store,p = shop
    asyncio.run(price_inventory(cfg,store,CatalogResolver(None,db,3),
                FixtureProvider(fixtures.market_data()),None,notifier,['sportland'],once=True))


def test_browser_to_scanner_no_duplicate_no_inferred_sellout(shop,monkeypatch):
    db,cfg,store,p = shop
    notifier = AsyncMock()
    notifier.send.return_value = True
    blocked = AsyncMock(side_effect=AssertionError('No HTTP confirmation during a browser turn'))
    monkeypatch.setattr(PoliteFetcher,'get',blocked)
    for i in range(2):
        job = bridge.lease(db,cfg)
        assert job['items'] == [dict(sku=p.retailer_sku,url=p.url)]
        assert bridge.lease(db,cfg)['wait'] > 0
        data = dict(id=job['id'],rows=[observation(p)])
        assert bridge.submit(db,data)['accepted'] == 1
        assert bridge.submit(db,data)['expired']
        consume(shop,notifier)
        assert json.loads(db.kv_get('sportland:browser:priced'))['delivered'] == 1-i
        assert not db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()
        stored = store.product('sportland',p.url)
        assert {s.label:s.in_stock for s in stored.sizes} == {'42':True,'44':None,'45':False}
        assert not stored.price_verified
        with db.conn:
            db.conn.execute("UPDATE inventory_state SET next_stock_at=''")
        store.retry_confirmation(p.retailer,p.url,now())
    notifier.send.assert_awaited_once()
    assert 'Sportland Viru' in notifier.send.call_args.args[0]
    blocked.assert_not_awaited()


@pytest.mark.parametrize('bad',[dict(at=0),dict(at=1e15),dict(sku='HQ2010_009'),
    dict(url='https://sportland.ee/checkout'),dict(grid=['42','42']),dict(unavailable=['42']),
    dict(branches={'42':[]}),dict(prices={'42':True}),dict(prices={'42':float('nan')}),
    dict(branches={'42':['Sportland @everyone']}),dict(prices={'44':79.0})])
def test_invalid_observation_never_enters_pricing(shop,bad):
    db,cfg,store,p = shop
    job = bridge.lease(db,cfg)
    with pytest.raises(ValueError):
        bridge.submit(db,dict(id=job['id'],rows=[dict(observation(p),**bad)]))
    assert not db.kv_get(bridge.INBOX)
    assert not store.state(p.retailer,p.url)['stock_checked_at']


def test_outdated_inbox_never_triggers_delivery(shop):
    db,cfg,store,p = shop
    job = bridge.lease(db,cfg)
    bridge.submit(db,dict(id=job['id'],rows=[observation(p)]))
    row=json.loads(db.kv_get(bridge.INBOX))[0]
    row['at'] -= 300
    db.kv_set(bridge.INBOX,json.dumps([row]))
    notifier=AsyncMock()
    consume(shop,notifier)
    notifier.send.assert_not_awaited()
    assert not store.state(p.retailer,p.url)['stock_checked_at']


def test_browser_respects_and_propagates_shared_refusals(shop):
    db,cfg,store,p = shop
    db.retailer_host_cooldown(bridge.HOST,time.time()+115)
    assert 110 < bridge.lease(db,cfg)['wait'] < 120
    assert bridge.active(db)
    db.kv_set('retailer:host:'+bridge.HOST,'{}')
    job = bridge.lease(db,cfg)
    bridge.submit(db,dict(id=job['id'],rows=[],status=403,pause=7200))
    assert bridge.lease(db,cfg)['wait']>=7199
    assert not store.state(p.retailer,p.url)['stock_error']
    assert db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()
    assert not db.retailer_host_cooldown('ballzy.eu')


def test_missing_browser_listing_does_not_clear_stock_or_recheck(shop):
    db,cfg,store,p=shop
    job = bridge.lease(db,cfg)
    bridge.submit(db,dict(id=job['id'],rows=[],missing=[p.url]))
    assert store.product(p.retailer,p.url).in_stock
    assert store.state(p.retailer,p.url)['next_stock_at'] > now()
    assert db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()


def test_browser_access_policy():
    rp=urllib.robotparser.RobotFileParser()
    rp.parse(['User-agent: *','Disallow: /search','Disallow: /checkout'])
    assert worker.allowed(rp, worker.ROOT+'/product/shoes')
    for url in ('https://other.invalid/product/shoes',worker.ROOT+'/search',
                worker.ROOT+'/product/shoes?footwear_size=42',worker.ROOT+'/checkout'):
        assert not worker.allowed(rp,url)


@pytest.mark.skipif(os.environ.get('PICKUP_TEST_BROWSER')!='1',reason='separate browser fixture')
def test_browser_fixture_and_scanner(shop, monkeypatch):
    from playwright.async_api import async_playwright
    db,cfg,store,p = shop
    job = bridge.lease(db,cfg)
    target=job['items'][0]
    markup = """
    <meta charset="utf-8">
    <article aria-label="Põhilised toote detailid">
      <div class="ProductActions-Price" aria-label="Product price: 79.00€"><ins>79.00€</ins><del>140€</del></div>
      <a class="ProductAttributeValue" href="/product/jordan_hq2010_005?footwear_size=1"><span class="ProductAttributeValue-String_isSelected"><div class="ProductAttributeValue-StringText">42</div></span></a>
      <a class="ProductAttributeValue" href="/product/jordan_hq2010_005?footwear_size=3"><span><div class="ProductAttributeValue-StringText">43 1/3</div></span></a>
      <a class="ProductAttributeValue ProductAttributeValue_isNotAvailable" href="/product/jordan_hq2010_005?footwear_size=2"><div class="ProductAttributeValue-StringText">45</div></a>
      <button onclick="document.querySelector('section').hidden=false">Vaata saadavust</button>
    </article>
    <section class="StoreAvailabilityOverlay-Wrapper" hidden>
      <div class="ProductDetails-ProductCode">Tootekood: #HQ2010_005</div>
      <div class="Field-SelectWrapper"><select name="footwear_size"><option value="1">42</option><option value="3">43 1/3</option></select>
      <button role="menuitem" onclick="change()">43 1/3</button></div>
      <div class="StoreAvailabilityOverlay-Price" aria-label="Product price: 79.00€"><ins>79.00€</ins><del>140€</del></div>
      <div class="Table-StoreData"><div class="Table-Availability_isAvailable"></div>
       <span class="Table-LocationName">Sportland Viru</span><span class="Table-Size_isBold">42</span></div>
    </section>
    <script>
        function change(){
            document.querySelector('select').value='3';
            document.querySelector('a span').className='';
            document.querySelectorAll('a span')[1].className='ProductAttributeValue-String_isSelected';
            document.querySelector('.Table-Size_isBold').innerText='43 1/3, ';
            document.querySelector('.Table-LocationName').innerText='Outlet Kurna';
        }
    </script>
    """
    monkeypatch.setattr(worker, 'pace', AsyncMock())
    async def scenario():
        async with async_playwright() as driver:
            browser,page=await worker.open_browser(driver)
            try:
                refused = True
                requested=[]
                async def reply(route):
                    requested.append(route.request.url)
                    if route.request.url == worker.ROBOTS:
                        if refused:
                            return await route.fulfill(status=403,content_type='text/plain',
                                headers={'Retry-After':'7000'},body='Forbidden')
                        return await route.fulfill(content_type='text/plain',body='User-agent: *\nDisallow: /search')
                    assert route.request.url == target['url']
                    await route.fulfill(content_type='text/html; charset=utf-8',body=markup)
                await page.context.route('**/*',reply)
                result=await worker.check_page(page,job)
                assert result['pause']==7000 and requested==[worker.ROBOTS]
                refused=False
                other=await page.context.new_page()
                result=await worker.check_page(other,job)
                assert requested==[worker.ROBOTS,worker.ROBOTS,p.url]
                assert len(result['rows'])==1
                return result['rows'][0]
            finally:
                await browser.close()
    row = asyncio.run(scenario())
    assert row['prices']=={'42':79,'43 1/3':79} and row['unavailable']==['45']
    assert row['branches']=={'42':['Sportland Viru'],'43 1/3':['Outlet Kurna']}
    assert bridge.submit(db,dict(id=job['id'],rows=[row]))['accepted']==1
    notifier=AsyncMock()
    consume(shop,notifier)
    notifier.send.assert_awaited_once()


def test_http_workers_yield_and_recover(shop,monkeypatch):
    db,cfg,store,p=shop
    bridge.lease(db,cfg)
    async def verify():
        fetcher=PoliteFetcher(0,db)
        try:
            mocked=AsyncMock(return_value=None)
            monkeypatch.setattr(fetcher,'_robots_for',mocked)
            assert await fetcher.get(p.url) is None
            mocked.assert_not_awaited()
            db.kv_set(bridge.OWNER,'0')
            assert await fetcher.get(p.url) is None
            mocked.assert_awaited_once()
        finally:
            await fetcher.close()
    asyncio.run(verify())


def test_failed_browser_delivery_gets_another_turn(shop):
    db,cfg,store,p=shop
    job = bridge.lease(db,cfg)
    bridge.submit(db,dict(id=job['id'],rows=[observation(p)]))
    notifier=AsyncMock()
    notifier.send.return_value=False
    consume(shop,notifier)
    assert not db.conn.execute('SELECT 1 FROM opportunities').fetchone()
    assert db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()
    state=store.state(p.retailer,p.url)
    assert state['next_stock_at']==state['next_bid_at']


def test_hosted_worker_waits_reserves_then_prices(tmp_path, monkeypatch):
    cfg=AppConfig(db_path=str(tmp_path/'scanner.db'),retailers={'sportland':RetailerConfig()})
    cfg.inventory.enabled=True
    db=Database(cfg.db_file)
    try:
        store=InventoryStore(db)
        fixtures.seed_catalog(db)
        p=fixtures.retail_products()[0].model_copy(update=dict(retailer='sportland',
            retailer_sku='HQ2010_005',url='https://sportland.ee/product/jordan_hq2010_005'))
        store.catalog(p)
        store.retry_confirmation(p.retailer,p.url,now())
        db.retailer_host_cooldown(bridge.HOST,time.time()+200)
        calls=[]
        def fake(job):
            calls.append(job['id'])
            return dict(id=job['id'],rows=[observation(p)])
        monkeypatch.setattr(bridge,'isolated_session',fake)
        assert 190 < bridge.hosted_cycle(cfg) < 210 and not calls
        assert bridge.active(db)
        db.kv_set('retailer:host:'+bridge.HOST,'{}')
        assert bridge.hosted_cycle(cfg)==90 and len(calls)==1
        notifier=AsyncMock()
        consume((db,cfg,store,p),notifier)
        notifier.send.assert_awaited_once()
        assert json.loads(db.kv_get(bridge.LAST))['accepted']==1
    finally:
        db.close()
