"""Catalog/source churn must not hide already-matched overdue markets."""
from datetime import datetime, timedelta, timezone

from arb.db import Database
from arb.inventory_store import InventoryStore
from arb.models import GoatProduct
from test_inventory_queue_fairness import seed


def known(store, code):
    p = seed(store, code)
    store.db.put_goat_product('sku:' + code,
                             GoatProduct(product_id=code, sku=code, slug=code))
    store.db.conn.execute("UPDATE inventory_state SET goat_status='unavailable',"
                          "bid_checked_at='2000-01-01',next_bid_at='2000-01-01',"
                          "backfill_pending=0,priced_revision=revision WHERE product_key=?", (code,))
    store.db.conn.commit()
    return p


def test_reachable_known_market_beats_unmatched_stock_ready_churn():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        target = known(store, 'KNOWN')
        for n in range(40):
            seed(store, f'NEW-{n}')
        before = dict(store.state('ballzy', target.url))
        assert store.due_bids('ballzy', 1)[0]['product_key'] == 'KNOWN'
        assert dict(store.state('ballzy', target.url)) == before
    finally:
        db.close()


def test_profitable_stockx_candidate_keeps_priority_over_known_alias():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        known(store, 'KNOWN')
        seed(store, 'STOCKX-PROFIT')
        db.conn.execute("UPDATE inventory_state SET profitable=1 WHERE product_key='STOCKX-PROFIT'")
        db.conn.commit()
        assert store.due_bids('ballzy', 1)[0]['product_key'] == 'STOCKX-PROFIT'
    finally:
        db.close()


def test_fair_turn_still_serves_old_unknown_stockx_and_new_catalog():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        known(store, 'KNOWN')
        seed(store, 'UNMATCHED')
        db.conn.execute("UPDATE inventory_state SET bid_checked_at='1990-01-01' WHERE product_key='UNMATCHED'")
        db.conn.commit()
        assert store.due_bids('ballzy', 1)[0]['product_key'] == 'KNOWN'
        assert store.due_bids('ballzy', 1, fair=True)[0]['product_key'] == 'UNMATCHED'
    finally:
        db.close()


def test_failed_source_and_future_known_market_do_not_overtake_ready_new_stock():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        known(store, 'FAILED')
        known(store, 'FUTURE')
        seed(store, 'NEW')
        future = (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
        db.conn.execute("UPDATE inventory_state SET stock_error='HTTP 404' WHERE product_key='FAILED'")
        db.conn.execute("UPDATE inventory_state SET next_bid_at=? WHERE product_key='FUTURE'", (future,))
        db.conn.commit()
        assert store.due_bids('ballzy', 1)[0]['product_key'] == 'NEW'
        assert store.state('ballzy', 'https://ballzy.eu/FUTURE')['next_bid_at'] == future
    finally:
        db.close()
