import asyncio
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import sportland_kust as feed
from arb.db import Database
from arb.fixtures import retail_products
from arb.inventory_store import InventoryStore

PATH = '/en/p/air-jordan-1-low-se'
ITEM = '''<a href="/en/p/air-jordan-1-low-se">
<img alt="Other image">
<span data-testid="product-card-title">Air Jordan 1 Low Se</span>
<span data-testid="product-card-shop-price"><span>€100.00</span><span>€70.00</span>
<span data-testid="product-card-shop-name">at Sportland</span></span>
<span data-testid="product-card-availability" data-availability="inStock">In stock</span>
</a>'''
HOME = '''<h1>Sportland</h1>
<section data-testid="titled-row"><h2>New at this shop</h2>''' + ITEM + '''</section>
<section data-testid="shop-listing"><a href="/en/shop/sportland?category=246">Shoes<span>1,100</span></a>
<a href="/en/shop/sportland?category=0">Other 14</a>
<a href="/en/shop/sportland?sort=newest">Newest</a>
<ul data-testid="product-grid"><li>''' + ITEM + '''</li></ul></section>'''


def test_shop_cards_are_merchant_specific():
    page=feed.parse(HOME)
    assert page.rows[PATH]==dict(path=PATH,name="Air Jordan 1 Low Se",price=7000,regular=10000,
                                 status="in",featured=True,grid=True)
    assert page.categories=={"246":1100,"0":14}
    assert feed.parse(HOME.replace('inStock','missing')).rows[PATH]["status"]=="unknown"
    assert feed.parse(HOME.replace('In stock','Price may have changed')).rows[PATH]["status"]=="stale"
    assert feed.parse(HOME.replace('inStock','outOfStock')).rows[PATH]["status"]=="out"


@pytest.mark.parametrize('bad',[HOME.replace('at Sportland','at Outlet'),HOME.replace('€70.00','€0.00'),
    HOME.replace('/en/p/','https://bad.example/'),HOME.replace('€70.00','USD 70.00'),
    HOME.replace('€70.00','€71.00',1),HOME.replace('€70.00','€130.00'),
    '<script>'+HOME+'</script>',HOME.replace('<h1>Sportland','<h1>Other')])
def test_bad_data_not_saved(bad):
    with pytest.raises(ValueError):
        feed.parse(bad)


def test_limited_to_shop_and_advertised_pages():
    state=feed.batch({},feed.parse(HOME),None,1000)
    assert state["todo"]==[['246',1],['0',1]]
    assert state["expected"]==1114
    page=feed.parse(HOME+'<a href="/en/shop/sportland?category=246&amp;page=2">2</a>')
    feed.batch(state,page,state["todo"][0],1001)
    assert state["todo"]==[['0',1],['246',2]]
    assert feed.url_for(['246',2])=='https://kust.ee/en/shop/sportland?category=246&page=2'
    for job in [('246&sort=newest',1),('0',-1),('246',500),('../go/2',1)]:
        with pytest.raises(ValueError):
            feed.url_for(job)


def test_comparison_does_not_change_stock_price_or_alerts():
    db=Database(':memory:')
    try:
        feed.prepare(db)
        store=InventoryStore(db)
        p=retail_products()[0].model_copy(update=dict(retailer="sportland",url=feed.catalog.PRODUCT+'jordan_hq2010_005'))
        store.catalog(p)
        state={"round":"a"}
        names=feed.name_index(db)
        page=feed.parse(HOME)
        assert feed.save(db,page,names,state)==(1,0,1)
        assert feed.save(db,page,names,state)==(0,0,0)
        lower=feed.parse(HOME.replace('€70.00','€50.00'))
        assert feed.save(db,lower,names,state)==(0,1,1)
        assert db.conn.execute("SELECT hint FROM sportland_sweep").fetchone()[0]==50
        assert feed.summary(db,state)['down']==1
        assert store.product('sportland',p.url).price==79
        assert not store.state('sportland',p.url)['stock_checked_at']
        assert not db.conn.execute("SELECT 1 FROM opportunities").fetchone()
        store.catalog(p.model_copy(update=dict(url=p.url+'_v2')))
        assert not feed.name_index(db)[feed.norm(p.name)]
        assert feed.save(db,feed.parse(HOME.replace('inStock','outOfStock')),feed.name_index(db),state)[2]==0
        assert store.product('sportland',p.url).in_stock
    finally:
        db.close()


