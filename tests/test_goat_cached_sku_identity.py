"""A grouped StockX listing cannot substitute another SKU's GOAT sell route."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from arb.config import AppConfig
from arb.db import Database
from arb.goat.market import GoatMarket
from arb.models import GoatProduct, StockXProduct
from arb.scanner import _goat_offers


RETAIL = 'DH2920-111'
OTHER = 'FV5951-111'


def setup_market():
    db = Database(':memory:')
    cfg = AppConfig(); cfg.goat.enabled = True
    sx = StockXProduct(product_id='grouped', style_id=RETAIL+'/'+OTHER,
                       title='Nike Air Force 1 Low LE Triple White (GS)')
    hit = {'sku': RETAIL.replace('-', ' '), 'slug': 'air-force-one-dh2920-111',
           'product_template_id': '123', 'name': 'Nike Air Force 1 LE GS'}
    client = SimpleNamespace(alias_search=AsyncMock(return_value=[hit]))
    return db, cfg, sx, client, GoatMarket(client, db, cfg.goat)


def test_other_sku_in_shared_stockx_cache_is_resolved_against_actual_retail_code():
    db, cfg, sx, client, market = setup_market()
    try:
        db.put_goat_product(sx.product_id, GoatProduct(product_id='other', sku=OTHER,
                            slug='other-sku', name='Nike Air Force 1 LE GS'))
        result = asyncio.run(market.resolve(sx, [RETAIL]))
        assert result.sku == RETAIL.replace('-', ' ')
        client.alias_search.assert_awaited_once_with(RETAIL.replace('-', ' '))
    finally:
        db.close()


def test_canonical_sku_cache_takes_priority_over_grouped_stockx_mapping():
    db, cfg, sx, client, market = setup_market()
    try:
        db.put_goat_product(sx.product_id, GoatProduct(product_id='other', sku=OTHER, slug='other-sku'))
        actual = GoatProduct(product_id='actual', sku=RETAIL, slug='actual-sku')
        db.put_goat_product('sku:'+RETAIL, actual)
        assert asyncio.run(market.resolve(sx, [RETAIL])) == actual
        client.alias_search.assert_not_awaited()
    finally:
        db.close()


def test_negative_result_for_grouped_listing_does_not_hide_another_sku():
    db, cfg, sx, client, market = setup_market()
    try:
        db.put_goat_product(sx.product_id, None)
        assert asyncio.run(market.resolve(sx, [RETAIL])).sku == RETAIL.replace('-', ' ')
        client.alias_search.assert_awaited_once()
    finally:
        db.close()


def test_missing_actual_sku_never_falls_back_to_other_stockx_alias():
    db, cfg, sx, client, market = setup_market()
    try:
        wrong = {'sku': OTHER.replace('-', ' '), 'slug': 'other-sku',
                 'product_template_id': '456', 'name': 'Nike Air Force 1 LE GS'}
        client.alias_search.return_value = [wrong]
        assert asyncio.run(market.resolve(sx, [RETAIL])) is None
        client.alias_search.assert_awaited_once_with(RETAIL.replace('-', ' '))
    finally:
        db.close()


def test_combined_market_path_rejects_wrong_sku_before_reading_goat_bids():
    db, cfg, sx, client, market = setup_market()
    try:
        fake = SimpleNamespace(active=True, last_error=None,
            resolve=AsyncMock(return_value=GoatProduct(product_id='other', sku=OTHER, slug='other-sku')),
            quotes=AsyncMock())
        assert asyncio.run(_goat_offers(fake, sx, [], {}, [RETAIL], 0, cfg)) == (None, {}, False)
        fake.quotes.assert_not_awaited()
    finally:
        db.close()
