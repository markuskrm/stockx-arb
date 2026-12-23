"""The funnel counts cached facts and names the first thing blocking each profit."""
import json
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.dashboard import collect_inventory
from arb.db import Database
from arb.funnel import STAGES, read, render
from arb.inventory_store import InventoryStore
from arb.models import MarketData


@pytest.fixture
def setup(tmp_path):
    path = tmp_path / 'state.db'
    cfg = AppConfig(db_path=str(path), retailers={'ballzy': RetailerConfig()})
    cfg.filters.min_profit_eur = 0
    with closing(Database(path)) as db:
        fixtures.seed_catalog(db)
        yield InventoryStore(db), cfg, path


def shoe(**update):
    return fixtures.retail_products()[0].model_copy(deep=True, update=update)


def bid(store, variant, amount, minutes=1):
    at = datetime.now(timezone.utc) - timedelta(minutes=minutes)
    store.db.put_market_data(fixtures.FIX_PRODUCT_ID, MarketData(
        variant_id=variant, currency='EUR', highest_bid=amount, fetched_at=at))


def test_stages_only_shrink_and_a_sold_out_size_cannot_be_the_profit(setup):
    store, cfg, path = setup
    p = shoe()
    store.catalog(p); store.detail(p, 3600)
    bid(store, 'fix-aj1-8.5', 145); bid(store, 'fix-aj1-11', 999)
    gone = shoe(url='https://ballzy.eu/gone')
    store.catalog(gone); store.stock_failed('ballzy', gone.url, 'HTTP 404: gone', 3600)
    unmatched = shoe(url='https://ballzy.eu/none', style_code='ZZ0000-000')
    store.catalog(unmatched); store.detail(unmatched, 3600)

    report = read(path, cfg)
    counts = report['shops']['ballzy']
    assert [counts[s] for s in STAGES] == sorted((counts[s] for s in STAGES), reverse=True)
    assert (counts['listed'], counts['missing'], counts['page_present'], counts['matched']) == (3, 1, 2, 1)
    assert (counts['stockx_bid'], counts['profitable'], counts['alerted']) == (1, 1, 0)
    [found] = report['profitable']
    assert found['size'] == '42' and found['bid'] == 145 and found['url'] == p.url
    assert found['reason'] == 'waiting for live confirmation'
    assert 'waiting for live confirmation' in render(report)


def test_the_first_blocker_is_named(setup):
    store, cfg, path = setup
    p = shoe()
    store.catalog(p); store.detail(p, 3600)
    reason = lambda: read(path, cfg)['profitable'][0]['reason']  # noqa: E731
    bid(store, 'fix-aj1-8.5', 145, minutes=cfg.stockx.market_refresh_minutes + 30)
    assert reason() == 'bid needs a fresh check'
    bid(store, 'fix-aj1-8.5', 145)
    with store.db.conn as c:
        c.execute("UPDATE inventory_state SET stock_checked_at='2000-01-01T00:00:00+00:00'")
    assert reason() == 'stock not confirmed recently'
    store.stock_failed('ballzy', p.url, 'HTTP 403', 3600)
    assert reason() == 'last page check failed'
    store.db.record_alert('ballzy|fix-aj1-8.5|42', 30, True, '{}')
    assert reason() == 'already alerted'


def test_a_bid_older_than_a_day_is_not_a_profit(setup):
    store, cfg, path = setup
    p = shoe()
    store.catalog(p); store.detail(p, 3600)
    bid(store, 'fix-aj1-8.5', 145, minutes=25 * 60)
    report = read(path, cfg)
    assert report['shops']['ballzy']['any_bid'] == 0 and not report['profitable']


def test_report_changes_nothing_and_reaches_the_stock_page(setup):
    store, cfg, path = setup
    p = shoe()
    store.catalog(p); store.detail(p, 3600)
    before = list(store.db.conn.iterdump())
    report = read(path, cfg)
    assert list(store.db.conn.iterdump()) == before
    assert collect_inventory(cfg, {})['funnel'] is None
    store.db.kv_set('inventory:funnel', json.dumps(report))
    assert collect_inventory(cfg, {})['funnel'] == json.loads(json.dumps(report))
