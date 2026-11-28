"""Changed stock must not starve an older due inventory assessment."""
import asyncio
from unittest.mock import AsyncMock, patch

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import price_inventory
from arb.inventory_store import InventoryStore
from datetime import datetime, timedelta, timezone


def seed(store, code):
    p = fixtures.retail_products()[1].model_copy(deep=True,
        update={'style_code': code, 'url': 'https://ballzy.eu/' + code})
    store.catalog(p)
    store.detail(p, 3600)
    return p


def test_old_assessment_gets_a_turn_despite_continually_changed_stock():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        for code in ('OLD', 'CHANGED'):
            seed(store, code)
        db.conn.execute("UPDATE inventory_state SET bid_checked_at='2000-01-01',"
                        "next_bid_at='2000-01-01',priced_revision=revision WHERE product_key='OLD'")
        db.conn.execute("UPDATE inventory_state SET bid_checked_at='2001-01-01',"
                        "next_bid_at='',priced_revision=0 WHERE product_key='CHANGED'")
        db.conn.commit()
        cfg = AppConfig(retailers={'ballzy': RetailerConfig()})
        selected = []
        async def evaluate(p, *args, **kwargs):
            selected.append(p.style_code)
            if p.style_code == 'OLD' or len(selected) >= 8:
                raise asyncio.CancelledError()
            # A real stock worker may revise the listing while pricing is in
            # flight; preserve that behavior instead of resetting timestamps.
            db.conn.execute("UPDATE inventory_state SET revision=revision+1 WHERE product_key='CHANGED'")
            db.conn.commit()
            return [], False
        async def run():
            with patch('arb.inventory.create_scraper', return_value=AsyncMock()), \
                    patch('arb.scanner._evaluate_product', side_effect=evaluate):
                try:
                    await price_inventory(cfg, store, AsyncMock(), AsyncMock(), None,
                                          AsyncMock(), ['ballzy'])
                except asyncio.CancelledError:
                    pass
        asyncio.run(run())
        assert selected == ['CHANGED'] * 4 + ['OLD']
        # The newer revision remains dirty for the next priority turn.
        row = store.state('ballzy', 'https://ballzy.eu/CHANGED')
        assert row['revision'] > row['priced_revision']
    finally:
        db.close()


def test_fair_turn_respects_due_time_and_retailer_without_erasing_priority():
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        for code in ('OLD', 'PRIORITY', 'RETRY'):
            seed(store, code)
        other = seed(store, 'OTHER').model_copy(update={'retailer': 'teamsport'})
        store.catalog(other)
        db.conn.execute("UPDATE inventory_state SET bid_checked_at='2001-01-01',next_bid_at='',"
                        "priced_revision=revision")
        db.conn.execute("UPDATE inventory_state SET bid_checked_at='2000-01-01' WHERE product_key='OLD'")
        db.conn.execute("UPDATE inventory_state SET revision=revision+1,profitable=1 WHERE product_key='PRIORITY'")
        future = (datetime.now(timezone.utc)+timedelta(hours=1)).isoformat()
        db.conn.execute("UPDATE inventory_state SET bid_checked_at='1990-01-01',next_bid_at=? "
                        "WHERE product_key='RETRY'", (future,))
        db.conn.commit()
        assert store.due_bids('ballzy', 1, ['PRIORITY'])[0]['product_key'] == 'PRIORITY'
        fair = store.due_bids('ballzy', 10, ['PRIORITY'], fair=True)
        assert fair[0]['product_key'] == 'OLD'
        assert all(r['retailer'] == 'ballzy' and r['product_key'] != 'RETRY' for r in fair)
        assert store.state('ballzy', 'https://ballzy.eu/RETRY')['next_bid_at'] == future
    finally:
        db.close()
