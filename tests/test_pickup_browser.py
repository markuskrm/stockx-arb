import asyncio
import json
import os
import time
import urllib.robotparser
from unittest.mock import AsyncMock

import pytest

from arb import fixtures, pickup_worker as worker, sportland_browser as bridge
from arb import sportland_catalog as catalog
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import price_inventory, refresh_stock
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


def refused_at(db, stamp):
    """The state the previous version left behind: a shorter pause that has ended."""
    db.kv_set('sportland:refusal_streak','15')
    db.kv_set('sportland:last_refusal',json.dumps(dict(status=403,resource='browser',checked_at=stamp)))
    db.kv_set('retailer:host:'+bridge.HOST,json.dumps(dict(until=min(stamp+21600,time.time()-1))))


def test_daily_check_prefers_current_lead_but_requires_direct_evidence(shop):
    from arb.sportland_leads import LEADS
    from arb.inventory import sportland_recovery_wait
    db,cfg,store,p = shop
    refused_at(db,time.time()-90000)
    other = p.model_copy(update=dict(url='https://sportland.ee/product/another_hq2010_005'))
    store.catalog(other)
    lead = dict(url=other.url, code=p.style_code, price=1, sizes=[dict(label='42',in_stock=True)])
    db.kv_set(LEADS,json.dumps(dict(at=now(),leads=[lead])))
    job = bridge.lease(db,cfg)
    assert job['items'] == [dict(url=other.url, sku=other.retailer_sku)]
    assert not job['page']
    bridge.submit(db,dict(id=job['id'],rows=[],status=403,pause=3600))
    assert db.sportland_refused() and bridge.lease(db,cfg)['wait'] > 86300
    assert not store.state('sportland',other.url)['stock_checked_at']
    assert not db.conn.execute('SELECT 1 FROM opportunities').fetchone()
    refused_at(db,time.time()-90000)
    db.kv_set('sportland:attempt','0')
    job = bridge.lease(db,cfg)
    bridge.submit(db,dict(id=job['id'],rows=[observation(other)]))
    assert 85 < sportland_recovery_wait(store,'sportland') <= 90
    assert not db.sportland_refused()
    verified, _ = bridge.receive(store,cfg)
    assert verified.price == 79 and verified.price_verified


def test_stale_or_mismatched_lead_cannot_select_daily_target(shop):
    from arb.sportland_leads import LEADS
    db,cfg,store,p = shop
    for stamp,code in [('2020-01-01T00:00:00+00:00',p.style_code), (now(),'OTHER')]:
        db.kv_set(LEADS,json.dumps(dict(at=stamp,leads=[dict(url=p.url,code=code)])))
        assert bridge.recovery_target(db) is None


def test_no_due_stock_recovers_through_small_listing_not_sitemap(shop):
    db,cfg,store,p = shop
    refused_at(db,time.time()-90000)
    store.stock_failed('sportland',p.url,'unavailable',7200)
    job = bridge.lease(db,cfg)
    assert not job['items'] and job['page'] in catalog.PAGES[1:]
    bridge.submit(db,dict(id=job['id'],rows=[],hints=[]))
    assert db.sportland_refused()
    assert bridge.lease(db,cfg)['wait'] > 86300


def test_refused_group_makes_one_attempt_every_24_hours(shop,monkeypatch):
    db,cfg,store,p = shop
    refused_at(db,time.time()-23*3600)
    assert 3500 < bridge.lease(db,cfg)['wait'] <= 3602     # an old 6 hour pause does not count
    start,clock = time.time(),[time.time()]
    monkeypatch.setattr(bridge.time,'time',lambda:clock[0])
    attempts=[]
    outcomes=[dict(status=403,pause=3600),dict(status=429,pause=60),dict(pause=180),
              dict(missing=[p.url]),None]             # None: the browser never reports back
    while clock[0] < start+5*86400:
        job = bridge.lease(db,cfg)
        if 'id' not in job:
            clock[0] += 600
            continue
        assert len(job['items']) == 1 and not job['page']
        result = outcomes[len(attempts)]
        attempts.append(clock[0])
        if result is not None:
            bridge.submit(db,dict(result,id=job['id'],rows=[]))
        assert db.sportland_refused()
        with db.conn:
            db.conn.execute("UPDATE inventory_state SET next_stock_at=''")
    assert len(attempts) == 5
    assert min(b-a for a,b in zip(attempts,attempts[1:])) >= 86400


