"""Country inventory must not spend Estonia's API budget or leak into its feed."""
import asyncio
import copy
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig, AliasConfig, ProfitConfig
from arb.db import Database
from arb.dashboard import collect_inventory
from arb.inventory import price_inventory
from arb.inventory_store import InventoryStore
from arb.models import Product
from arb.operators import OperatorProfile, OperatorStore, ClaimConflict, operator_pricing_config
from arb.regions import ALIAS_REFERENCE_SELLER_FEE_USD
from arb.retailers.beamhill import BeamhillScraper
from arb.retailers.sportland import SportlandLVScraper, SportlandLTScraper
from arb.retailers.ballzy import BallzyLVScraper
from arb.scanner import _evaluate_product, _maybe_alert, ScanStats


PAGE='''<meta property="og:price:currency" content="EUR"><p class="mechanic-model-number">U204LMMC MMC</p><span>The size chart is in Men's US sizes.</span>'''
DATA={'handle':'new-balance-u204lmmc','title':'New Balance 204L','vendor':'New Balance',
      'options':[{'name':'Shoe size','position':1,'values':['4,5','5']}],
      'variants':[{'options':['4,5'],'sku':'0198686845043','barcode':'0198686845043','price':15000,'available':True},
                  {'options':['5'],'barcode':'0198686845050','price':15000,'available':False}]}


def parse(page=PAGE, data=None):
    # Pure parser; no client construction or live network.
    return object.__new__(BeamhillScraper).parse('new-balance-u204lmmc',page,data or copy.deepcopy(DATA))


def test_finnish_source_uses_explicit_model_currency_native_gender_size_and_real_stock():
    p=parse()
    assert p.country_code=='FI' and p.retailer=='beamhill_fi' and p.style_code=='U204LMMC'
    assert p.price==150 and p.price_verified and p.pickup_available is None
    assert [(s.label,s.system,s.us_size,s.in_stock) for s in p.sizes]==[('4.5','USM','M4.5',True),('5','USM','M5',False)]
    assert p.sizes[0].ean=='0198686845043'


@pytest.mark.parametrize('page', [PAGE.replace('EUR','USD'), PAGE.replace('EUR',''),
    PAGE.replace("Men's US sizes",'sizes'), PAGE+'<p class="mechanic-model-number">DIFFERENT-123</p>',
    PAGE+"<span>The size chart is in Women's EU sizes.</span>"])
def test_finnish_source_rejects_ambiguous_identity_currency_or_sizing(page):
    assert parse(page) is None


def test_finnish_unknown_variant_is_not_a_false_sellout_or_a_guessed_colourway():
    data=copy.deepcopy(DATA);data['variants'][0].pop('available')
    assert parse(data=data) is None
    data=copy.deepcopy(DATA);data['options'].append({'name':'Color','position':2,'values':['red','blue']})
    assert parse(data=data) is None


def test_regional_ballzy_non_ee_store_id_and_url_are_isolated():
    scraper=object.__new__(BallzyLVScraper)
    p=scraper._product_from_grid_item({'store_id':'3','sku':'HQ2010_005_8.5_CNF','url_key':['nike-test'],
        'name':'Nike','regular_price':100,'size_value':['42']})
    assert p.country_code=='LV' and p.retailer=='ballzy_lv' and '/lv/product/' in p.url


def test_parsers_accept_actual_bounded_railway_captures_without_network():
    import json
    from pathlib import Path
    captured=json.loads((Path(__file__).parent/'fixtures/regional-public-20261129.json').read_text())
    for key,cls,cc in [('sportland_lv',SportlandLVScraper,'LV'),('sportland_lt',SportlandLTScraper,'LT')]:
        item=captured[key]['data']['products']['items'][0]
        p=object.__new__(cls)._product_from_item(item)
        sizes,unknown=cls._sizes_with_stock(item)
        assert p.country_code==cc and p.price>0 and p.style_code
        assert sizes and any(s.in_stock is True for s in sizes)
    raw=captured['beamhill'];p=object.__new__(BeamhillScraper).parse(raw['product']['handle'],raw['page_evidence'],raw['product'])
    assert p.country_code=='FI' and p.style_code=='U204LMMC' and p.price==150
    assert len(p.sizes)==16 and any(s.in_stock is True for s in p.sizes)


