"""Packet support's seller-region-2 / Sell Now contract, including incident regressions."""
import asyncio
import copy
import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import AsyncMock

import httpx
import pytest

from arb import fixtures
from arb.config import AppConfig, GoatConfig
from arb.dashboard import collect_stats
from arb.db import Database
from arb.goat.client import AliasPrices, PacketClient, PacketResponseError
from arb.goat.market import (GoatMarket, match_goat_hits, packet_snapshot_key,
                             parse_alias_prices, parse_alias_sell_now)
from arb.models import GoatQuote, GoatSizeQuote, MarketData
from arb.notify import format_opportunity
from arb.profit import goat_breakdown
from arb.scanner import (ScanStats, _build_opportunity, _evaluate_product,
                         _goat_refresh_estimate, _maybe_alert)
from arb.stockx.client import StockXAPIError
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from arb.venues import check_sell_now, watch_changed
from test_goat import FakePacket, RATE, _row
from test_packet_contract import SLUG, VALID


def packet_body(raw=None, slug=SLUG, age=0):
    at = datetime.now(timezone.utc) - timedelta(minutes=age)
    return AliasPrices(copy.deepcopy(raw or VALID), slug, at, at)


class LiveAliasPacket(FakePacket):
    """Same transport contract as PacketClient, separate from legacy test data."""
    async def alias_prices(self, slug):
        raw = await super().alias_prices(slug)
        raw = copy.deepcopy(raw)
        for row in raw['availability']:
            row['variant'].update(id=slug, region_id='2')
        return packet_body(raw, slug)


def test_support_screenshot_reads_eleven_dollars_not_sell_fast_or_global_lowest():
    slug = 'air-jordan-11-retro-canyon-purple-io8961-553'
    raw = {'availability': [{'variant': {'id': slug, 'size': 4.5, 'region_id': '2',
        'product_condition': 'PRODUCT_CONDITION_NEW',
        'packaging_condition': 'PACKAGING_CONDITION_GOOD_CONDITION'},
        'highest_offer_cents': '1100', 'high_demand_price_cents_v2': '18800',
        'high_demand_price_cents': '33600', 'last_sold_price_cents': '99900'}]}
    [quote] = parse_alias_sell_now(packet_body(raw, slug), 1, 0)
    assert quote.offer_usd == 11 and quote.execution_verified
    assert quote.country_code == 'EE' and quote.alias_region_id == '2'
    raw['availability'][0].pop('highest_offer_cents')
    assert parse_alias_sell_now(packet_body(raw, slug), 1, 0) == []


def test_live_eu_bid_has_provenance_and_survives_safe_roundtrip():
    [q] = parse_alias_sell_now(packet_body(), .9, .02)
    assert q.execution_verified and q.validated_sell_now_source
    assert q.offer_usd == 108 and q.highest_offer == pytest.approx(95.26)
    assert GoatSizeQuote.model_validate_json(q.model_dump_json()).execution_verified
    [legacy] = parse_alias_prices(VALID, .9, .02)
    assert not legacy.execution_verified
    cfg = AppConfig()
    assert goat_breakdown(q, 1, cfg.alias, cfg.vat) is not None
    assert goat_breakdown(legacy, 1, cfg.alias, cfg.vat) is None


@pytest.mark.parametrize('field,value', [('source', 'packet_alias_prices'), ('country_code', 'US'),
    ('alias_region_id', '1'), ('product_condition', None), ('packaging_condition', None),
    ('price_field', 'high_demand_price_cents_v2'), ('response_date', None),
    ('highest_offer', 999), ('usd_to_eur', float('nan'))])
def test_missing_or_changed_provenance_cannot_qualify(field, value):
    [quote] = parse_alias_sell_now(packet_body(), .9, .02)
    quote = quote.model_copy(update={field: value})
    assert not quote.execution_verified