@pytest.mark.parametrize('reply',['page','no longer listed'])
def test_one_normal_answer_resumes_http_checks_only(shop,reply):
    db,cfg,store,p = shop
    refused_at(db,time.time()-86401)
    assert db.retailer_host_turn(bridge.HOST,36,time.time()) > 0       # not for ordinary clients
    job = bridge.lease(db,cfg)
    result = (dict(rows=[observation(p)]) if reply == 'page'
              else dict(rows=[],missing=[p.url],answered=True))
    bridge.submit(db,dict(result,id=job['id']))
    assert not db.sportland_refused()
    assert bridge.lease(db,cfg) == {'wait':600}
    assert db.retailer_host_turn(bridge.HOST,36,time.time()) == 0
    assert db.retailer_host_turn('outlet.sportland.ee',36,time.time()) > 80000


def test_missing_browser_listing_does_not_clear_stock_or_recheck(shop):
    db,cfg,store,p=shop
    job = bridge.lease(db,cfg)
    bridge.submit(db,dict(id=job['id'],rows=[],missing=[p.url]))
    assert store.product(p.retailer,p.url).in_stock
    assert store.state(p.retailer,p.url)['next_stock_at'] > now()
    assert db.conn.execute('SELECT 1 FROM inventory_rechecks').fetchone()


def test_catalog_discovers_without_assuming_price_or_stock(shop):
    db,cfg,store,p = shop
    catalog.prepare(db)
    url = catalog.PRODUCT+'new_shoe_hq2010_005'
    hints = worker.parse_map(f'<loc>{url}</loc><loc>{url}</loc><loc>{url}?q=a</loc>'
                             '<loc>https://other.invalid/product/test</loc>')
    assert hints == [dict(url=url)]
    catalog.queue(db,hints+[dict(url=p.url,price=60)],sweep=True)
    assert store.product('sportland',url) is None
    assert store.product('sportland',p.url).price==79
    assert dict(db.conn.execute('SELECT url,reason FROM sportland_sweep')) == {
        url:'unseen',p.url:'lower_listed_price'}
    job = bridge.lease(db,cfg)
    assert dict(url=url,sku=None) in job['items']
    row = dict(observation(p),url=url,name=p.name,regular=140)
    with pytest.raises(ValueError):
        bridge.submit(db,dict(id=job['id'],rows=[dict(row,sku='HQ2010_009')]))
    bridge.submit(db,dict(id=job['id'],rows=[row],hints=hints))
    notifier=AsyncMock()
    notifier.send.return_value=True
    consume(shop,notifier)
    new = store.product('sportland',url)
    assert new.retailer_sku==p.retailer_sku and new.style_code==p.style_code
    assert new.on_sale and new.list_price==140 and new.price==79
    assert store.state('sportland',url)['stock_checked_at']
    notifier.send.assert_awaited_once()


def test_sweep_priorities_and_cooldown(shop):
    db,cfg,store,p = shop
    catalog.prepare(db)
    for i in range(6):
        other=p.model_copy(update=dict(url=catalog.PRODUCT+f'shoe_{i}_hq2010_005'))
        store.catalog(other)
        store.catalog(other.model_copy(update=dict(price=60.0)))
    catalog.queue(db,[dict(url=catalog.PRODUCT+f'shoe_new_{i}') for i in range(6)],sweep=True)
    job=bridge.lease(db,cfg)
    reasons=dict(db.conn.execute('SELECT url,reason FROM sportland_sweep'))
    assert len(job['items'])==4 and job['items'][0]['url']==p.url
    assert {'unseen','price_drop'} <= {reasons[r['url']] for r in job['items']}
    bridge.submit(db,dict(id=job['id'],rows=[],hints=[dict(url=p.url,price=20)],
                          status=403,pause=3600))
    assert not db.kv_get(catalog.CURSOR)
    assert db.conn.execute('SELECT count(checked) FROM sportland_sweep').fetchone()[0]==0
    assert store.product('sportland',p.url).price==79


