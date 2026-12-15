"""No external calls. Protect viable sell-now routes and account for paid failures."""
import asyncio
import copy
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from arb import fixtures
from arb.config import RetailerConfig
from arb.db import Database
from arb.goat.client import PacketResponseError
from arb.goat.market import packet_snapshot_key
from arb.goat.operations import PacketOperations, packet_job, usage_summary
from arb.inventory import ObservedGoat, price_inventory, requires_size_chart
from arb.inventory_store import InventoryStore
from arb.models import RetailSize, utcnow
from arb.reverse import watch_only
from arb.reverse_market import refresh
from arb.reverse_search import Search
from arb.sourcing_plan import Inputs
from arb.stockx.catalog import CatalogResolver
from arb.stockx.market import FixtureProvider
from test_alias_sell_now import LiveAliasPacket
from test_goat_credit_efficiency import setup
from test_packet_contract import SLUG, VALID
from test_packet_unknown_cooldown import make_client
from test_reverse import air_max


def expire(db, key):
    state = json.loads(db.kv_get(key))
    at = (utcnow()-timedelta(seconds=1)).isoformat()
    state.update(retry_at=at, confirmation_retry_at=at)
    db.kv_set(key, json.dumps(state))


def test_repeated_bad_response_backoff_and_priority_confirmation(setup):
    db, _, _ = setup
    calls = []
    data = copy.deepcopy(VALID)
    data['availability'][0]['variant']['region_id'] = '1'

    async def run():
        client = await make_client(db, calls, data)
        key = client._unknown_price_key(SLUG)
        try:
            for i, minutes in enumerate((15,30,60,120,240,240)):
                if i:
                    expire(db, key)
                with pytest.raises(PacketResponseError):
                    await client.alias_prices(SLUG)
                state = json.loads(db.kv_get(key))
                assert (datetime.fromisoformat(state['retry_at']) -
                        datetime.fromisoformat(state['observed_at'])) == timedelta(minutes=minutes)
            assert len(calls) == 6
            state['confirmation_retry_at'] = (utcnow()-timedelta(seconds=1)).isoformat()
            db.kv_set(key, json.dumps(state))
            with pytest.raises(PacketResponseError, match="UNKNOWN"):
                await client.alias_prices(SLUG)
            assert len(calls) == 6
            data.update(copy.deepcopy(VALID))
            with client.confirmation():
                assert (await client.alias_prices(SLUG))['availability']
            assert len(calls) == 7 and db.kv_get(key) == ''
            data['availability'][0]['variant']['region_id'] = '1'
            for _ in range(3):
                with pytest.raises(PacketResponseError):
                    await client.alias_prices(SLUG)
                assert json.loads(db.kv_get(key))['failures'] == 1
                expire(db, key)
        finally:
            await client.close()
    asyncio.run(run())


def test_unmappable_eu_size_collects_bids_without_alerting_or_caching_a_miss(setup):
    db,cfg,p = setup
    cfg.retailers = {'sportland':RetailerConfig()}
    p.retailer = 'sportland'
    p.sizes = [RetailSize(label='42',system='EU')]
    store = InventoryStore(db)
    store.detail(p,3600)
    fake = LiveAliasPacket()
    goat = ObservedGoat(fake,db,cfg.goat)
    resolver = AsyncMock()
    resolver.resolve.return_value = (None,0)
    with patch('arb.inventory.create_scraper',return_value=AsyncMock()):
        asyncio.run(price_inventory(cfg,store,resolver,AsyncMock(),goat,AsyncMock(),['sportland'],once=True))
    resolver.resolve.assert_awaited_once()
    assert fake.searches == fake.price_calls == 1
    gp = db.get_goat_product("sku:"+p.style_code,7)[0]
    assert db.get_goat_snapshot(packet_snapshot_key(gp.product_id),1)
    assert not db.conn.execute("SELECT 1 FROM opportunities").fetchone()
    assert store.state('sportland',p.url)['goat_status'] == 'size_unverified'
    db.conn.execute("UPDATE inventory_state SET next_bid_at=''")
    db.conn.commit()
    # With a real chart the same EU-only listing must still reach a profitable bid.
    scraper = AsyncMock()
    scraper.enrich.return_value = p
    notify = AsyncMock()
    notify.send.return_value = True
    with patch('arb.inventory.create_scraper', return_value=scraper):
        asyncio.run(price_inventory(cfg,store,CatalogResolver(None, db,3),
            FixtureProvider(fixtures.market_data()),goat,notify,['sportland'],once=True))
    assert fake.price_calls == 1
    notify.send.assert_awaited_once()


