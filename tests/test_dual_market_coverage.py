"""Every eligible product reaches both venues, including independent GOAT-only exits."""
import asyncio
from unittest.mock import AsyncMock, patch
from types import SimpleNamespace

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.dashboard import collect_stats
from arb.db import Database
from arb.goat.market import GoatMarket, quote_for_retail_size
from arb.models import GoatProduct, GoatSizeQuote, MarketData, Opportunity, RetailSize
from arb.notify import format_opportunity
from arb.retail import valid_price
from arb.scanner import _evaluate_product, _maybe_alert, run_scan, ScanStats
from arb.stockx.catalog import CatalogResolver
from arb.stockx.client import BudgetExhausted
from arb.stockx.market import FixtureProvider
from arb.venues import check_goat_only
from test_alias_sell_now import LiveAliasPacket


@pytest.fixture
def pipeline():
    cfg = AppConfig(retailers={'ballzy': RetailerConfig()})
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    try:
        yield cfg, db, CatalogResolver(None, db, 3)
    finally:
        db.close()


@pytest.mark.parametrize('mode', ['very_low_bid', 'no_bids', 'stockx_budget', 'stockx_batch_cap', 'missing_rows'])
def test_stockx_outcome_does_not_filter_goat_coverage(pipeline, mode):
    cfg, db, resolver = pipeline
    p = fixtures.retail_products()[1].model_copy(deep=True)
    provider = AsyncMock()
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    provider.get_market_data.return_value = {} if mode == 'missing_rows' else {
        v.variant_id: MarketData(variant_id=v.variant_id,
            highest_bid=1 if mode == 'very_low_bid' else None)}
    if mode == 'stockx_budget':
        provider.get_market_data.side_effect = BudgetExhausted('daily budget spent')
    fake = LiveAliasPacket()
    async def run():
        opps, _ = await _evaluate_product(p, cfg, db, resolver, provider, None,
            mode != 'stockx_batch_cap', goat=GoatMarket(fake, db, cfg.goat))
        assert len(opps) == 1 and opps[0].goat_sell_now.profit > 0
        text = format_opportunity(opps[0], 'new', cfg)
        assert 'Müü GOAT:' in text and 'Müü StockX:' not in text
    asyncio.run(run())
    assert fake.searches == fake.price_calls == 1
    if mode == 'stockx_batch_cap':
        provider.get_market_data.assert_not_awaited()


@pytest.mark.parametrize('catalog', ['not_listed', 'budget_spent', 'no_variants'])
def test_goat_only_catalog_candidate_delivers_deduplicates_and_rechecks(pipeline, catalog, tmp_path):
    cfg, db, real_resolver = pipeline
    product = fixtures.retail_products()[1].model_copy(deep=True)
    resolver, provider = AsyncMock(), AsyncMock()
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    resolver.resolve.return_value = (sx, 1) if catalog == 'no_variants' else (None, 0)
    resolver.variants.return_value = []
    if catalog == 'budget_spent':
        resolver.resolve.side_effect = BudgetExhausted('StockX budget spent')
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)
    notifier = AsyncMock()
    notifier.send.return_value = True
    async def run():
        [opp], _ = await _evaluate_product(product, cfg, db, resolver, provider, None, True, goat=goat)
        assert opp.stockx is None and opp.variant is None and opp.market is None
        assert opp.goat_sell_now.profit > 0
        assert 'goat:777' in opp.key
        text = format_opportunity(opp, 'new', cfg)
        assert 'Müü GOAT:' in text and 'Müü StockX:' not in text
        stats = ScanStats()
        await _maybe_alert(opp, AsyncMock(), cfg, db, notifier, stats)
        await _maybe_alert(opp, AsyncMock(), cfg, db, notifier, stats)
        assert stats.alerts_sent == 1 and notifier.send.await_count == 1
        restored = Opportunity.model_validate_json(opp.model_dump_json())
        checked = await check_goat_only(restored.goat.product, product.sizes[0],
                                       product.landed_cost, cfg, goat)
        assert checked.goat_status == 'available' and checked.best[0] == 'GOAT'
        return opp
    opp = asyncio.run(run())
    provider.get_market_data.assert_not_awaited()
    dashboard_cfg = cfg.model_copy(update={'db_path': str(tmp_path / 'dashboard.db')})
    saved = Database(dashboard_cfg.db_file)
    saved.record_alert(opp.key, opp.goat_sell_now.profit, True, opp.model_dump_json())
    saved.close()
    row = collect_stats(dashboard_cfg)['opportunities'][0]
    assert row['goat_status'] == 'available' and row['stockx_url'] is None


