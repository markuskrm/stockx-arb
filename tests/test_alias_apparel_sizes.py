import asyncio
import copy
from unittest.mock import AsyncMock

import pytest

from arb.config import AppConfig
from arb.db import Database
from arb.goat.market import GoatMarket, quote_for_retail_size, quote_for_variant
from arb.goat.sizes import declared_sizes
from arb.models import GoatProduct, GoatSizeQuote, Product, RetailSize, StockXVariant
from arb.notify import format_opportunity
from arb.scanner import _evaluate_goat_only
from test_alias_sell_now import LiveAliasPacket
from test_goat import _row, _usd_cents_for_eur


def setup():
    gp = GoatProduct(product_id='123',slug='tech-fleece-hv0959-010',sku='HV0959 010',gender='men')
    retail = Product(retailer='ballzy',name='Tech Fleece',style_code='HV0959-010',
        url='https://ballzy.eu/en/product/tech-fleece',price=50,price_verified=True,
        sizes=[RetailSize(label='L',system='letter',in_stock=True)])
    metadata={'product': {'id':gp.slug,'sku':gp.sku,'product_category':'clothing',
        'size_options':[{'name':'m','value':104},{'name':'l','value':105},{'name':'xxl','value':107}]}}
    return gp,retail,metadata


def test_alias_numeric_ids_are_not_sizes_without_exact_metadata():
    gp,p,raw=setup();q=GoatSizeQuote(size='105')
    assert quote_for_retail_size(p.sizes[0],[q],gp) is None
    mapped=gp.model_copy(update=declared_sizes(raw,gp,p))
    assert quote_for_retail_size(p.sizes[0],[q],mapped) is q
    assert quote_for_retail_size(p.sizes[0],[GoatSizeQuote(size='104')],mapped) is None
    assert quote_for_variant(StockXVariant(product_id='a',variant_id='b',size='Large'),[q],
                             'women',mapped.size_map) is q
    assert '/apparel/' in mapped.url


@pytest.mark.parametrize('failure',['sku','slug','duplicate_id','duplicate_label','category'])
def test_metadata_identity_and_ambiguity_fail_closed(failure):
    gp,p,raw=setup()
    if failure=='sku':raw['product']['sku']='WRONG-001'
    elif failure=='slug':raw['product']['id']='other'
    elif failure=='category':raw['product']['product_category']='sneakers'
    elif failure=='duplicate_id':raw['product']['size_options'].append({'name':'xs','value':105})
    else:raw['product']['size_options'].append({'name':'large','value':110})
    with pytest.raises(ValueError):declared_sizes(raw,gp,p)


def test_bag_one_size_requires_its_explicit_provider_identifier():
    gp,p,raw=setup();p.sizes=[RetailSize(label='1SIZE',system='letter',in_stock=True)]
    raw['product'].update(product_category='bags',size_options=[{'name':'one size','value':200}])
    mapped=gp.model_copy(update=declared_sizes(raw,gp,p));q=GoatSizeQuote(size='200')
    assert quote_for_retail_size(p.sizes[0],[q],mapped) is q
    assert quote_for_retail_size(p.sizes[0],[GoatSizeQuote(size='105')],mapped) is None
    assert '/sneakers/' not in mapped.url
    misc=RetailSize(label='MISC',system='US',in_stock=True)
    assert quote_for_retail_size(misc,[q],mapped) is q
    assert quote_for_variant(StockXVariant(product_id='a',variant_id='b'),[q],None,mapped.size_map) is q
    # MISC is not globally treated as one-size clothing or footwear.
    with pytest.raises(ValueError):declared_sizes(setup()[2],setup()[0],p.model_copy(update={'sizes':[misc]}))
    assert quote_for_retail_size(misc,[q],gp) is None


def test_numeric_garment_labels_use_metadata_not_footwear_gender_conversion():
    from arb.goat.sizes import label_key
    gp,p,raw=setup();p.sizes=[RetailSize(label='32',system='letter',in_stock=True)]
    raw['product']['size_options']=[{'name':'32','value':117}]
    mapped=gp.model_copy(update=declared_sizes(raw,gp,p));q=GoatSizeQuote(size='117')
    assert label_key('42') is None  # Ordinary EU shoes must not request apparel metadata.
    assert quote_for_retail_size(p.sizes[0],[q],mapped) is q
    assert quote_for_variant(StockXVariant(product_id='a',variant_id='b',size='32'),[q],
                             'women',mapped.size_map) is q
    assert quote_for_retail_size(RetailSize(label='34',system='letter'),[q],mapped) is None