@pytest.mark.parametrize('age', [6, 120, -5])
def test_stale_or_future_quote_cannot_qualify_but_old_valid_bid_can_trigger_refresh(age):
    [quote] = parse_alias_sell_now(packet_body(age=age), .9, .02)
    cfg = AppConfig()
    assert not quote.execution_verified
    assert goat_breakdown(quote, 1, cfg.alias, cfg.vat) is None
    assert _goat_refresh_estimate(quote, 1, cfg) is not None


@pytest.mark.parametrize('headers', [{}, {'date': 'invalid'},
    {'date': format_datetime(datetime.now(timezone.utc)-timedelta(hours=1), usegmt=True)},
    {'date': format_datetime(datetime.now(timezone.utc), usegmt=True), 'age': '1800'}])
def test_http_freshness_errors_stay_unknown(headers):
    async def run():
        db = Database(':memory:')
        client = PacketClient('fake', db, GoatConfig())
        await client._http.aclose()
        client._http = httpx.AsyncClient(base_url='https://api.pckt.sh',
            transport=httpx.MockTransport(lambda r: httpx.Response(200, json=VALID, headers=headers)))
        client._throttle = AsyncMock()
        try:
            with pytest.raises(PacketResponseError):
                await client.alias_prices(SLUG)
        finally:
            await client.close()
            db.close()
    asyncio.run(run())


@pytest.fixture
def pipe():
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    cfg = AppConfig()
    cfg.goat.enabled = True
    cfg.filters.min_profit_eur = 0
    resolver = CatalogResolver(None, db, 3)
    provider = FixtureProvider(fixtures.market_data())
    try:
        yield cfg, db, resolver, provider
    finally:
        db.close()


def evaluate(pipe, fake, product=None):
    cfg, db, resolver, provider = pipe
    return asyncio.run(_evaluate_product(product or fixtures.retail_products()[1], cfg, db,
        resolver, provider, None, True, goat=GoatMarket(fake, db, cfg.goat)))


def test_goat_only_profitable_bid_qualifies_and_formats_single_sell_link(pipe):
    [opp], _ = evaluate(pipe, LiveAliasPacket())
    assert opp.sell_now.profit < 0 and opp.goat_sell_now.profit > 0
    text = format_opportunity(opp, 'new', pipe[0])
    assert 'Müü GOAT:' in text and 'Müü StockX:' not in text
    assert '$' in text and 'netokasum' in text


@pytest.mark.parametrize('bid,best', [(200, 'GOAT'), (300, 'StockX')])
def test_both_venues_qualify_and_keep_both_links_and_correct_best(pipe, bid, best):
    cfg, db, resolver, _ = pipe
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    data = fixtures.market_data()
    data[sx.product_id][v.variant_id] = MarketData(variant_id=v.variant_id, highest_bid=bid)
    [opp], _ = evaluate((cfg, db, resolver, FixtureProvider(data)), LiveAliasPacket(offer_eur=250))
    assert opp.sell_now.profit > 0 and opp.goat_sell_now.profit > 0
    text = format_opportunity(opp, 'new', cfg)
    assert 'Müü StockX:' in text and 'Müü GOAT:' in text
    assert 'Suurim kasum: ' + best in text


def test_cached_profitable_valid_bid_is_refetched_and_disappearance_retracts_it(pipe):
    cfg, db, resolver, provider = pipe
    fake = LiveAliasPacket()
    [old], _ = evaluate(pipe, fake)
    gp = old.goat.product
    [quote] = db.get_goat_snapshot(packet_snapshot_key(gp.product_id), 120)
    expired = quote.model_copy(update={'fetched_at': datetime.now(timezone.utc)-timedelta(minutes=20),
                                      'response_date': datetime.now(timezone.utc)-timedelta(minutes=20)})
    db.put_goat_snapshot(packet_snapshot_key(gp.product_id), [expired], {})
    fake.prices = {'availability': [_row(8.5, None)]}
    opps, _ = evaluate(pipe, fake)
    assert opps == [] and fake.price_calls == 2