def test_sweep_uses_normal_batch_capacity_and_marks_only_confirmed(shop):
    db,cfg,store,p=shop
    catalog.prepare(db)
    for i in range(8):
        store.catalog(p.model_copy(update=dict(url=catalog.PRODUCT+f'other_shoe_{i}')))
    lead=catalog.PRODUCT+'other_shoe_7'
    catalog.queue(db,[dict(url=lead,price=50)])
    normal=store.due_stock('sportland',4)
    assert lead not in [r['url'] for r in normal]
    sent=[]
    class Bulk:
        async def enrich_many(self, products):
            sent.extend(r.url for r in products)
            return [(r,r.model_copy(update=dict(price_verified=True))) for r in products]
    assert asyncio.run(refresh_stock('sportland',cfg,store,Bulk(),limit=4))==4
    assert sent[:3]==[r['url'] for r in normal[:3]]
    assert sent[-1]==lead
    assert db.conn.execute('SELECT checked FROM sportland_sweep WHERE url=?',(lead,)).fetchone()[0]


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
    job['page']=catalog.PAGES[1]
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
                    if route.request.url == job['page']:
                        return await route.fulfill(content_type='text/html; charset=utf-8',body="""
                            <article><a href="/product/shoe_new_000">Jalatsid</a>
                            <span aria-label="Product price: 64,99€"></span></article>""")
                    assert route.request.url == target['url']
                    await route.fulfill(content_type='text/html; charset=utf-8',body=markup)
                await page.context.route('**/*',reply)
                result=await worker.check_page(page,job)
                assert result['pause']==7000 and requested==[worker.ROBOTS]
                refused=False
                other=await page.context.new_page()
                result=await worker.check_page(other,job)
                assert requested==[worker.ROBOTS,worker.ROBOTS,job['page'],p.url]
                assert result['hints']==[dict(url=catalog.PRODUCT+'shoe_new_000',price=64.99,footwear=True)]
                assert len(result['rows'])==1
                return result['rows'][0]
            finally:
                await browser.close()
    row = asyncio.run(scenario())
    assert row['regular']==140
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
        calls=[]
        def fake(job):
            calls.append(job['id'])
            return dict(id=job['id'],rows=[observation(p)])
        monkeypatch.setattr(bridge,'isolated_session',fake)
        db.kv_set('retailer:host:'+bridge.HOST,json.dumps(dict(last=time.time())))
        assert bridge.hosted_cycle(cfg)==60 and not calls
        db.kv_set('retailer:host:'+bridge.HOST,'{}')
        db.retailer_host_cooldown(bridge.HOST,time.time()+200)
        assert 190 < bridge.hosted_cycle(cfg) < 210 and not calls
        assert bridge.active(db)
        db.kv_set('retailer:host:'+bridge.HOST,'{}')
        assert bridge.hosted_cycle(cfg)==90 and len(calls)==1
        assert time.time()<float(db.kv_get(bridge.OWNER))<time.time()+30
        notifier=AsyncMock()
        consume((db,cfg,store,p),notifier)
        notifier.send.assert_awaited_once()
        assert json.loads(db.kv_get(bridge.LAST))['accepted']==1
    finally:
        db.close()