def test_metadata_expiry_does_not_extend_on_read_and_refreshes_only_when_due():
    from datetime import datetime,timedelta,timezone
    import json
    async def run():
        gp,p,raw=setup();db=Database(':memory:');cfg=AppConfig();client=LiveAliasPacket()
        client.alias_product=AsyncMock(return_value=raw);market=GoatMarket(client,db,cfg.goat)
        try:
            await market.prepare_product(gp,p);key='alias:size-options:'+gp.slug
            first=db.kv_get(key);await market.prepare_product(gp,p)
            assert db.kv_get(key)==first and client.alias_product.await_count==1
            expired=json.loads(first);expired['expires_at']=(datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
            db.kv_set(key,json.dumps(expired));await market.prepare_product(gp,p)
            assert client.alias_product.await_count==2
        finally:db.close()
    asyncio.run(run())


@pytest.mark.parametrize('status',[0,403,500])
def test_size_metadata_failure_does_not_pause_unrelated_live_prices(status):
    from arb.goat.client import PacketError
    async def run():
        gp,p,raw=setup();db=Database(':memory:');cfg=AppConfig();client=LiveAliasPacket()
        client.alias_product=AsyncMock(side_effect=PacketError(status,'metadata unavailable','/v1/alias/product'))
        market=GoatMarket(client,db,cfg.goat)
        try:
            assert await market.prepare_product(gp,p) is None
            assert market.active and market.disabled_reason is None
            # A previously resolved numeric product remains eligible for pricing.
            numeric=GoatProduct(product_id='shoe',slug='shoe-kj1033',sku='KJ1033')
            quotes,live=await market.quotes(numeric,0)
            assert live and quotes and client.price_calls==1
            calls=client.alias_product.await_count
            assert await market.prepare_product(gp,p) is None
            assert client.alias_product.await_count==calls
        finally:db.close()
    asyncio.run(run())


def test_metadata_is_shared_cached_and_invalid_results_stay_unknown():
    async def run():
        gp,p,raw=setup();db=Database(':memory:');cfg=AppConfig();cfg.goat.enabled=True
        client=LiveAliasPacket();client.alias_product=AsyncMock(return_value=raw)
        first,second=GoatMarket(client,db,cfg.goat),GoatMarket(client,db,cfg.goat)
        try:
            a,b=await asyncio.gather(first.prepare_product(gp,p),second.prepare_product(gp,p))
            assert a.size_map==b.size_map and client.alias_product.await_count==1
            # Cache is per actual SKU/slug, never borrowed by another product.
            wrong=p.model_copy(update={'style_code':'OTHER-001'})
            assert await first.prepare_product(gp,wrong) is None
            count=client.alias_product.await_count
            assert await second.prepare_product(gp,wrong) is None
            assert client.alias_product.await_count==count
        finally:db.close()
    asyncio.run(run())


def test_only_the_actual_stocked_apparel_size_can_produce_a_live_alert():
    async def run():
        gp,p,raw=setup();db=Database(':memory:');cfg=AppConfig();cfg.goat.enabled=True;cfg.filters.min_profit_eur=0
        client=LiveAliasPacket();client.alias_product=AsyncMock(return_value=raw)
        client.alias_search=AsyncMock(return_value=[{'product_template_id':gp.product_id,
            'slug':gp.slug,'sku':gp.sku,'gender':['men']}])
        client.prices={'availability':[_row(104,_usd_cents_for_eur(160)),_row(105,None)]}
        market=GoatMarket(client,db,cfg.goat)
        try:
            assert await _evaluate_goat_only(p,[p.style_code],cfg,db,None,market)==[]
            p.sizes=[RetailSize(label='M',system='letter',in_stock=True)]
            found=await _evaluate_goat_only(p,[p.style_code],cfg,db,None,market)
            assert len(found)==1 and found[0].size_label=='M' and found[0].us_size=='M'
            message=format_opportunity(found[0],'new',cfg)
            assert 'US 104' not in message and '/apparel/' in message and 'Müü GOAT:' in message
            assert client.alias_product.await_count==1
        finally:db.close()
    asyncio.run(run())


def test_owned_position_checks_preserve_exact_apparel_route():
    from arb.models import StockXProduct,MarketData
    from arb.venues import check_sell_now,check_goat_only
    async def run():
        gp,p,raw=setup();db=Database(':memory:');cfg=AppConfig();cfg.goat.enabled=True
        client=LiveAliasPacket();client.alias_product=AsyncMock(return_value=raw)
        client.alias_search=AsyncMock(return_value=[{'product_template_id':gp.product_id,
            'slug':gp.slug,'sku':gp.sku,'gender':['men']}])
        client.prices={'availability':[_row(104,_usd_cents_for_eur(160))]}
        market=GoatMarket(client,db,cfg.goat)
        sx=StockXProduct(product_id='sx',style_id=p.style_code,product_type='apparel',retail_price=200)
        variant=StockXVariant(product_id='sx',variant_id='m',size='M')
        try:
            result=await check_sell_now(sx,variant,50,cfg,None,market,markets={'m':MarketData(variant_id='m')})
            assert result.goat_status=='available' and result.goat.profit>0
            result=await check_goat_only(gp,RetailSize(label='M',system='letter'),50,cfg,market)
            assert result.goat_status=='available' and result.goat.profit>0
            assert client.alias_product.await_count==1
        finally:db.close()
    asyncio.run(run())


def test_misc_backpack_can_alert_only_as_declared_one_size():
    async def run():
        gp,p,raw=setup();db=Database(':memory:');cfg=AppConfig();cfg.goat.enabled=True;cfg.filters.min_profit_eur=0
        p.price=30;p.sizes=[RetailSize(label='MISC',system='US',in_stock=True)]
        raw['product'].update(product_category='bags',size_options=[{'name':'one size','value':200}])
        client=LiveAliasPacket();client.alias_product=AsyncMock(return_value=raw)
        client.alias_search=AsyncMock(return_value=[{'product_template_id':gp.product_id,'slug':gp.slug,'sku':gp.sku}])
        client.prices={'availability':[_row(200,_usd_cents_for_eur(80))]}
        try:
            found=await _evaluate_goat_only(p,[p.style_code],cfg,db,None,GoatMarket(client,db,cfg.goat))
            assert len(found)==1
            message=format_opportunity(found[0],'new',cfg)
            assert 'ONE SIZE' in message and 'MISC' not in message and 'US 200' not in message
        finally:db.close()
    asyncio.run(run())
