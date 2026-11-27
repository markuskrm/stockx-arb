"""Incident regressions: an HTTP quote is not an executable seller offer."""
import asyncio
import json

import pytest

from arb import cli, fixtures
from arb.config import AppConfig
from arb.dashboard import collect_stats
from arb.db import Database
from arb.goat.market import parse_alias_prices, match_goat_hits
from arb.models import GoatSizeQuote, MarketData, Opportunity
from arb.notify import format_opportunity
from arb.profit import alias_breakdown, goat_breakdown, goat_estimate, scenarios
from arb.scanner import _build_opportunity, _opp_gate


ROMALEOS = {'availability': [{
    'highest_offer_cents': '16500', 'lowest_price_cents': '14800',
    'last_sold_price_cents': '16500', 'last_sold_at': '2026-03-06T08:03:05.925790Z',
    'variant': {'id': 'romaleos-4-white-black-cd3463-101', 'size': 8,
                'product_condition': 'PRODUCT_CONDITION_NEW',
                'packaging_condition': 'PACKAGING_CONDITION_GOOD_CONDITION'}}]}


def legacy_opportunity():
    """Pre-fix profitable GOAT JSON, with a losing official StockX bid."""
    cfg = AppConfig()
    db = Database(':memory:')
    fixtures.seed_catalog(db)
    sx = db.stockx_product_by_id(fixtures.FIX_PRODUCT_ID_2)
    v = db.get_variants(sx.product_id)[0]
    db.close()
    p = fixtures.retail_products()[1].model_copy(update={'price': 99, 'style_code': 'CD3463-101'})
    v = v.model_copy(update={'size': '8', 'conversions': {'eu': '41', 'us m': '8'}})
    sx = sx.model_copy(update={'style_id': 'CD3463-101', 'title': 'Nike Romaleos 4 White Black'})
    md = MarketData(variant_id=v.variant_id, highest_bid=25, lowest_ask=180)
    sn, la = scenarios(99, md, cfg.profit, cfg.vat)
    base = Opportunity(retail=p, size_label='8', size_system='US', stockx=sx,
                       variant=v, market=md, sell_now=sn, list_ask=la, match_confidence=1)
    gp = match_goat_hits('CD3463-101', [{'id': 658296, 'sku': 'CD3463 101',
         'slug': 'romaleos-4-white-black-cd3463-101', 'single_gender': 'men'}])[0]
    [q] = parse_alias_prices(ROMALEOS, .8982, .02)
    raw = base.model_dump(mode='json')
    # Emulate the pre-fix record, including absence of provenance.
    qraw = q.model_dump(mode='json')
    qraw.pop('source')
    raw['goat'] = {'product': gp.model_dump(mode='json'), 'quote': qraw,
                   'sell_now': alias_breakdown(q.highest_offer, 99, cfg.alias, cfg.vat,
                                               q.usd_to_eur).model_dump()}
    return cfg, base, gp, q, raw


def test_actual_romaleos_response_has_positive_estimate_but_no_sell_now_exit():
    cfg, base, gp, q, _ = legacy_opportunity()
    assert q.offer_usd == 165
    assert goat_estimate(q, 99, cfg.alias, cfg.vat).profit == pytest.approx(17.667408)
    assert q.source == 'packet_alias_prices' and not q.execution_verified
    assert goat_breakdown(q, 99, cfg.alias, cfg.vat) is None
    cfg.goat.enabled = True  # switching diagnostics on cannot undo the safety gate
    cfg.filters.min_profit_eur = 0
    assert _build_opportunity(base.retail, '8', '8', base.stockx, base.variant,
                              base.market, 1, cfg, gp, q) is None


@pytest.mark.parametrize('offer', ['16500', '16600', '67500'])
def test_safety_is_not_a_last_sale_equality_or_single_sku_blacklist(offer):
    body = json.loads(json.dumps(ROMALEOS))
    body['availability'][0]['highest_offer_cents'] = offer
    body['availability'][0]['variant']['id'] = 'another-product'
    [q] = parse_alias_prices(body, .8982, .02)
    assert not q.execution_verified
    cfg = AppConfig()
    assert goat_breakdown(q, 1, cfg.alias, cfg.vat) is None


