"""Paid GOAT reads and shop page checks go where an alert could come from."""
import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from arb import fixtures
from arb.goat.market import GoatMarket, packet_snapshot_key
from arb.goat.operations import OperatingBudgetDeferred, PacketOperations, packet_job, runway
from arb.inventory_schedule import background_stock_wait, cached_market_wait, near_profit
from arb.models import MarketData
from arb.scanner import _market_ttl_minutes
from test_alias_sell_now import LiveAliasPacket
from test_inventory_cache_schedule import cold
from test_packet_daily_operation import policy

DAY = 1440


def ago(**delta):
    return (datetime.now(timezone.utc) - timedelta(**delta)).isoformat()


def age_book(db, key, **delta):
    """Pretend the last read and the last counted empty read happened earlier."""
    db.conn.execute('UPDATE goat_snapshots SET fetched_at=? WHERE goat_product_id=?', (ago(**delta), key))
    db.conn.execute('UPDATE goat_empty_books SET counted_at=? WHERE goat_product_id=?', (ago(**delta), key))
    db.conn.commit()


def bid(db, amount, minutes=1):
    variant = db.get_variants(fixtures.FIX_PRODUCT_ID_2)
    for v in variant:
        db.put_market_data(fixtures.FIX_PRODUCT_ID_2, MarketData(variant_id=v.variant_id, currency='EUR',
            highest_bid=amount, fetched_at=datetime.now(timezone.utc) - timedelta(minutes=minutes)))


def test_empty_books_back_off_and_any_bid_resets_them(cold):
    cfg, db, p, _ = cold
    key = packet_snapshot_key('999')
    assert db.empty_book_minutes(key, DAY) == DAY
    for expected in (1, 3, 7, 7):
        db.put_goat_snapshot(key, [], {})
        assert db.empty_book_minutes(key, DAY) == expected * DAY
        db.put_goat_snapshot(key, [], {})       # a second read the same day adds nothing
        assert db.empty_book_minutes(key, DAY) == expected * DAY
        age_book(db, key, days=expected)

    async def quotes():
        goat = GoatMarket(LiveAliasPacket(), db, cfg.goat)
        return await goat.quotes(await goat.resolve(None, ['KJ1033']), -1)
    found, _ = asyncio.run(quotes())
    assert found
    db.put_goat_snapshot(key, found, {})
    db.put_goat_snapshot(key, [], {})
    assert db.empty_book_minutes(key, DAY) == DAY


def test_empty_read_from_before_the_update_counts_as_the_first(cold):
    _, db, _, _ = cold
    key = packet_snapshot_key('123')
    db.conn.execute('DELETE FROM goat_empty_books')
    age_book(db, key, days=1)
    db.put_goat_snapshot(key, [], {})
    assert db.empty_book_minutes(key, DAY) == 3 * DAY


@pytest.mark.parametrize('wake', [None, 'inventory_signal', 'new_listing'])
def test_price_drop_restock_or_new_listing_reads_a_backed_off_book(cold, wake):
    cfg, db, _, _ = cold
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)

    async def run():
        gp = await goat.resolve(None, ['KJ1033'])
        key = packet_snapshot_key(gp.product_id)
        db.put_goat_snapshot(key, [], {})
        db.conn.execute('UPDATE goat_empty_books SET streak=3 WHERE goat_product_id=?', (key,))
        age_book(db, key, days=2)
        if wake:
            setattr(goat, wake, True)
        return (await goat.quotes(gp, 30))[0]
    assert bool(asyncio.run(run())) == bool(wake)
    assert fake.price_calls == (1 if wake else 0)


def test_sourcing_stops_first_when_the_balance_is_low(cold):
    _, db, _, _ = cold
    ops = PacketOperations(db)
    policy(db, daily=6000, catalog=1000)

    def ask(job, balance, purpose='refresh'):
        db.kv_set('packet:remaining', json.dumps(dict(credits=balance, observed_at=ago(minutes=1))))

        @packet_job(job)
        async def one():
            return ops.begin('/v1/alias/prices', purpose, job + str(balance) + purpose, 1)
        return asyncio.run(one())
    assert ask('Sourcing board', 5000)
    for job in ('Sourcing board', 'Reverse sourcing'):
        with pytest.raises(OperatingBudgetDeferred, match='sourcing paused'):
            ask(job, 900)
    assert ask('Live inventory', 900)
    assert ask('Sourcing board', 900, 'confirmation')


