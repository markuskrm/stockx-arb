"""Regression coverage for all six GOAT audit findings and the owned lifecycle."""
import asyncio
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from arb import cli, fixtures
from arb.config import AliasConfig, AppConfig, RetailerConfig
from arb.db import Database
from arb.goat.client import PacketBudgetExhausted, PacketProviderCreditsExhausted, PacketClient
from arb.goat.market import GoatMarket, match_goat_hits, parse_fx, packet_snapshot_key
from arb.models import GoatSizeQuote, MarketData, Opportunity
from arb.profit import alias_breakdown, alias_breakeven_price, goat_breakdown, scenarios
from arb.scanner import _build_opportunity, _evaluate_product
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from arb.venues import check_sell_now, watch_changed
from test_goat import FakePacket, _q, _row, _usd_cents_for_eur


@pytest.fixture
def workflow():
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig(retailers={'ballzy': RetailerConfig()})
    cfg.filters.min_profit_eur = 0
    cfg.goat.enabled = True  # deliberately exercise diagnostic quotes
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    variant = db.get_variants(sx.product_id)[0]
    try:
        yield cfg, db, sx, variant
    finally:
        db.close()


def seed_goat(db, sx, offer):
    gp = match_goat_hits('KJ1033', [{'id': 777, 'sku': 'KJ1033', 'slug': 'campus'}])[0]
    db.put_goat_product(sx.product_id, gp)
    db.put_goat_snapshot(packet_snapshot_key(gp.product_id), [_q('8.5', offer)], {})
    return gp


@pytest.mark.parametrize('fresh_offer', [60, 160])
def test_final_size_cost_cannot_promote_unverified_quote(workflow, fresh_offer):
    cfg, db, sx, variant = workflow
    product = fixtures.retail_products()[1]
    product.sizes[0].price = 70
    seed_goat(db, sx, 120)  # negative at parent 110, profitable at size price 70
    extra = variant.model_copy(update={'variant_id': 'not-in-stock', 'size': '12',
                                      'conversions': {'eu': '46', 'us m': '12'}})
    db.put_variants(sx.product_id, [variant, extra])
    data = fixtures.market_data()
    data[sx.product_id][variant.variant_id] = MarketData(variant_id=variant.variant_id, highest_bid=60)
    data[sx.product_id][extra.variant_id] = MarketData(variant_id=extra.variant_id, highest_bid=180)
    fake = FakePacket(offer_eur=fresh_offer)
    found, _ = asyncio.run(_evaluate_product(product, cfg, db, CatalogResolver(None, db, 3),
                                             FixtureProvider(data), None, True,
                                             goat=GoatMarket(fake, db, cfg.goat)))
    assert found == []
    assert fake.price_calls == 0


def test_final_enriched_price_cannot_promote_unverified_quote(workflow):
    cfg, db, sx, variant = workflow
    product = fixtures.retail_products()[1]
    product.price_verified = False
    seed_goat(db, sx, 120)
    fake = FakePacket(offer_eur=60)
    scraper = AsyncMock()
    confirmed = product.model_copy(deep=True, update={'price': 70, 'price_verified': True})
    scraper.enrich.return_value = confirmed
    # Another StockX size admits the product to page confirmation.
    extra = variant.model_copy(update={'variant_id': 'absent', 'size': '12'})
    db.put_variants(sx.product_id, [variant, extra])
    data = fixtures.market_data()
    data[sx.product_id][variant.variant_id] = MarketData(variant_id=variant.variant_id, highest_bid=60)
    data[sx.product_id][extra.variant_id] = MarketData(variant_id=extra.variant_id, highest_bid=180)
    found, _ = asyncio.run(_evaluate_product(product, cfg, db, CatalogResolver(None, db, 3),
                                             FixtureProvider(data), scraper, True,
                                             goat=GoatMarket(fake, db, cfg.goat)))
    assert found == [] and fake.price_calls == 0


@pytest.mark.parametrize('strict,count', [(False, 0), (True, None), (True, 0)])
def test_unverified_goat_cannot_bypass_stockx_liquidity(workflow, strict, count):
    cfg, db, sx, v = workflow
    cfg.filters.strict_liquidity = strict
    gp = seed_goat(db, sx, 160)
    md = MarketData(variant_id=v.variant_id, num_bids=count)
    o = _build_opportunity(fixtures.retail_products()[1], '42', '8.5', sx, v, md, 1,
                           cfg, gp, _q('8.5', 160))
    assert o is None


def test_estonian_usd_fee_and_prepaid_label():
    cfg = AppConfig()
    b = alias_breakdown(90, 50, cfg.alias, cfg.vat, 0.9)
    assert b.transaction_fee == pytest.approx(90 * .095 + 12 * .9)
    assert b.shipping == 0
    assert b.payout == pytest.approx((100 * (1 - .095 - .029) - 12) * .9)
    need = alias_breakeven_price(b.payout, cfg.alias, .9)
    assert need == pytest.approx(90)