@pytest.mark.parametrize('size', [RetailSize(label='42',us_size='8.5'), RetailSize(label='42',ean='1234567890123'),
                                  RetailSize(label='M',system='LETTER'), RetailSize(label='9',system='US')])
def test_direct_size_or_mapping_stays_eligible(size,setup):
    _,cfg,p = setup
    p.retailer = 'sportland'
    p.sizes = [RetailSize(label='42')]
    assert requires_size_chart(p,cfg)
    assert not requires_size_chart(p,SimpleNamespace(alias_size_links=[SimpleNamespace(sku=p.style_code)]))
    p.sizes.append(size)
    assert not requires_size_chart(p,cfg)


def test_reverse_shares_five_minute_watch_but_refreshes_for_spare_stock(setup):
    db,cfg,_ = setup
    opp = air_max(cfg,db)
    key = packet_snapshot_key(opp.goat.product.product_id)
    db.conn.execute("UPDATE goat_snapshots SET fetched_at=? WHERE goat_product_id=?",
                    ((utcnow()-timedelta(minutes=3)).isoformat(),key))
    db.conn.commit()
    goat = Mock(active=True)
    goat.quotes = AsyncMock(return_value=([opp.goat.quote],True))
    search = Search(products=[opp.retail])
    assert watch_only([opp],search,Inputs())
    demand = asyncio.run(refresh(cfg,db,None,None,goat,[opp],watch_only=True))
    assert demand.target.quotes
    goat.quotes.assert_not_awaited()
    search.pickups[opp.retail.url] = (utcnow(),{'45':{'Ballzy Ice':1,'Ballzy Ülemiste':1}}, {})
    assert not watch_only([opp],search,Inputs())
    asyncio.run(refresh(cfg,db,None,None,goat,[opp]))
    goat.quotes.assert_awaited_once()
    search.pickups.clear()
    search.products.append(opp.retail.model_copy(update={'retailer':'kickz'}))
    assert not watch_only([opp],search,Inputs())


def test_upgrade_history_balance_and_task_attribution():
    db = Database(':memory:')
    try:
        db.conn.execute("CREATE TABLE packet_reuse(day TEXT,purpose TEXT,count INTEGER)")
        db.conn.execute("""CREATE TABLE packet_usage (
            id INTEGER PRIMARY KEY,started_at TEXT NOT NULL,completed_at TEXT,
            endpoint TEXT NOT NULL,purpose TEXT NOT NULL,identity TEXT,
            estimated_credits REAL NOT NULL,status INTEGER,remaining_credits REAL,error_kind TEXT)""")
        db.conn.execute("INSERT INTO packet_usage VALUES (1,?,?,'/v1/alias/prices','refresh','old',1,200,500,null)",
                        (utcnow().isoformat(),utcnow().isoformat()))
        assert usage_summary(db.conn)['by_worker'][0]['worker']=='Before tracking'
        ops = PacketOperations(db)
        async def record(identity):
            await asyncio.sleep(0)
            return ops.begin('/v1/alias/prices','refresh',identity,1)
        async def run():
            return await asyncio.gather(packet_job('Live inventory')(record)('one'),
                                        packet_job('Reverse sourcing')(record)('two'))
        a,b = asyncio.run(run())
        ops.finish(a,200,499)
        ops.finish(b,200,450,'invalid_response')
        failed = ops.begin('/v1/yahoo/fx','fx','',.5)
        ops.finish(failed,404)
        stats = usage_summary(db.conn)
        assert stats['credits_24h']==3 and stats['unusable_credits']==1
        assert stats['unreconciled_drop']==48
        assert {r['worker'] for r in stats['by_worker']} == {'Live inventory','Reverse sourcing','Before tracking'}
        assert db.conn.execute('SELECT job FROM packet_usage WHERE id=?',(failed,)).fetchone()[0]=='Other'
    finally:
        db.close()
