"""A large non-pilot catalog cannot starve the measured GOAT cohort."""
import asyncio
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.goat.operations import PacketOperations
from arb.inventory import ObservedGoat, price_inventory
from arb.inventory_store import InventoryStore
from test_alias_sell_now import LiveAliasPacket


def seed(store, code, price=110):
    p = fixtures.retail_products()[1].model_copy(deep=True, update={
        'retailer': 'ballzy', 'style_code': code, 'url': 'https://ballzy.eu/'+code, 'price': price})
    store.catalog(p)
    store.priced(store.state('ballzy', p.url), 'no_offer', None, -3600)
    return p


def pilot(db, codes):
    PacketOperations(db)
    at = datetime.now(timezone.utc)
    db.kv_set('packet:pilot', json.dumps({'phase':'pilot', 'codes':codes,
        'started_at':at.isoformat(), 'ends_at':(at+timedelta(hours=48)).isoformat(), 'credit_limit':2000}))


def test_preferred_due_pilot_beats_older_dirty_nonpilot_without_mutating_history():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        a, b = seed(store, 'OLD-GLOBAL'), seed(store, 'PILOT')
        db.conn.execute("UPDATE inventory_state SET next_bid_at='2000-01-01' WHERE product_key='OLD-GLOBAL'")
        db.conn.commit()
        assert store.due_bids('ballzy', 1)[0]['product_key'] == a.style_code
        assert store.due_bids('ballzy', 1, ['PILOT'])[0]['product_key'] == b.style_code
        assert store.state('ballzy', a.url)['next_bid_at'] == '2000-01-01'
    finally:
        db.close()


def test_outside_pilot_does_not_spend_shop_or_goat_requests_but_checks_stockx():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        p = seed(store, 'OUTSIDE')
        pilot(db, ['INSIDE'])
        cfg = AppConfig(retailers={'ballzy':RetailerConfig()})
        cfg.goat.enabled = True
        goat = ObservedGoat(LiveAliasPacket(), db, cfg.goat)
        scraper = AsyncMock()
        evaluator = AsyncMock(return_value=([], False))
        with patch('arb.inventory.create_scraper', return_value=scraper), patch('arb.scanner._evaluate_product',evaluator):
            asyncio.run(price_inventory(cfg, store, AsyncMock(), AsyncMock(), goat, AsyncMock(), ['ballzy'], once=True))
        scraper.enrich.assert_not_awaited()
        assert evaluator.await_count == 1 and evaluator.call_args.kwargs['goat'] is None
        assert store.state('ballzy',p.url)['goat_status'] == 'pilot_deferred'
    finally:
        db.close()


def test_one_of_five_selections_keeps_the_normal_queue_moving():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        for n in range(10):
            seed(store, f'PILOT-{n}')
        seed(store, 'GLOBAL')
        pilot(db, [f'PILOT-{n}' for n in range(10)])
        cfg = AppConfig(retailers={'ballzy':RetailerConfig()})
        cfg.goat.enabled = True
        goat = ObservedGoat(LiveAliasPacket(), db, cfg.goat)
        scraper = AsyncMock()
        scraper.enrich.side_effect = lambda p: p.model_copy(update={'price_verified':True})
        selected = []
        async def evaluate(p, *args, **kwargs):
            selected.append(p.style_code)
            if len(selected) >= 5:
                raise asyncio.CancelledError()
            return [], False
        # The reserved fairness turn follows oldest actual assessment, so a
        # newly dirty priority flag cannot continually overtake GLOBAL.
        db.conn.execute("UPDATE inventory_state SET next_bid_at='2000-01-01',"
                        "bid_checked_at='2000-01-01' WHERE product_key='GLOBAL'")
        db.conn.commit()
        with patch('arb.inventory.create_scraper',return_value=scraper), patch('arb.scanner._evaluate_product',side_effect=evaluate):
            try:
                asyncio.run(price_inventory(cfg,store,AsyncMock(),AsyncMock(),goat,AsyncMock(),['ballzy']))
            except asyncio.CancelledError:
                pass
        assert len(selected) == 5
        assert all(x.startswith('PILOT-') for x in selected[:4])
        assert selected[4] == 'GLOBAL'
    finally:
        db.close()