def test_live_report_check_works_when_stockx_request_fails(pipe):
    cfg, db, _, _ = pipe
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    variant = db.get_variants(sx.product_id)[0]
    provider = AsyncMock()
    provider.get_market_data.side_effect = RuntimeError('StockX temporarily unavailable')
    check = asyncio.run(check_sell_now(sx, variant, 110, cfg, provider,
        GoatMarket(LiveAliasPacket(), db, cfg.goat)))
    assert check.stockx_status == 'unavailable' and check.goat_status == 'available'
    assert check.best[0] == 'GOAT'


def test_dashboard_uses_validated_goat_profit_and_never_revives_legacy(pipe, tmp_path):
    [opp], _ = evaluate(pipe, LiveAliasPacket())
    cfg = pipe[0].model_copy(update={'db_path': str(tmp_path / 'dashboard.db')})
    stored = Database(cfg.db_file)
    stored.record_alert(opp.key, opp.goat_sell_now.profit, True, opp.model_dump_json())
    stored.close()
    row = collect_stats(cfg)['opportunities'][0]
    assert row['goat_status'] == 'available' and row['goat_profit'] == opp.goat_sell_now.profit
    assert row['profit'] == row['goat_profit']


def test_a_valid_quote_for_another_slug_cannot_price_this_product(pipe):
    [opp], _ = evaluate(pipe, LiveAliasPacket())
    wrong = opp.goat.quote.model_copy(update={'product_slug': 'another-product'})
    rebuilt = _build_opportunity(opp.retail, opp.size_label, opp.us_size, opp.stockx,
        opp.variant, opp.market, 1, pipe[0], opp.goat.product, wrong)
    assert rebuilt is None


def test_expiry_before_delivery_cannot_send_an_empty_purchase_alert(pipe):
    [opp], _ = evaluate(pipe, LiveAliasPacket())
    old = datetime.now(timezone.utc)-timedelta(minutes=6)
    opp.goat.quote.fetched_at = old
    notifier = AsyncMock()
    stats = ScanStats()
    asyncio.run(_maybe_alert(opp, AsyncMock(), pipe[0], pipe[1], notifier, stats))
    notifier.send.assert_not_awaited()
    assert stats.alerts_sent == 0


def test_scanner_can_price_alias_when_stockx_market_request_fails(pipe):
    cfg, db, resolver, _ = pipe
    provider = AsyncMock()
    provider.get_market_data.side_effect = StockXAPIError(503, 'Unavailable', '/market-data')
    [opp], _ = evaluate((cfg, db, resolver, provider), LiveAliasPacket())
    assert opp.sell_now is None and opp.goat_sell_now.profit > 0


def test_goat_bid_disappearance_and_request_error_are_different_watch_states(pipe):
    cfg, db, _, provider = pipe
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)
    async def run():
        before = await check_sell_now(sx, v, 110, cfg, provider, goat)
        fake.prices = {'availability': [_row(8.5, None)]}
        gone = await check_sell_now(sx, v, 110, cfg, provider, goat)
        assert before.goat_status == 'available' and gone.goat_status == 'no_offer'
        assert watch_changed(before.state(), gone.state(), 10)
        fake.fail = PacketResponseError(200, 'upstream data missing', '/v1/alias/prices')
        failed = await check_sell_now(sx, v, 110, cfg, provider, goat)
        assert failed.goat_status == 'unavailable'
        assert 'could not be checked' in failed.describe()
    asyncio.run(run())


def test_discounted_size_reaches_alias_even_when_parent_price_would_fail(pipe):
    cfg, db, resolver, _ = pipe
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    data = fixtures.market_data()
    data[sx.product_id][v.variant_id] = MarketData(variant_id=v.variant_id, highest_bid=25)
    product = fixtures.retail_products()[1].model_copy(deep=True)
    product.sizes[0].price = 70
    [opp], _ = evaluate((cfg, db, resolver, FixtureProvider(data)), LiveAliasPacket(offer_eur=120), product)
    assert opp.retail.price == 70 and opp.sell_now.profit < 0
    assert opp.goat_sell_now.profit > 0