def test_missing_fx_never_invents_usd_fee():
    cfg = AppConfig()
    assert goat_breakdown(GoatSizeQuote(size='8.5', highest_offer=160), 110, cfg.alias, cfg.vat) is None
    assert alias_breakeven_price(100, cfg.alias) is None


def test_legacy_explicit_eur_fee_override():
    cfg = AppConfig()
    alias = AliasConfig(seller_fee_eur=5, shipping_eur=7)
    assert alias_breakdown(160, 110, alias, cfg.vat).payout == pytest.approx(160 * .876 - 12)


def test_credit_exhaustion_pauses_all_products_and_survives_restart(workflow):
    cfg, db, sx, v = workflow
    fake = FakePacket(fail=PacketProviderCreditsExhausted('out of credits'))
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        for _ in range(3):
            if goat.active:
                await goat.resolve(sx, [sx.style_id])
    asyncio.run(run())
    assert fake.searches == 1
    assert not goat.active
    assert not GoatMarket(FakePacket(), db, cfg.goat).active


def test_local_credit_exhaustion_does_not_wait_on_throttle(workflow):
    cfg, db, sx, v = workflow
    cfg.goat.daily_credit_budget = 0
    client = PacketClient('test', db, cfg.goat)
    client._throttle = AsyncMock()
    async def run():
        try:
            with pytest.raises(PacketBudgetExhausted):
                await client.alias_prices('campus')
            client._throttle.wait_turn.assert_not_awaited()
        finally:
            await client.close()
    asyncio.run(run())


@pytest.mark.parametrize('stockx_fails', [False, True])
def test_fresh_provider_response_cannot_replace_stockx_exit(workflow, stockx_fails):
    cfg, db, sx, v = workflow
    provider = FixtureProvider(fixtures.market_data())
    if stockx_fails:
        provider = AsyncMock()
        provider.get_market_data.side_effect = RuntimeError('network unavailable')
    fake = FakePacket(offer_eur=160)
    result = asyncio.run(check_sell_now(sx, v, 110, cfg, provider, GoatMarket(fake, db, cfg.goat)))
    assert result.best is None if stockx_fails else result.best[0] == 'StockX'
    assert result.goat_status == 'unverified'
    assert result.goat is None
    assert 'no account-confirmed Sell Now offer' in result.describe()
    assert result.stockx_status == ('unavailable' if stockx_fails else 'available')


def test_goat_failure_is_unknown_not_disappeared(workflow):
    cfg, db, sx, v = workflow
    fake = FakePacket(fail=RuntimeError('network unavailable'))
    result = asyncio.run(check_sell_now(sx, v, 110, cfg, FixtureProvider(fixtures.market_data()), GoatMarket(fake, db, cfg.goat)))
    assert result.goat_status == 'unavailable'
    assert 'could not be checked' in result.describe()
    assert 'No sell-now offer on either venue' not in result.describe()


def test_goat_offer_disappears_while_stockx_stays_unchanged(workflow):
    cfg, db, sx, v = workflow
    fake = FakePacket(offer_eur=160)
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        before = await check_sell_now(sx, v, 110, cfg, FixtureProvider(fixtures.market_data()), goat)
        fake.prices = {'availability': []}
        after = await check_sell_now(sx, v, 110, cfg, FixtureProvider(fixtures.market_data()), goat)
        assert after.goat_status == 'no_offer'
        assert watch_changed(before.state(), after.state(), 10)
        assert fake.price_calls == 2
    asyncio.run(run())


def test_report_rejects_legacy_goat_profit_and_fresh_unverified_quote(workflow, tmp_path, capsys):
    cfg, db, sx, v = workflow
    p = fixtures.retail_products()[1]
    gp = seed_goat(db, sx, 160)
    md = fixtures.market_data()[sx.product_id][v.variant_id]
    sn, la = scenarios(p.landed_cost, md, cfg.profit, cfg.vat)
    o = Opportunity(retail=p, size_label='42', us_size='8.5', stockx=sx,
                    variant=v, market=md, sell_now=sn, list_ask=la, match_confidence=1)
    legacy = o.model_dump(mode='json')
    legacy['goat'] = {'product': gp.model_dump(mode='json'), 'quote': _q('8.5', 160).model_dump(mode='json'),
                      'sell_now': alias_breakdown(160, 110, cfg.alias, cfg.vat, 1).model_dump()}
    cfg.db_path = str(tmp_path / 'report.db')
    stored = Database(cfg.db_file)
    stored.upsert_retail_product(p)
    stored.record_alert(o.key, legacy['goat']['sell_now']['profit'], True, json.dumps(legacy))
    stored.close()
    scraper = AsyncMock()
    scraper.enrich.return_value = p
    fake = FakePacket(offer_eur=160)
    goat = GoatMarket(fake, db, cfg.goat)
    with patch.object(cli, 'load_config', return_value=cfg), patch.object(cli, 'Secrets', return_value=SimpleNamespace(stockx_configured=True)), patch.object(cli, 'StockXClient', return_value=AsyncMock()), patch.object(cli, 'StockXOfficialProvider', return_value=FixtureProvider(fixtures.market_data())), patch.object(cli, '_build_goat', return_value=goat), patch('arb.retailers.create_scraper', return_value=scraper):
        asyncio.run(cli._cmd_report(SimpleNamespace(config=None, no_verify=False, limit=25)))
        text = capsys.readouterr().out
        assert 'LIVE SELL-NOW OPPORTUNITIES: 0' in text
        assert 'no account-confirmed Sell Now offer' in text
        fake.prices = {'availability': []}
        asyncio.run(cli._cmd_report(SimpleNamespace(config=None, no_verify=False, limit=25)))
        assert 'LIVE SELL-NOW OPPORTUNITIES: 0' in capsys.readouterr().out


