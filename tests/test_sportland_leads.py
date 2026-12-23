"""Kust-priced Sportland leads stay hints, and the size form prices listed sizes only."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest

from arb import fixtures, sportland_kust as kust, sportland_leads as leads
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.goat.market import GoatMarket
from arb.inventory import price_inventory
from arb.inventory_store import InventoryStore
from arb.models import MarketData, RetailSize
from arb.reverse_search import SPORT, search
from arb.retailers.base import PoliteFetcher
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket
from test_railway_runtime import request, runtime, server_for
from test_sportland_kust import HOME

URL = 'https://sportland.ee/product/'


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def bids(db, **amounts):
    for variant, amount in amounts.items():
        db.put_market_data(fixtures.FIX_PRODUCT_ID, MarketData(
            variant_id='fix-aj1-' + variant.strip('_').replace('_', '.'), currency='EUR', highest_bid=amount))


@pytest.fixture
def shop(tmp_path):
    cfg = AppConfig(db_path=str(tmp_path / 'leads.db'), retailers={'sportland': RetailerConfig()})
    cfg.inventory.enabled = True
    cfg.filters.min_profit_eur = 0
    db = Database(cfg.db_file)
    fixtures.seed_catalog(db)
    store = InventoryStore(db)
    p = fixtures.retail_products()[0].model_copy(update=dict(
        retailer='sportland', retailer_sku='HQ2010_005', url=URL + 'jordan_hq2010_005'))
    store.catalog(p)
    store.detail(p, 3600)
    bids(db, _8_5=145.0, _10=60.0, _11=120.0)
    leads.prepare(db)
    state = dict(round='a')
    kust.save(db, kust.parse(HOME), kust.name_index(db), state)       # EUR 70, in stock
    db.kv_set(kust.STATE, json.dumps(dict(state, baseline=ago(minutes=-5))))
    try:
        yield cfg, db, store, p
    finally:
        db.close()


def survey(shop):
    cfg, db, _, _ = shop
    return leads.survey(db.conn, cfg)


def stored(db):
    tables = ('retail_products', 'inventory_sizes', 'inventory_state', 'inventory_rechecks', 'opportunities')
    return {t: [tuple(r) for r in db.conn.execute(f'SELECT * FROM {t} ORDER BY 1,2')] for t in tables}


def test_a_lead_has_everything_needed_to_look_it_up(shop):
    [lead], due, counts = survey(shop)
    assert lead['label'] == 'Sportland lead, size not checked'
    assert (lead['code'], lead['price'], lead['url']) == ('HQ2010-005', 70, URL + 'jordan_hq2010_005')
    # Only profitable sizes, those last seen in stock first.
    assert [(s['label'], s['in_stock']) for s in lead['sizes']] == [('42', True), ('45', False)]
    for size in lead['sizes']:
        assert size['profit'] > 0 and size['observed_at']
        assert size['max_price'] == pytest.approx(70 + size['profit'], abs=.02)
    assert counts['found'] == 1 and not due


@pytest.mark.parametrize('delivered', [False, True])
def test_a_kust_lead_can_never_become_a_confirmed_purchase_alert(shop, monkeypatch, delivered):
    cfg, db, store, p = shop
    cfg.inventory.sportland_leads_discord = delivered
    # The shop refuses us, so nothing but Kust says anything about this product.
    db.kv_set('sportland:refusal_streak', '1')
    fetch = AsyncMock(return_value=None)
    for name in ('get', 'get_response'):
        monkeypatch.setattr(PoliteFetcher, name, fetch)
    db.conn.execute('UPDATE inventory_state SET next_bid_at=?', (ago(minutes=1),))
    db.conn.commit()
    before = stored(db)
    lead_channel, alert_channel = AsyncMock(), AsyncMock()
    lead_channel.send.return_value = alert_channel.send.return_value = True
    provider = FixtureProvider(fixtures.market_data())
    asyncio.run(leads.cycle(cfg, db, provider, lead_channel))
    assert json.loads(db.kv_get(leads.LEADS))['leads']
    assert stored(db) == before
    assert db.get_resolution('HQ2010-005', 3) and not db.conn.execute('SELECT 1 FROM opportunities').fetchone()
    asyncio.run(price_inventory(cfg, store, CatalogResolver(None, db, 3), provider,
                                None, alert_channel, ['sportland'], once=True))
    alert_channel.send.assert_not_awaited()
    assert not db.conn.execute('SELECT 1 FROM opportunities').fetchone()
    assert store.product('sportland', p.url).price == 79
    assert lead_channel.send.await_count == int(delivered)


def test_discord_is_off_by_default_and_sends_each_price_once(shop):
    cfg, db, _, _ = shop
    assert AppConfig().inventory.sportland_leads_discord is False
    channel = AsyncMock()
    channel.send.return_value = True
    run = lambda: asyncio.run(leads.cycle(cfg, db, AsyncMock(), channel))
    run()
    channel.send.assert_not_awaited()
    cfg.inventory.sportland_leads_discord = True
    run(), run()
    channel.send.assert_awaited_once()
    text = channel.send.call_args.args[0]
    assert text.startswith('**Sportland lead, size not checked**') and URL in text and 'EU 42' in text
    kust.save(db, kust.parse(HOME.replace('€70.00', '€60.00')), {}, dict(round='b'))
    run()
    assert channel.send.await_count == 2


def test_a_bid_on_a_size_sportland_never_listed_is_not_a_lead(shop):
    """Nike KD18 IM0634-105: a high bid on EU 49.5, listed only from EU 41 to 48.5."""
    cfg, db, store, p = shop
    bids(db, _8_5=60.0, _10=314.0, _11=60.0)
    with db.conn:
        db.conn.execute("DELETE FROM inventory_sizes WHERE label='44'")
    assert survey(shop)[0] == []
    [found] = leads.find(db.conn, 'hq2010 005')
    assert [s['label'] for s in found['sizes']] == ['42', '45']
    with pytest.raises(ValueError, match='not listed'):
        leads.request_check(db, dict(url=p.url, system='EU', label='44', price=132.99))


@pytest.mark.parametrize('doubt', ['two products', 'two cards', 'old price', 'sold out', 'new card',
                                   'uncertain match', 'old bid', 'no baseline'])
def test_any_doubt_drops_the_lead(shop, doubt):
    cfg, db, store, p = shop
    if doubt == 'two products':
        store.catalog(p.model_copy(update=dict(url=p.url + '_v2')))
    elif doubt == 'two cards':
        kust.save(db, kust.parse(HOME.replace('air-jordan-1-low-se', 'air-jordan-1-low-se-2')), {}, dict(round='b'))
        db.conn.execute('UPDATE sportland_kust SET first_seen=?', (ago(days=1),))
    elif doubt == 'old price':
        db.conn.execute('UPDATE sportland_kust SET observed=?', (ago(hours=8, minutes=1),))
    elif doubt == 'sold out':
        kust.save(db, kust.parse(HOME.replace('inStock', 'outOfStock')), {}, dict(round='b'))
    elif doubt == 'new card':
        db.conn.execute('UPDATE sportland_kust SET first_seen=?', (ago(minutes=-6),))
    elif doubt == 'uncertain match':
        db.put_resolution('HQ2010-005', db.get_resolution('HQ2010-005', 3)[0], .8)
    elif doubt == 'old bid':
        for v in ('8.5', '10', '11'):
            db.put_market_data(fixtures.FIX_PRODUCT_ID, MarketData(variant_id='fix-aj1-' + v, currency='EUR',
                highest_bid=145, fetched_at=datetime.now(timezone.utc) - timedelta(minutes=61)))
    else:
        db.kv_set(kust.STATE, '{}')
    found, due, _ = survey(shop)
    assert found == []
    assert bool(due) == (doubt == 'old bid')        # then the bid is refreshed first


def test_a_colour_gone_before_the_refusal_does_not_hide_the_one_still_sold(shop):
    _, db, store, p = shop
    store.catalog(p.model_copy(update=dict(url=p.url + '_v2')))
    db.conn.execute('UPDATE inventory_state SET catalog_seen_at=? WHERE url=?', (ago(days=3), p.url + '_v2'))
    assert len(survey(shop)[0]) == 1


def test_lead_bids_stop_before_the_stockx_budget_is_used_up(shop, monkeypatch):
    cfg, db, _, _ = shop
    db.conn.execute('UPDATE market_snapshots SET fetched_at=?', (ago(days=2),))
    db.conn.commit()
    provider = AsyncMock()
    provider.get_market_data.return_value = {}
    hold = {}
    monkeypatch.setattr(type(db), 'api_requests_last_24h', lambda self: cfg.stockx.daily_request_budget * .75)
    asyncio.run(leads.cycle(cfg, db, provider, hold=hold))
    provider.get_market_data.assert_not_awaited()
    monkeypatch.setattr(type(db), 'api_requests_last_24h', lambda self: 0)
    asyncio.run(leads.cycle(cfg, db, provider, hold=hold))
    asyncio.run(leads.cycle(cfg, db, provider, hold=hold))
    provider.get_market_data.assert_awaited_once()      # an empty answer waits before a repeat


class Live:
    """StockX answers with new bids, stored the way the real provider stores them."""
    def __init__(self, db, bid):
        self.db, self.bid = db, bid

    async def get_market_data(self, product_id):
        book = {v.variant_id: MarketData(variant_id=v.variant_id, currency='EUR', highest_bid=self.bid)
                for v in self.db.get_variants(product_id)}
        self.db.put_market_batch(product_id, book.values())
        return book


def check(cfg, db, provider, goat, **data):
    number = leads.request_check(db, data)['id']
    assert not leads.check_result(db.conn, number)['done']
    assert asyncio.run(leads.next_check(cfg, db, provider, goat))
    assert not asyncio.run(leads.next_check(cfg, db, provider, goat))
    return leads.check_result(db.conn, number)


def test_a_size_seen_in_person_is_priced_on_both_venues(shop):
    cfg, db, store, _ = shop
    cfg.goat.enabled = cfg.alias.enabled = True
    p = fixtures.retail_products()[1].model_copy(update=dict(
        retailer='sportland', url=URL + 'adidas_campus_st_kj1033'))
    p.sizes = [s.model_copy(update=dict(in_stock=False)) for s in p.sizes]     # sold out when last seen
    store.catalog(p)
    store.detail(p, 3600)
    before = stored(db)
    result = check(cfg, db, Live(db, 95.0), GoatMarket(LiveAliasPacket(), db, cfg.goat),
                   url=p.url, system='EU', label='42', price=50.0)
    assert result['done'] and result['code'] == 'KJ1033' and result['price'] == 50
    stockx, goat = result['venues']
    assert (stockx['venue'], stockx['bid'], goat['venue']) == ('StockX', 95, 'GOAT')
    for venue in (stockx, goat):
        assert venue['max_price'] == pytest.approx(50 + venue['profit'], abs=.02)
    assert goat['currency'] == 'USD'
    assert stored(db) == before


def test_a_check_never_answers_with_an_old_bid(shop):
    cfg, db, _, p = shop
    db.put_market_data(fixtures.FIX_PRODUCT_ID, MarketData(variant_id='fix-aj1-8.5', currency='EUR',
        highest_bid=145, fetched_at=datetime.now(timezone.utc) - timedelta(minutes=4)))
    result = check(cfg, db, AsyncMock(), None, url=p.url, system='EU', label='42', price=70)
    assert [v.get('note') for v in result['venues']] == ['No bid on this size', 'GOAT is off']


@pytest.mark.parametrize('bad', [dict(price=0), dict(price=True), dict(price='70'), dict(price=70.001),
    dict(price=float('nan')), dict(label='43'), dict(label=['42']), dict(system='US'),
    dict(url='https://ballzy.eu/x'), dict(url=None)])
def test_invalid_size_checks_are_refused(shop, bad):
    _, db, _, p = shop
    with pytest.raises(ValueError):
        leads.request_check(db, dict(dict(url=p.url, system='EU', label='42', price=70), **bad))
    assert not db.conn.execute('SELECT 1 FROM sportland_size_checks').fetchone()


def test_size_checks_are_limited_per_hour(shop):
    _, db, _, p = shop
    data = dict(url=p.url, system='EU', label='42', price=70)
    for _ in range(leads.CHECKS_PER_HOUR):
        leads.request_check(db, data)
    with pytest.raises(ValueError, match='Limit'):
        leads.request_check(db, data)


def test_dashboard_routes(shop, runtime, monkeypatch):
    cfg, db, _, p = shop
    db_file = db.conn.execute('PRAGMA database_list').fetchone()[2]
    runtime.cfg.db_path = cfg.db_path
    monkeypatch.setenv('ARB_DB_PATH', str(db_file))
    asyncio.run(leads.cycle(cfg, db, AsyncMock()))
    body = json.dumps(dict(url=p.url, system='EU', label='42', price=70)).encode()
    kind = {'Content-Type': 'application/json'}
    with server_for(runtime, monkeypatch) as server:
        assert request(server, 'GET', '/sportland/leads', auth=False)[0] == 401
        assert request(server, 'POST', '/api/sportland/check', body, auth=False, **kind)[0] == 401
        assert request(server, 'POST', '/api/sportland/check', body, Origin='https://other.test', **kind)[0] == 403
        status, page = request(server, 'GET', '/sportland/leads')
        assert status == 200 and b'Check a size you have seen' in page
        assert json.loads(request(server, 'GET', '/api/sportland/leads')[1])['leads'][0]['code'] == 'HQ2010-005'
        found = json.loads(request(server, 'GET', '/api/sportland/sizes?code=HQ2010-005')[1])['products']
        assert [s['label'] for s in found[0]['sizes']] == ['42', '44', '45']
        status, reply = request(server, 'POST', '/api/sportland/check', body, **kind)
        assert status == 200
        number = json.loads(reply)['id']
        assert json.loads(request(server, 'GET', f'/api/sportland/check?id={number}')[1])['done'] is False
        assert request(server, 'GET', '/api/sportland/check?id=x')[0] == 400
        assert request(server, 'POST', '/api/sportland/check', b'[]', **kind)[0] == 400


def test_reverse_lookups_leave_the_sportland_group_alone(shop, monkeypatch):
    cfg, db, _, p = shop
    cfg.sourcing.regional = True
    asked = []

    async def lookup(cfg, db, name, *rest):
        asked.append(name)
    monkeypatch.setattr('arb.reverse_search.lookup', lookup)
    asyncio.run(search(cfg, db, 'HQ2010-005', [p], ['42']))
    assert asked and not SPORT & set(asked)


def test_the_live_loop_starts_with_every_worker_on(monkeypatch):
    """23 Dec 2026: a name shadowed further down stopped the live scanner at start."""
    import arb.inventory as inventory
    from types import SimpleNamespace

    async def scenario():
        db = Database(':memory:')
        cfg = AppConfig(retailers={n: RetailerConfig() for n in ('sportland', 'rademar', 'overkill')})
        cfg.goat.enabled = cfg.sourcing.enabled = True
        cfg.inventory.style_watch = ['IM0634-105']
        cfg.execution_country, cfg.operator_profile_id = 'EE', None
        goat = SimpleNamespace(client=object(), close=AsyncMock())
        started, ready = {}, asyncio.Event()

        def worker(name):
            async def run(*args, **kwargs):
                started[name] = args
                if len(started) == 5:
                    ready.set()
                await asyncio.Event().wait()
            return run

        async def block(*args, **kwargs):
            await asyncio.Event().wait()

        monkeypatch.setenv('ARB_HOSTED_PICKUP', '1')
        monkeypatch.setenv('ARB_SPORTLAND_KUST', '1')
        monkeypatch.setattr('arb.config.Secrets',
                            lambda: SimpleNamespace(packet_configured=True, packet_api_key='x'))
        monkeypatch.setattr('arb.cli._build_stockx', lambda *a: (AsyncMock(), object(), object()))
        monkeypatch.setattr('arb.goat.client.PacketClient', lambda *a: object())
        monkeypatch.setattr(inventory, 'ObservedGoat', lambda *a: goat)
        for name in ('sync_catalog', 'refresh_stock', 'price_inventory'):
            monkeypatch.setattr(inventory, name, block)
        monkeypatch.setattr('arb.sportland_kust.run', worker('kust'))
        monkeypatch.setattr('arb.sportland_leads.run', worker('leads'))
        monkeypatch.setattr('arb.sportland_leads.run_checks', worker('checks'))
        monkeypatch.setattr('arb.style_watch.run_style_watch', worker('watch'))
        monkeypatch.setattr('arb.sourcing_worker.run_sourcing', worker('sourcing'))
        task = asyncio.create_task(inventory.run_inventory_loop(cfg, db, AsyncMock()))
        waiter = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait({task, waiter}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            if task.done():
                task.result()
            assert set(started) == {'kust', 'leads', 'checks', 'watch', 'sourcing'}
            assert isinstance(started['checks'][3], inventory.GoatMarket)
        finally:
            for t in (task, waiter):
                t.cancel()
            await asyncio.gather(task, waiter, return_exceptions=True)
            db.close()
    asyncio.run(scenario())
