"""A buy-ready StockX size must compare against the current GOAT book."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from arb import fixtures
from arb.config import AppConfig
from arb.db import Database
from arb.goat.market import GoatMarket
from arb.models import MarketData, RetailSize
from arb.notify import format_opportunity
from arb.scanner import _evaluate_product
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket
from test_goat import _row, _usd_cents_for_eur


@pytest.mark.parametrize('outcome', ['bid', 'empty', 'error'])
def test_stockx_buy_compares_old_empty_goat_book(outcome):
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    product = fixtures.retail_products()[1]
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    data = fixtures.market_data()
    data[sx.product_id][v.variant_id] = MarketData(variant_id=v.variant_id, highest_bid=200)
    fake = LiveAliasPacket()
    fake.prices = {'availability': [_row(8.5, None)]}
    goat = GoatMarket(fake, db, cfg.goat)

    async def run():
        gp = await goat.resolve(sx, [product.style_code])
        await goat.quotes(gp, 0)
        at = (datetime.now(timezone.utc)-timedelta(minutes=20)).isoformat()
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', (at,))
        db.conn.commit()
        if outcome == 'bid':
            fake.prices = {'availability': [_row(8.5, _usd_cents_for_eur(250))]}
        elif outcome == 'error':
            fake.fail = RuntimeError('source unavailable')
        found, _ = await _evaluate_product(product, cfg, db, CatalogResolver(None, db, 3),
            FixtureProvider(data), None, True, goat=goat)
        assert len(found) == 1 and found[0].sell_now.profit > 0
        assert fake.price_calls == 2
        text = format_opportunity(found[0], 'new', cfg)
        if outcome == 'bid':
            assert found[0].goat_sell_now.profit > found[0].sell_now.profit
            assert 'Suurim kasum: GOAT' in text and 'Müü GOAT:' in text
        else:
            assert found[0].goat_sell_now is None and 'Müü GOAT:' not in text
        assert 'Müü StockX:' in text
    try:
        asyncio.run(run())
    finally:
        db.close()


@pytest.mark.parametrize('stock,bid', [(True, 95), (None, 200), (False, 200)])
def test_comparison_does_not_refresh_for_losing_or_unconfirmed_sizes(stock, bid):
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    product = fixtures.retail_products()[1]
    product.sizes[0].in_stock = stock
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    data = fixtures.market_data()
    data[sx.product_id][v.variant_id] = MarketData(variant_id=v.variant_id, highest_bid=bid)
    fake = LiveAliasPacket()
    fake.prices = {'availability': [_row(8.5, None)]}
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        gp = await goat.resolve(sx, [product.style_code])
        await goat.quotes(gp, 0)
        at = (datetime.now(timezone.utc)-timedelta(minutes=20)).isoformat()
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', (at,))
        db.conn.commit()
        await _evaluate_product(product, cfg, db, CatalogResolver(None, db, 3),
            FixtureProvider(data), None, True, goat=goat)
        assert fake.price_calls == 1
    try:
        asyncio.run(run())
    finally:
        db.close()


def test_one_comparison_rebuilds_earlier_sizes_and_is_shared_between_shops():
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    product = fixtures.retail_products()[1]
    product.sizes.append(RetailSize(label='43', us_size='9.5', in_stock=True))
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    other = v.model_copy(update={'variant_id': 'campus-9.5', 'size': '9.5',
                                'conversions': {'eu': '43', 'us m': '9.5'}})
    db.put_variants(sx.product_id, [v, other])
    data = fixtures.market_data()
    data[sx.product_id][other.variant_id] = MarketData(variant_id=other.variant_id, highest_bid=200)
    fake = LiveAliasPacket()
    fake.prices = {'availability': [_row(8.5, None), _row(9.5, None)]}
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        gp = await goat.resolve(sx, [product.style_code])
        await goat.quotes(gp, 0)
        at = (datetime.now(timezone.utc)-timedelta(minutes=20)).isoformat()
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', (at,))
        db.conn.commit()
        fake.prices = {'availability': [_row(8.5, _usd_cents_for_eur(250)), _row(9.5, None)]}
        resolver, provider = CatalogResolver(None, db, 3), FixtureProvider(data)
        for p in (product, product.model_copy(update={'retailer': 'sportland'})):
            found, _ = await _evaluate_product(p, cfg, db, resolver, provider, None, True,
                                               goat=GoatMarket(fake, db, cfg.goat))
            by_size = {o.us_size: o for o in found}
            assert set(by_size) == {'8.5', '9.5'}
            assert by_size['8.5'].goat_sell_now.profit > 0
            assert by_size['9.5'].sell_now.profit > 0
        assert fake.price_calls == 2  # initial seed + one shared comparison
    try:
        asyncio.run(run())
    finally:
        db.close()