def test_owned_watch_retracts_legacy_goat_exit_retries_failed_send_and_closes(workflow, tmp_path):
    cfg, db, sx, v = workflow
    cfg.db_path = str(tmp_path / 'watch.db')
    stored = Database(cfg.db_file)
    fixtures.seed_catalog(stored)
    initial = asyncio.run(check_sell_now(sx, v, 110, cfg, FixtureProvider(fixtures.market_data()), GoatMarket(FakePacket(offer_eur=160), stored, cfg.goat)))
    key = 'watch:v2:' + v.variant_id
    legacy = initial.state()
    legacy['goat'] = {'status': 'available', 'price': 160, 'profit': 18, 'payout': 128}
    stored.kv_set(key, json.dumps(legacy))
    stored.close()
    fake, notifier = FakePacket(offer_eur=60), AsyncMock()
    notifier.send.side_effect = [False, True]
    made = []
    def build(cfg, secrets, db):
        g = GoatMarket(fake, db, cfg.goat)
        made.append(g)
        return g
    counter = 0
    class Done(Exception):
        pass
    async def tick(_):
        nonlocal counter
        counter += 1
        if counter >= 2:
            raise Done()
    args = SimpleNamespace(config=None, variant=v.variant_id, product=sx.product_id, label='pair', paid=110, every=1, until=None, move=10, dry_run=False)
    with patch.object(cli, 'load_config', return_value=cfg), patch.object(cli, 'Secrets', return_value=SimpleNamespace(stockx_configured=True)), patch.object(cli, '_build_stockx', side_effect=lambda cfg, s, db: (AsyncMock(), CatalogResolver(None, db, 3), FixtureProvider(fixtures.market_data()))), patch.object(cli, '_build_goat', side_effect=build), patch.object(cli, '_build_notifier', return_value=notifier), patch('arb.cli.asyncio.sleep', side_effect=tick):
        with pytest.raises(Done):
            asyncio.run(cli._cmd_watch(args))
    assert notifier.send.await_count == 2
    assert 'GOAT' in notifier.send.await_args.args[0]
    notifier.close.assert_awaited_once()
    stored = Database(cfg.db_file)
    assert json.loads(stored.kv_get(key))['goat']['profit'] is None
    assert json.loads(stored.kv_get(key))['goat']['status'] == 'unverified'
    stored.close()


def test_completed_goat_sale_uses_goat_fees_and_preserves_old_sales(workflow, tmp_path):
    cfg, db, sx, v = workflow
    cfg.db_path = str(tmp_path / 'sales.db')
    args = SimpleNamespace(config=None, venue='goat', usd_to_eur=.9, bid=90, paid=50,
                           payout=68.04, retailer='ballzy', code='KJ1033', title='pair',
                           size='42', variant=v.variant_id, note='test')
    with patch.object(cli, 'load_config', return_value=cfg):
        assert asyncio.run(cli._cmd_sold(args)) == 0
    stored = Database(cfg.db_file)
    row = stored.sales()[0]
    assert row['venue'] == 'goat'
    assert row['predicted_payout'] == pytest.approx(68.04)
    stored.close()


def test_upgrade_preserves_server_only_legacy_goat_cache(tmp_path):
    path = tmp_path / 'legacy.db'
    c = sqlite3.connect(path)
    c.execute('CREATE TABLE goat_products(cache_key TEXT PRIMARY KEY, found INTEGER, goat_id TEXT, slug TEXT, sku TEXT, resolved_at TEXT)')
    c.execute("INSERT INTO goat_products VALUES ('old',1,'777','campus','KJ1033','2026-10-27')")
    c.commit()
    c.close()
    upgraded = Database(path)
    assert upgraded.conn.execute('SELECT cache_key FROM goat_products_legacy').fetchone()[0] == 'old'
    assert upgraded.get_goat_product('new-stockx-id', 7) is None
    upgraded.close()
    Database(path).close()  # repeated startup is idempotent


@pytest.mark.parametrize('currency,label,expected', [
    ('EUR', 'USD/EUR', .8982), ('EUR', 'EUR/USD', None), ('USD', 'USD/EUR', None)])
def test_live_yahoo_short_symbol_requires_corroborated_direction(currency, label, expected):
    raw = {'chart': {'result': [{'meta': {'symbol': 'EUR=X', 'currency': currency,
             'shortName': label, 'regularMarketPrice': .8982}}]}}
    assert parse_fx(raw, 'USD', 'EUR') == expected
