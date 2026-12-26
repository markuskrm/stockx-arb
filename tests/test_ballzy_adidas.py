import asyncio
import json
from contextlib import closing
from unittest.mock import AsyncMock

import pytest

from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.goat.market import quote_for_retail_size
from arb.inventory import recheck_ballzy_adidas
from arb.inventory_store import InventoryStore
from arb.models import Product, RetailSize, StockXVariant, StockXProduct, MarketData
from arb.retailers.ballzy import BallzyScraper
from arb.scanner import _match_retail_size, _evaluate_product, _maybe_alert, ScanStats
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider


def samba():
    return Product(retailer='ballzy', name='Samba OG', brand='adidas Originals',
                   style_code='JS3831', price=59, url='https://ballzy.eu/en/product/samba-og-js3831')


def chart(us='11.5', eu='46', uk='11'):
    return StockXVariant(product_id='samba', variant_id='v'+us, size=us,
                         conversions={'eu':'EU '+eu, 'uk':'UK '+uk})


def parse(p, label='46', suffix='11'):
    row = dict(attributes=[dict(code='size', label=label)],
               product=dict(sku='JS3831_'+suffix+'_CNF', stock_status='IN_STOCK'))
    return BallzyScraper._parse_variant_sizes(json.dumps(dict(variants=[row]),separators=(',',':')),
                                             p.style_code, p)[0]


def test_uk_suffix_requires_both_chart_columns_and_never_prices_as_us():
    size = parse(samba())
    assert size.uk_size == '11' and size.us_size is None
    wrong = chart('11','45 1/3','10.5')
    assert _match_retail_size(size,[wrong,chart()]) == (chart(),1)
    for variants in [[], [wrong], [chart(uk='10')], [chart(eu='45')], [chart(),chart()],
                     [chart().model_copy(update={'conversions':{'eu':'46'}})]]:
        assert _match_retail_size(size, variants) == (None,0)
    assert quote_for_retail_size(size, [], None) is None
    half = parse(samba(),'46.5','11.5')
    assert _match_retail_size(half,[chart('12','46 2/3','11.5')])[1] == 1
    assert _match_retail_size(half,[chart('12','46 1/3','11.5')])[1] == 0
    nike = parse(samba().model_copy(update={'brand':'Nike'}))
    assert nike.us_size == '11' and nike.uk_size is None


def test_legacy_rows_rechecked_once_without_inventing_stock(monkeypatch):
    p = samba()
    p.sizes = [RetailSize(label='46',us_size='11')]
    with closing(Database(':memory:')) as db:
        store = InventoryStore(db)
        store.catalog(p)
        store.detail(p,3600)
        assert store.product('ballzy',p.url).sizes[0].us_size == '11'
        # A pre-upgrade row contains no UK field at all.
        with db.conn:
            db.conn.execute('UPDATE retail_products SET sizes_json=?',
                            (json.dumps([p.sizes[0].model_dump(exclude={'uk_size'})]),))
        db.put_resolution('JS3831',StockXProduct(product_id='samba',style_id='JS3831',title='Samba OG'),1)
        item = store.product('ballzy',p.url)
        assert item.sizes == [parse(p)]
        monkeypatch.setattr('arb.inventory.near_profit',lambda *args: True)
        cfg = AppConfig(retailers={'ballzy':RetailerConfig()})
        before = store.state('ballzy',p.url)['stock_checked_at']
        recheck_ballzy_adidas(cfg,store)
        assert store.state('ballzy',p.url)['stock_checked_at'] == before
        assert store.due_stock('ballzy',1)[0]['url'] == p.url
        store.detail(item,3600)
        recheck_ballzy_adidas(cfg,store)
        assert not store.due_stock('ballzy',1)
        assert store.product('ballzy',p.url).sizes == [parse(p)]


@pytest.mark.parametrize('alias', [False, True])
def test_samba_only_alerts_once_for_the_verified_us_variant(alias):
    from arb.goat.market import GoatMarket
    from test_alias_sell_now import LiveAliasPacket

    async def run(db):
        cfg = AppConfig(retailers={'ballzy':RetailerConfig()})
        cfg.filters.min_profit_eur = 0
        cfg.goat.enabled = alias
        packet = LiveAliasPacket(size=11.5, offer_eur=100)
        packet.alias_search = AsyncMock(return_value=[dict(product_template_id=777, sku='JS3831',
            slug='samba-js3831', name='adidas Samba OG', single_gender='men')])
        goat = GoatMarket(packet,db,cfg.goat) if alias else None
        p = samba()
        p.sizes, p.price_verified = [parse(p)], True
        db.put_resolution('JS3831',StockXProduct(product_id='samba',style_id='JS3831',
            title='adidas Samba OG',brand='adidas',retail_price=120),1)
        db.put_variants('samba',[chart('11','45 1/3','10.5'),chart()])
        bids = {'v11':MarketData(variant_id='v11',highest_bid=300),
                'v11.5':MarketData(variant_id='v11.5',highest_bid=4 if alias else 100)}
        opps,_ = await _evaluate_product(p,cfg,db,CatalogResolver(None,db,3),
                                          FixtureProvider({'samba':bids}),None,True,goat=goat)
        [opp] = opps
        assert opp.us_size == '11.5' and opp.market.highest_bid == (4 if alias else 100)
        if alias:
            assert opp.goat_sell_now.profit > 0 and opp.sell_now.profit < 0
        notifier = AsyncMock()
        notifier.send.return_value = True
        for _ in range(2):
            await _maybe_alert(opp,None,cfg,db,notifier,ScanStats(False))
        notifier.send.assert_awaited_once()
        assert 'EU 46 / US 11.5' in notifier.send.call_args.args[0]
    with closing(Database(':memory:')) as db:
        asyncio.run(run(db))