def test_refusal_retains_cursor_and_host_isolation():
    db=Database(':memory:')
    try:
        feed.prepare(db)
        state={}
        fetch=AsyncMock()
        fetch.get_response.return_value=httpx.Response(200,headers={'content-type':'text/html'},
            text=HOME,request=httpx.Request("GET",feed.url_for(None)))
        db.retailer_host_cooldown('sportland.ee',feed.time.time()+400)
        asyncio.run(feed.cycle(db,state,fetch,{}))
        todo=state['todo'][:]
        assert todo and db.retailer_host_cooldown('sportland.ee')>feed.time.time()
        fetch.get_response.return_value=None
        fetch.last_status={feed.url_for(todo[0]):403}
        assert asyncio.run(feed.cycle(db,state,fetch,{}))>=3600
        assert json.loads(db.kv_get(feed.STATE))['todo']==todo
        assert feed.summary(db,state)['products']==1
        assert db.conn.execute('SELECT count(*) FROM retail_products').fetchone()[0]==0
    finally:
        db.close()


def test_catalog_dashboard_is_read_only_and_escaped():
    from arb.sportland_prices import prices, render
    db=Database(':memory:')
    try:
        feed.prepare(db)
        assert not prices(db.conn,{})['items']
        state=feed.batch({},feed.parse(HOME),None,1000)
        feed.save(db,feed.parse(HOME.replace("Jordan","Jordan &lt;mark&gt;")),{},state)
        state['last']=feed.now()
        db.kv_set(feed.STATE,json.dumps(state))
        for view in ['all','sale','new','stock']:
            result=prices(db.conn,{'view':[view]})
            assert result['total']==1 and result['state']['loaded']==1
            body=render(result).decode()
            assert '€70.00' in body and '−30%' in body and 'Jordan &lt;mark&gt;' in body
        assert prices(db.conn,{'view':['drops']})['total']==0
        assert prices(db.conn,{'q':["%"]})["total"]==0
        assert b'<script>' not in render(prices(db.conn,{'q':['<script>']}))
        db.conn.execute("UPDATE sportland_kust SET observed='2000-01-01'")
        assert prices(db.conn,{})['total']==0
    finally:
        db.close()


def test_age_sample_must_match_exact_merchant_and_price():
    card=feed.parse(HOME).rows[PATH]
    offer='''<li><div data-testid="offer-row"><a href="/en/shop/sportland">Sportland</a>
        <span>€70.00</span><span data-testid="offer-checked">Price updated yesterday at 18:14</span>
        </div></li>'''
    assert feed.price_note(offer,card)['note']=='Price updated yesterday at 18:14'
    assert not feed.price_note(offer.replace("sportland","elsewhere"),card)
    assert not feed.price_note(offer.replace("70.00","7.00"),card)
    assert not feed.price_note(offer+offer,card)


def test_arrivals_beyond_the_featured_row_after_a_complete_pass():
    from arb.sportland_prices import prices, render
    db=Database(':memory:')
    try:
        feed.prepare(db)
        page=feed.parse(HOME.replace("New at this shop","Popular"))
        state=feed.batch({},page,None,1000)
        feed.save(db,page,{},state)
        for job in list(state['todo']):
            feed.batch(state,page,job,1010)
        assert not state.get('baseline')
        feed.finish_page(state)
        assert state['baseline']==state['complete']
        state=feed.batch(state,page,None,18000)
        db.kv_set(feed.STATE,json.dumps(state))
        assert not prices(db.conn,{'view':['new']})['items']
        feed.save(db,feed.parse(HOME.replace("New at this shop","Popular").replace(
            '/en/p/air-jordan-1-low-se','/en/p/air-jordan-1-low-se-2')),{},state)
        assert feed.summary(db,state)['since_baseline']==1
        data=prices(db.conn,{'view':['new']})
        assert data['total']==1 and b'First seen' in render(data)
        assert prices(db.conn,{})['total']==2
        for job in list(state['todo']):
            feed.batch(state,page,job,19000)
        feed.finish_page(state)
        db.kv_set(feed.STATE,json.dumps(state))
        assert prices(db.conn,{})['total']==1
        assert db.conn.execute('SELECT count(*) FROM sportland_kust WHERE status=?',('in',)).fetchone()[0]==2
    finally:
        db.close()


def test_last_initial_grid_does_not_count_as_arrivals():
    db=Database(':memory:')
    try:
        feed.prepare(db)
        page=feed.parse(HOME.replace("New at this shop","Popular"))
        state=feed.batch({},page,None,1000)
        state['todo']=[['246',1]]
        feed.batch(state,page,state['todo'][0],1010)
        before=feed.now()
        feed.save(db,page,{},state,"246")
        feed.finish_page(state)
        assert feed.summary(db,state)['since_baseline']==0
        # Upgrade an older saved boundary with a separate later listing.
        state.pop("baseline_version")
        state["baseline"]=before
        db.conn.execute("""INSERT INTO sportland_kust(path,name,price,status,first_seen,observed,round_id)
                      VALUES ('/en/p/another','Another',5500,'in','2099-01-01','2099-01-01',?)""",
                      (state['round'],))
        db.kv_set(feed.STATE,json.dumps(state))
        upgraded=feed.load_progress(db)
        assert feed.summary(db,upgraded)['since_baseline']==1
        assert feed.load_progress(db)==upgraded
    finally:
        db.close()
