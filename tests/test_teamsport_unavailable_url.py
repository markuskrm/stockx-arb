"""Removed product URLs returning unrelated search data remain UNKNOWN."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

from arb import fixtures
from arb.config import AppConfig, RetailerConfig
from arb.db import Database
from arb.inventory import refresh_stock
from arb.inventory_store import InventoryStore
from arb.retailers.teamsport import TeamsportScraper


def test_search_result_page_backs_off_without_inventing_sellout_and_change_wakes_it():
    async def run():
        db = Database(':memory:')
        cfg = AppConfig(retailers={'teamsport': RetailerConfig()})
        store = InventoryStore(db)
        p = fixtures.retail_products()[1].model_copy(update={'retailer': 'teamsport'})
        store.catalog(p)
        scraper = TeamsportScraper(cfg.retailers['teamsport'], db)
        scraper.fetcher.get = AsyncMock(return_value='''<title>Otsingu tulemused: shoe</title>
            <script>{"jsonConfig":{"attributes":{"1":{"code":"size","options":[
            {"id":"2","label":"9","products":["other"]}]}}}}</script>''')
        try:
            at = datetime.now(timezone.utc)
            assert await refresh_stock('teamsport', cfg, store, scraper) == 0
            state = store.state(p.retailer, p.url)
            assert 'search results' in state['stock_error']
            assert state['stock_checked_at'] is None
            assert store.product(p.retailer, p.url).in_stock  # historical fact, not confirmed sellout
            assert (datetime.fromisoformat(state['next_stock_at'])-at).total_seconds() >= 6*3600
            store.catalog(p.model_copy(update={'price': p.price-10}))
            assert store.state(p.retailer, p.url)['next_stock_at'] == ''
            assert store.due_stock('teamsport', 1)
        finally:
            await scraper.close(); db.close()
    asyncio.run(run())