def test_goat_only_catalog_never_guesses_an_eu_to_us_conversion(pipeline):
    cfg, db, _ = pipeline
    p = fixtures.retail_products()[1].model_copy(deep=True)
    p.sizes = [RetailSize(label='42', system='EU', in_stock=True)]
    resolver = AsyncMock()
    resolver.resolve.return_value = (None, 0)
    fake = LiveAliasPacket()
    result, _ = asyncio.run(_evaluate_product(p, cfg, db, resolver, AsyncMock(), None,
        True, goat=GoatMarket(fake, db, cfg.goat)))
    assert result == [] and fake.price_calls == 1
    assert db.list_reviews()[0]['reason'] == 'goat_size_not_confirmed'


def test_stockx_batch_rotation_does_not_starve_the_same_products(pipeline):
    cfg, db, _ = pipeline
    cfg.stockx.market_calls_per_scan = 1
    products = [fixtures.retail_products()[0].model_copy(deep=True) for _ in range(3)]
    for i, p in enumerate(products):
        p.url += f'?item={i}'
    scraper, notifier = AsyncMock(), AsyncMock()
    scraper.scan.return_value = products
    attempts = []
    async def evaluate(product, *args, **kwargs):
        if kwargs['allow_market_call']:
            attempts.append(product.url)
        return [], True
    async def run():
        for _ in range(3):
            with patch('arb.scanner._evaluate_product', side_effect=evaluate):
                await run_scan('ballzy', cfg, db, AsyncMock(), AsyncMock(), notifier, scraper=scraper)
    asyncio.run(run())
    assert len(attempts) == 3 and len(set(attempts)) == 3


def test_goat_only_womens_sizes_do_not_use_a_mens_conversion():
    gp = GoatProduct(product_id='w', gender='women')
    quotes = [GoatSizeQuote(size='9')]
    assert quote_for_retail_size(RetailSize(label='9M', system='US'), quotes, gp) is None
    assert quote_for_retail_size(RetailSize(label='9W', system='US'), quotes, gp) is quotes[0]


def test_purchase_price_does_not_exclude_expensive_products_by_default():
    cfg = AppConfig()
    p = fixtures.retail_products()[0].model_copy(update={'price': 1500})
    assert valid_price(p, cfg)
    cfg.filters.max_retail_price_eur = 500
    assert not valid_price(p, cfg)


def test_live_report_supports_a_goat_only_stored_alert(pipeline, tmp_path, capsys):
    from arb import cli
    cfg, db, _ = pipeline
    p = fixtures.retail_products()[1].model_copy(deep=True)
    resolver = AsyncMock()
    resolver.resolve.return_value = (None, 0)
    goat = GoatMarket(LiveAliasPacket(), db, cfg.goat)
    [opp], _ = asyncio.run(_evaluate_product(p, cfg, db, resolver, AsyncMock(), None, True, goat=goat))
    cfg.db_path = str(tmp_path / 'report.db')
    stored = Database(cfg.db_file)
    stored.upsert_retail_product(p)
    stored.record_alert(opp.key, opp.goat_sell_now.profit, True, opp.model_dump_json())
    stored.close()
    scraper = AsyncMock()
    scraper.enrich.return_value = p
    provider = AsyncMock()
    with patch.object(cli, 'load_config', return_value=cfg), \
         patch.object(cli, 'Secrets', return_value=SimpleNamespace(stockx_configured=True)), \
         patch.object(cli, 'StockXClient', return_value=AsyncMock()), \
         patch.object(cli, 'StockXOfficialProvider', return_value=provider), \
         patch.object(cli, '_build_goat', return_value=goat), \
         patch('arb.retailers.create_scraper', return_value=scraper):
        asyncio.run(cli._cmd_report(SimpleNamespace(config=None, no_verify=False, limit=25)))
    assert 'LIVE SELL-NOW OPPORTUNITIES: 1' in capsys.readouterr().out
    provider.get_market_data.assert_not_awaited()