def branch_item():
    def variant(size, option, status):
        return dict(product=dict(
            sku='HQ2010_005_' + size, footwear_size=option, stock_status=status,
            price={'maximalPrice': {'amount': dict(currency='EUR', value=79)}},
            price_range={'minimum_price': {'final_price': dict(currency='EUR', value=79),
                                           'regular_price': dict(currency='EUR', value=79)}},
            assigned_sources=[dict(name='Sportland Viru', source_code='2975',
                                   city='Tallinn', status=1, available_qty=2)]))
    return dict(url_key='jordan_hq2010_005', sku='HQ2010_005', stock_status='IN_STOCK',
                configurable_options=[dict(attribute_code='footwear_size', values=[
                    dict(value_index=17, label='42'), dict(value_index=18, label='44')])],
                variants=[variant('42', 17, 'IN_STOCK'), variant('44', 18, 'OUT_OF_STOCK')])


def branch_fetch(shop, items, *, age=0, outlet=False, approved=True, sku=None, redirected=False):
    from email.utils import formatdate
    from types import SimpleNamespace
    import httpx
    from arb.retailers.sportland_store import pickup_batch
    db, cfg, store, p = shop

    async def get(url):
        from urllib.parse import unquote
        if not outlet and approved and getattr(db, 'share_sportland_pickups', False):
            assert 'sku url_key stock_status' in unquote(url) and 'final_price' in unquote(url)
        return httpx.Response(200, request=httpx.Request('GET', url if not redirected else p.url),
                              headers={'Date': formatdate(time.time()+1, usegmt=True), 'Age': str(age)},
                              json={'data': {'products': {'items': items}}})
    fetcher = SimpleNamespace(db=db, get_response=get)
    return asyncio.run(pickup_batch(fetcher, {'jordan_hq2010_005': sku or p.style_code},
                                    approved_only=approved, include_shelf_signals=True, outlet=outlet))


def test_branch_to_scanner_uses_exact_pickup_only(shop, monkeypatch):
    from arb import sportland_pickup as shared
    db, cfg, store, p = shop
    shared.enable(db)
    notifier = AsyncMock()
    notifier.send.return_value = True
    blocked = AsyncMock(side_effect=AssertionError('Pickup already verified'))
    monkeypatch.setattr(PoliteFetcher, 'get', blocked)
    monkeypatch.setattr(PoliteFetcher, 'get_response', blocked)
    for i in range(2):
        result = branch_fetch(shop, [branch_item()])
        # The research board can inspect shelf stock. The scanner must exclude it.
        assert 'Sportland Viru' in result['jordan_hq2010_005'][1]['44']
        db.retailer_host_cooldown(bridge.HOST, time.time()+3600)
        consume(shop, notifier)
        summary = json.loads(db.kv_get('sportland:branch:priced'))
        assert summary['delivered'] == 1-i
        assert summary['sizes'] == 1
        assert not store.state(p.retailer, p.url)['stock_checked_at']
        assert not store.product(p.retailer, p.url).price_verified
        assert shared.take(store, cfg) is None
        assert db.retailer_host_cooldown(bridge.HOST) > time.time()+3500
    notifier.send.assert_awaited_once()
    assert 'Sportland Viru' in notifier.send.call_args.args[0]
    blocked.assert_not_awaited()


@pytest.mark.parametrize('bad', [
    'out_of_stock', 'supplier_sku', 'child_sku', 'price', 'money', 'quantity', 'disabled', 'unapproved',
    'age', 'duplicate_product', 'duplicate_variant', 'duplicate_label', 'size', 'redirect', 'outlet',
    'research_only', 'request_sku', 'no_opt_in', 'parent_out', 'final_currency',
    'final_missing', 'price_conflict', 'same_child'])