@pytest.mark.parametrize('retailer,country', [('sportland_lv','LV'),('sportland_lt','LT'),('beamhill_fi','FI')])
def test_inventory_only_worker_never_calls_evaluator_resolver_provider_or_notifier(retailer,country):
    db=Database(':memory:')
    try:
        store=InventoryStore(db)
        p=fixtures.retail_products()[1].model_copy(deep=True,update={'retailer':retailer,'country_code':country,'url':'https://example.org/item'})
        store.catalog(p);store.detail(p,3600)
        cfg=AppConfig(execution_country=country,retailers={retailer:RetailerConfig(mode='inventory_only')})
        resolver,provider,notifier=AsyncMock(),AsyncMock(),AsyncMock();evaluator=AsyncMock()
        with patch('arb.scanner._evaluate_product',evaluator),patch('arb.inventory.create_scraper',return_value=AsyncMock()):
            asyncio.run(price_inventory(cfg,store,resolver,provider,None,notifier,[retailer],once=True))
        evaluator.assert_not_awaited();assert not resolver.mock_calls and not provider.mock_calls and not notifier.mock_calls
        assert store.state(retailer,p.url)['goat_status']=='inventory_only'
    finally:db.close()


def test_foreign_product_is_rejected_before_paid_resolve_even_if_mode_is_misconfigured():
    p=parse();resolver=AsyncMock();provider=AsyncMock()
    result=asyncio.run(_evaluate_product(p,AppConfig(),None,resolver,provider,None,True))
    assert result==([],False) and not resolver.mock_calls and not provider.mock_calls
    p.country_code='EE'  # even a stale/default tag cannot override the known storefront country
    assert asyncio.run(_evaluate_product(p,AppConfig(),None,resolver,provider,None,True))==([],False)
    p.country_code='FI'
    assert asyncio.run(_evaluate_product(p,AppConfig(execution_country='FI'),None,resolver,provider,None,True))==([],False)


def test_foreign_opportunity_cannot_leak_through_final_alert_path():
    opp=fixtures.opportunities()[0] if hasattr(fixtures,'opportunities') else None
    if opp is None:
        from types import SimpleNamespace
        opp=SimpleNamespace(retail=parse())
    else:opp.retail.country_code='FI'
    notifier=AsyncMock()
    asyncio.run(_maybe_alert(opp,None,AppConfig(),None,notifier,ScanStats()))
    assert not notifier.mock_calls


def test_country_api_scope_includes_only_requested_market(tmp_path):
    db=Database(tmp_path/'state.db');store=InventoryStore(db)
    try:
        cfg=AppConfig(db_path=str(tmp_path/'state.db'),retailers={'ballzy':RetailerConfig(),'beamhill_fi':RetailerConfig(mode='inventory_only')})
        ee=fixtures.retail_products()[1];store.catalog(ee);store.catalog(parse())
        result=collect_inventory(cfg,{'country':['FI']})
        assert {r['country_code'] for r in result['items']}=={'FI'}
        assert result['market_checks_enabled'] is False and result['execution_country']=='EE'
        assert collect_inventory(cfg,{'country':['EE']})['market_checks_enabled'] is True
        assert all(not r['pickup_confirmed'] for r in result['items'])
        with pytest.raises(ValueError):collect_inventory(cfg,{'country':['DE']})
        with pytest.raises(ValueError):collect_inventory(cfg,{'country':['FI'],'retailer':['ballzy']})
    finally:db.close()


def test_legacy_foreign_inventory_without_country_is_tagged_before_confirmation():
    from arb.scanner import _product_from_row
    p=parse();raw=p.model_dump_json()
    import json
    payload=json.loads(raw);payload.pop('country_code')
    row={'retailer':'beamhill_fi','product_json':json.dumps(payload),'sizes_json':json.dumps([s.model_dump() for s in p.sizes]),
         'price':150,'in_stock':1,'currency':'EUR'}
    assert _product_from_row(row).country_code=='FI'


def test_adding_inventory_countries_or_crawl_tunables_does_not_wake_estonia_prices():
    from arb.inventory_schedule import sync_pricing_policy
    db=Database(':memory:')
    try:
        store=InventoryStore(db);ee=fixtures.retail_products()[1];fi=parse()
        store.catalog(ee);store.catalog(fi)
        cfg=AppConfig(retailers={'ballzy':RetailerConfig()})
        sync_pricing_policy(cfg,store)
        db.conn.execute("UPDATE inventory_state SET next_bid_at='2999-01-01'");db.conn.commit()
        cfg.retailers['beamhill_fi']=RetailerConfig(mode='inventory_only')
        cfg.retailers['ballzy'].max_pages+=1
        sync_pricing_policy(cfg,store)
        assert store.state('ballzy',ee.url)['next_bid_at']=='2999-01-01'
        cfg.profit.shipping_to_stockx_eur+=1
        sync_pricing_policy(cfg,store)
        assert store.state('ballzy',ee.url)['next_bid_at']==''
        assert store.state('beamhill_fi',fi.url)['next_bid_at']=='2999-01-01'
    finally:db.close()