def test_runway_uses_full_days_and_reports_an_empty_account():
    now = datetime(2026, 12, 23, 12, tzinfo=timezone.utc)
    daily = [dict(day='2026-12-%d' % d, credits=c) for d, c in ((19, 9000), (20, 1000), (21, 2000), (22, 3000), (23, 5))]
    left = dict(credits=4000, observed_at='2026-12-23T00:00:00+00:00')
    assert runway(left, daily, '', now) == dict(out_of_credits=False, per_day=2000, days=2.0,
                                                runs_out_at='2026-12-25T00:00:00+00:00')
    empty = json.dumps(dict(status=426, reason='out_of_credits'))
    assert runway(left, daily, empty, now) == dict(out_of_credits=True, per_day=2000)
    assert runway(None, [], None, now) == dict(out_of_credits=False, per_day=None)


def test_stock_checks_follow_the_distance_from_profit(cold):
    cfg, db, p, _ = cold
    fees = 40       # enough above the price to clear StockX fees and shipping
    bid(db, p.landed_cost + fees)
    assert near_profit(p, cfg, db)
    assert background_stock_wait(p, cfg, db) == cfg.inventory.near_refresh_minutes * 60
    sold_out = p.model_copy(update={'sizes': [s.model_copy(update={'in_stock': False}) for s in p.sizes]})
    assert not near_profit(sold_out, cfg, db)
    # A good bid on a sold-out size keeps the page on the six-hour round.
    assert background_stock_wait(sold_out, cfg, db) == cfg.inventory.cold_stock_refresh_minutes * 60
    bid(db, 5)
    assert background_stock_wait(p, cfg, db) == cfg.inventory.idle_stock_refresh_minutes * 60


def test_unrefreshable_goat_prices_do_not_keep_pages_on_hourly_checks(cold):
    cfg, db, p, _ = cold
    age_book(db, packet_snapshot_key('123'), days=2)
    assert background_stock_wait(p, cfg, db) == 3600
    db.kv_set('packet:last_error', json.dumps(dict(status=426, reason='out_of_credits')))
    assert background_stock_wait(p, cfg, db) == cfg.inventory.idle_stock_refresh_minutes * 60


def test_near_profit_bids_refresh_fast_until_the_stockx_budget_is_tight(cold):
    cfg, db, _, _ = cold
    db.put_watch('near', cfg.filters.min_profit_eur - cfg.inventory.near_profit_eur)
    assert _market_ttl_minutes(db, 'near', cfg) == cfg.stockx.refresh_minutes_warm
    cfg.inventory.enabled = True
    assert _market_ttl_minutes(db, 'near', cfg) == cfg.inventory.near_refresh_minutes
    db.put_watch('far', cfg.filters.min_profit_eur - cfg.inventory.near_profit_eur - 1)
    assert _market_ttl_minutes(db, 'far', cfg) == cfg.stockx.refresh_minutes_warm
    cfg.stockx.daily_request_budget = 0
    assert _market_ttl_minutes(db, 'near', cfg) == cfg.stockx.refresh_minutes_warm


def test_a_due_near_profit_page_is_checked_before_older_pages(cold):
    _, db, p, store = cold
    old = p.model_copy(update={'url': 'https://ballzy.eu/older'})
    store.catalog(old); store.detail(old, 3600)
    for url, checked, due in ((p.url, 11, 1), (old.url, 600, 240)):
        db.conn.execute('UPDATE inventory_state SET stock_checked_at=?, next_stock_at=? WHERE url=?',
                        (ago(minutes=checked), ago(minutes=due), url))
    db.conn.commit()
    assert [r['url'] for r in store.due_stock('ballzy', 1)] == [p.url]
    assert [r['url'] for r in store.due_stock('ballzy', 1, fair=True)] == [old.url]


def test_an_uncertain_stockx_match_is_not_checked_hourly(cold):
    cfg, db, p, _ = cold
    db.conn.execute('UPDATE stockx_products SET confidence=0.5, resolved_at=?', (ago(days=30),)); db.conn.commit()
    assert background_stock_wait(p, cfg, db) == cfg.inventory.idle_stock_refresh_minutes * 60
    # Its GOAT miss may belong to another shoe, so ours still needs a lookup.
    db.conn.execute('DELETE FROM goat_products')
    db.put_goat_product(fixtures.FIX_PRODUCT_ID_2, None)
    assert cached_market_wait(p, cfg, db) is None