def test_bad_branch_evidence_excluded(shop, bad):
    from arb import sportland_pickup as shared
    db, cfg, store, p = shop
    if bad != 'no_opt_in':
        shared.enable(db)
    item = branch_item()
    child = item['variants'][0]['product']
    source = child['assigned_sources'][0]
    values = item['configurable_options'][0]['values']
    if bad == 'out_of_stock':
        child['stock_status'] = 'OUT_OF_STOCK'
    if bad == 'parent_out':
        item['stock_status'] = 'OUT_OF_STOCK'
    if bad == 'final_missing':
        del child['price_range']
    if bad == 'final_currency':
        child['price_range']['minimum_price']['final_price']['currency'] = 'USD'
    if bad == 'price_conflict':
        child['price_range']['minimum_price']['final_price']['value'] = 85
    if bad == 'same_child':
        item['variants'][1]['product']['sku'] = child['sku']
    if bad == 'supplier_sku':
        item['sku'] = 'HQ2010_009'
    if bad == 'child_sku':
        del child['sku']
    if bad == 'price':
        item['price'] = child.pop('price')
    if bad == 'money':
        child['price']['maximalPrice']['amount']['currency'] = 'USD'
    if bad == 'quantity':
        source['available_qty'] = 0
    if bad == 'disabled':
        source['status'] = 0
    if bad == 'unapproved':
        source['source_code'] = '1111'
    if bad == 'duplicate_variant':
        item['variants'].append(item['variants'][0])
    if bad == 'duplicate_label':
        values[1]['label'] = values[0]['label']
    if bad == 'size':
        values[0]['label'] = 'XL'
    branch_fetch(shop, [item, item] if bad == 'duplicate_product' else [item],
                 age=300 if bad == 'age' else 0, outlet=bad == 'outlet',
                 redirected=bad == 'redirect', approved=bad != 'research_only',
                 sku='HQ2010-009' if bad == 'request_sku' else None)
    assert shared.take(store, cfg) is None
    assert not store.state(p.retailer, p.url)['stock_checked_at']


def test_branch_evidence_can_be_superseded_before_delivery(shop, monkeypatch):
    from datetime import datetime, timezone
    from arb import sportland_pickup as shared
    db, cfg, store, p = shop
    shared.enable(db)
    branch_fetch(shop, [branch_item()])
    _, row = shared.take(store, cfg)
    assert shared.current(db, row)
    branch_fetch(shop, [])
    assert not shared.current(db, row)
    assert shared.take(store, cfg) is None
    branch_fetch(shop, [branch_item()])
    # Make the catalog observation strictly later even on a coarse clock.
    later = datetime.fromtimestamp(time.time() + 36, timezone.utc).isoformat()
    monkeypatch.setattr('arb.inventory_store.now', lambda: later)
    store.catalog(p)
    assert shared.take(store, cfg) is None
    assert not store.state(p.retailer, p.url)['stock_checked_at']


def test_branch_sale_price_is_specific_to_the_size(shop, monkeypatch):
    from datetime import datetime, timezone
    from arb import sportland_pickup as shared
    db, cfg, store, p = shop
    shared.enable(db)
    item = branch_item()
    child = item['variants'][0]['product']
    child['price_range']['minimum_price']['final_price']['value'] = 68.95
    branch_fetch(shop, [item])
    confirmed, evidence = shared.take(store, cfg)
    assert confirmed.price == 68.95 and confirmed.list_price == 79 and confirmed.on_sale
    assert evidence['prices'] == {'42': 68.95}
    # A mixed grid keeps exact EUR prices but cannot assume a blanket sale.
    # Simulate the next request turn. Equal timestamps cannot supersede
    # positive evidence, and two mock calls can share a Windows clock tick.
    later = evidence['at'] + 36
    monkeypatch.setattr(time, 'time', lambda: later)
    monkeypatch.setattr('arb.retailers.sportland_store.utcnow',
                        lambda: datetime.fromtimestamp(later, timezone.utc))
    item['variants'][1]['product']['stock_status'] = 'IN_STOCK'
    branch_fetch(shop, [item])
    mixed, evidence = shared.take(store, cfg)
    assert evidence['prices'] == {'42': 68.95, '44': 79}
    assert not mixed.on_sale and mixed.list_price is None
    assert mixed.for_size(mixed.sizes[1]).price == 79