def test_regional_inventory_does_not_start_paid_market_workers_or_share_estonia_counters():
    from arb.regions import pricing_retailers
    cfg=AppConfig(retailers={'ballzy':RetailerConfig(),'sportland':RetailerConfig(),
        'sportland_lv':RetailerConfig(mode='inventory_only'),'sportland_lt':RetailerConfig(mode='inventory_only'),
        'beamhill_fi':RetailerConfig(mode='inventory_only')})
    assert pricing_retailers(cfg,list(cfg.retailers))==['ballzy','sportland']


def profile(name,country):
    return OperatorProfile(operator_id=name,country=country,active=True,fees_verified_at=datetime.now(timezone.utc),
        market_data_commercial_permission=True,confirmed_alias_region_id='2',stockx_fees=ProfitConfig(shipping_to_stockx_eur=17),
        alias_fees=AliasConfig(seller_fee_usd=ALIAS_REFERENCE_SELLER_FEE_USD[country]),fx_spread_pct=.02,acquisition_extra_eur=5)


def test_operator_fees_country_and_console_preview_do_not_inherit_estonia_account():
    base=AppConfig(retailers={'ballzy':RetailerConfig(),'beamhill_fi':RetailerConfig(mode='inventory_only')})
    cfg=operator_pricing_config(base,profile('finland','FI'))
    assert cfg.execution_country=='FI' and set(cfg.retailers)=={'beamhill_fi'}
    assert cfg.operator_profile_verified
    assert cfg.alias.seller_fee_usd==10 and cfg.profit.shipping_to_stockx_eur==17
    assert cfg.notifications.method=='console' and base.alias.seller_fee_usd==12
    assert cfg.retailers['beamhill_fi'].extra_cost_eur==5 and cfg.filters.min_profit_eur==15
    p=profile('new','FI');p.market_data_commercial_permission=False
    with pytest.raises(ValueError):operator_pricing_config(base,p)
    p=profile('fx','FI');p.fx_spread_pct=.05
    with pytest.raises(ValueError,match='FX policy'):operator_pricing_config(base,p)
    p=profile('bad','FI');p.stockx_fees.shipping_to_stockx_eur=-1
    with pytest.raises(ValueError):operator_pricing_config(base,p)


def test_claims_protect_shared_stock_and_shared_bid_across_countries(tmp_path):
    db=Database(tmp_path/'state.db');other=Database(tmp_path/'state.db')
    try:
        a=OperatorStore(db);b=OperatorStore(other)
        for p in [profile('lv','LV'),profile('lt','LT'),profile('fi','FI')]:a.put(p)
        kw={'venue':'alias','market_product_id':'same-product','market_size':'10'}
        token=a.claim('lv','ballzy_lv','SKU-123','US10',**kw)
        assert a.claim('lv','ballzy_lv','SKU-123','US10',**kw)==token
        with pytest.raises(ClaimConflict):b.claim('lt','ballzy_lt','SKU-123','US10',**kw)
        with pytest.raises(ClaimConflict):b.claim('fi','beamhill_fi','SKU-123','US10',**kw)
        b.release('lt',token)  # another operator cannot release it
        with pytest.raises(ClaimConflict):b.claim('lt','ballzy_lt','SKU-123','US10',**kw)
        a.release('lv',token);b.claim('lt','ballzy_lt','SKU-123','US10',**kw)
        with pytest.raises(ValueError):a.record_outcome('fi',token,paid=100,payout=130)
        a.record_outcome('lv',token,paid=100,payout=130,extra=5)
        assert a.results('lv')=={'trades':1,'reported_net_profit':25,'verified_trades':0}
        assert a.results('fi')['trades']==0
    finally:db.close();other.close()


def test_expired_soft_claim_renews_without_erasing_outcomes():
    db=Database(':memory:')
    try:
        store=OperatorStore(db);store.put(profile('one','LV'));store.put(profile('two','LV'))
        kw={'venue':'stockx','market_product_id':'variant-id','market_size':'US10'}
        with patch('arb.operators.time.time',return_value=1000):
            token=store.claim('one','ballzy_lv','SKU1','US10',seconds=60,**kw)
        with patch('arb.operators.time.time',return_value=1061):
            second=store.claim('two','ballzy_lv','SKU1','US10',**kw)
        assert token!=second
        assert db.conn.execute('SELECT count(*) FROM operator_claims').fetchone()[0]==2
    finally:db.close()
