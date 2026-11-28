"""Failed matched pages must not indefinitely outrank reachable stock work."""
import pytest

from arb import fixtures
from arb.db import Database
from arb.inventory_store import InventoryStore
from arb.models import GoatProduct, StockXProduct


@pytest.mark.parametrize('fair', [False, True])
@pytest.mark.parametrize('previously_profitable', [False, True])
def test_failed_matched_page_cannot_block_reachable_requested_stock(fair, previously_profitable):
    db = Database(':memory:')
    try:
        store = InventoryStore(db)
        reachable = fixtures.retail_products()[1]
        failed = reachable.model_copy(update={'url': reachable.url+'/failed', 'style_code': 'FAILED-001'})
        for p in (reachable, failed):
            store.catalog(p)
            db.put_goat_product('sku:'+p.style_code,
                GoatProduct(product_id=p.style_code, sku=p.style_code, slug='test-'+p.style_code))
            store.request_stock(store.state(p.retailer, p.url))
        # The reachable page has old real stock; the failed page has never
        # established stock and has both venue matches plus historical profit.
        store.detail(reachable, -1)
        store.request_stock(store.state(reachable.retailer, reachable.url))
        db.put_resolution(failed.style_code, StockXProduct(product_id='failed',
            style_id=failed.style_code, title='Failed page'), 1)
        store.stock_failed(failed.retailer, failed.url, 'UNKNOWN source', -1)
        db.conn.execute('UPDATE inventory_state SET profitable=? WHERE url=?',
                        (int(previously_profitable), failed.url)); db.conn.commit()
        failure_before = dict(store.state(failed.retailer, failed.url))
        assert store.due_stock('ballzy', 1, fair=fair)[0]['url'] == reachable.url
        assert dict(store.state(failed.retailer, failed.url)) == failure_before
        # Retried when reachable work has drained, with all error facts intact.
        store.detail(reachable, 21600)
        assert store.due_stock('ballzy', 1, fair=fair)[0]['url'] == failed.url
    finally:
        db.close()