@pytest.mark.parametrize('source', ['packet_alias_prices', 'legacy_unknown'])
def test_provider_and_serialized_flags_cannot_claim_account_verification(source):
    q = GoatSizeQuote.model_validate({'size': '8', 'highest_offer': 1000,
        'offer_usd': 1100, 'usd_to_eur': .9, 'source': source,
        'execution_verified': True, 'verified': True, 'live': True})
    cfg = AppConfig()
    assert not q.execution_verified
    assert goat_breakdown(q, 1, cfg.alias, cfg.vat) is None


def test_legacy_opportunity_does_not_restore_goat_profit_or_notify_sell_now():
    cfg, base, gp, q, raw = legacy_opportunity()
    assert raw['goat']['sell_now']['profit'] > 0
    o = Opportunity.model_validate_json(json.dumps(raw))
    assert o.goat.sell_now is None and o.goat_sell_now is None
    assert not o.goat_is_better
    assert _opp_gate(o, cfg) == base.sell_now.profit < 0
    text = format_opportunity(o, 'new', cfg)
    assert 'SELL NOW' not in text  # the profitable list ask is not a live bid
    assert gp.url not in text and 'Müü GOAT:' not in text
    assert 'GOAT sell now (Alias)' not in text
    assert '€+17.67' not in text
    # Re-serialization cannot turn the historical estimate back into a sale.
    assert Opportunity.model_validate_json(o.model_dump_json()).goat_sell_now is None


def test_stockx_price_profit_and_ranking_are_unchanged_by_packet_quote():
    cfg, base, gp, q, _ = legacy_opportunity()
    cfg.goat.enabled = True
    md = base.market.model_copy(update={'highest_bid': 200})
    without = _build_opportunity(base.retail, '8', '8', base.stockx, base.variant, md, 1, cfg)
    with_quote = _build_opportunity(base.retail, '8', '8', base.stockx, base.variant, md, 1, cfg, gp, q)
    assert without is not None and with_quote is not None
    assert with_quote.model_dump() == without.model_dump()
    assert 'SELL NOW on GOAT' not in format_opportunity(with_quote, 'new', cfg)


def test_dashboard_rejects_legacy_goat_profit_and_sorts_by_stockx(tmp_path):
    cfg, base, gp, q, raw = legacy_opportunity()
    cfg.db_path = str(tmp_path / 'incident.db')
    db = Database(cfg.db_file)
    db.record_alert(base.key, 999, True, json.dumps(raw))
    good = base.model_dump(mode='json')
    good['sell_now']['profit'] = 30
    db.record_alert('real-stockx', 30, True, json.dumps(good))
    before = db.conn.execute('SELECT payload_json FROM opportunities WHERE key=?', (base.key,)).fetchone()[0]
    db.close()
    stats = collect_stats(cfg)
    assert 'error' not in stats
    assert stats['opportunities'][0]['key'] == 'real-stockx'
    bad = next(o for o in stats['opportunities'] if o['key'] == base.key)
    assert bad['goat_offer'] == 145.24  # evidence is retained and labelled
    assert bad['goat_status'] == 'unverified' and bad['goat_profit'] is None
    assert bad['profit'] < 0
    db = Database(cfg.db_file)
    assert db.conn.execute('SELECT payload_json FROM opportunities WHERE key=?', (base.key,)).fetchone()[0] == before
    db.close()


def test_goat_default_is_disabled_and_builder_never_constructs_client(monkeypatch):
    cfg = AppConfig()
    assert not cfg.goat.enabled
    monkeypatch.setattr('arb.goat.client.PacketClient', lambda *a, **kw: pytest.fail('GOAT must stay paused'))
    db = Database(':memory:')
    try:
        assert cli._build_goat(cfg, type('Secrets', (), {'packet_configured': True})(), db) is None
    finally:
        db.close()


def test_paused_scan_spends_no_packet_credit_even_if_market_is_supplied():
    from arb.scanner import _goat_offers
    cfg, base, gp, q, _ = legacy_opportunity()
    class NoCalls:
        active = True
        async def resolve(self, *args):
            pytest.fail('paused GOAT must not resolve or fetch quotes')
    assert asyncio.run(_goat_offers(NoCalls(), base.stockx, [base.variant],
                                   {base.variant.variant_id: base.market}, ['CD3463-101'], 0, cfg)) == (None, {}, False)
