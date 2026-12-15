"""Exercise credit efficiency without external requests or notifications."""
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from arb import fixtures
from arb.bid_cadence import followup_seconds, live_check_scheduled
from arb.discount_sweep import Sweep, command, fill_missing
from arb.goat.market import GoatMarket, packet_snapshot_key
from arb.goat.operations import OperatingBudgetDeferred, PacketOperations, packet_job, usage_summary
from arb.inventory_store import buy_signal
from arb.models import utcnow
from test_alias_sell_now import LiveAliasPacket
from test_packet_daily_operation import policy
from test_reverse import air_max, sx_origin
from test_sourcing import setup


def test_low_balance_still_rotates_across_products_and_guards_last_credits(setup):
    cfg, db, store = setup
    ops = PacketOperations(db)
    policy(db, daily=6000, catalog=1000)

    def remaining(value):
        db.kv_set("packet:remaining", json.dumps(dict(credits=value, observed_at=utcnow().isoformat())))

    @packet_job("Live inventory")
    async def run():
        remaining(100)
        for i in range(2):
            ops.finish(ops.begin('/v1/alias/search', 'discovery', str(i), 1), 200)
        with pytest.raises(OperatingBudgetDeferred):
            ops.begin('/v1/alias/search', 'discovery', 'another', 1)
        for i in range(3):
            ops.finish(ops.begin('/v1/alias/prices', 'refresh', 'shoe-' + str(i), 1), 200)
        with pytest.raises(OperatingBudgetDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'fourth', 1)
        db.conn.execute('UPDATE packet_usage SET started_at=?', ((utcnow()-timedelta(minutes=6)).isoformat(),))
        db.conn.commit()
        remaining(9)
        ops.begin('/v1/alias/prices', 'refresh', 'fourth', 1)
        with pytest.raises(OperatingBudgetDeferred):
            ops.begin('/v1/alias/prices', 'refresh', 'fifth', 1)
        ops.begin('/v1/alias/prices', 'confirmation', 'hot', 1)
        remaining(2000)
        ops.begin('/v1/alias/prices', 'refresh', 'fifth', 1)
    asyncio.run(run())


def test_cadence_only_backs_off_delivered_duplicates_and_resets(setup):
    cfg, db, store = setup
    opp = air_max(cfg, db)
    p = opp.retail
    store.detail(p, 3600)
    item = store.state(p.retailer, p.url)

    def check(error=None):
        return followup_seconds(cfg, db, item, [opp], False, error, 300)

    assert [check() for _ in range(4)] == [300]*4
    db.record_alert(opp.key, 12, True, opp.model_dump_json())
    assert [check() for _ in range(5)] == [300, 300, 600, 600, 900]
    store.priced(item, 'available', None, 900, True)
    assert not live_check_scheduled(db, [opp])
    db.kv_set('scanner_heartbeat', utcnow().isoformat())
    assert live_check_scheduled(db, [opp])
    q = opp.goat.quote
    db.put_goat_snapshot(packet_snapshot_key(opp.goat.product.product_id),
                         [q, q.model_copy(update={'size': '12'})], {})
    assert check() == 300
    assert check() == 300 and check() == 600
    p.price -= 1
    assert check() == 300
    assert check() == 300 and check() == 600
    store.detail(p, 3600)
    assert not live_check_scheduled(db, [opp])
    assert store.due_bids(p.retailer, 1)[0]['signal'] == 'price_drop'
    assert check('failed') == 300
    assert check() == 300


def test_size_drop_and_restock_outrank_ordinary_checks_and_survive_failure(setup):
    cfg, db, store = setup
    shoe, other = fixtures.retail_products()[:2]
    for p in (shoe, other):
        store.detail(p, 3600)
        store.priced(store.state(p.retailer, p.url), 'no_offer', None, 0)
    reduced = other.model_copy(deep=True)
    reduced.sizes[0].price = 89
    assert buy_signal(other, reduced) == 'price_drop'
    assert buy_signal(reduced, other) is None
    store.detail(reduced, 3600)
    item = store.due_bids('ballzy', 1)[0]
    assert item['url'] == other.url and item['signal'] == 'price_drop'
    store.priced(item, 'unavailable', 'deferred', 0)
    assert store.due_bids('ballzy', 1)[0]['signal'] == 'price_drop'
    store.priced(item, 'no_offer', None, 3600)
    shoe.sizes[-1].in_stock = True
    store.detail(shoe, 3600)
    assert store.due_bids('ballzy', 1)[0]['signal'] == 'restock'


def test_missing_signal_never_promotes_stock_errors_over_known_books(setup):
    cfg, db, store = setup
    broken, known = fixtures.retail_products()[:2]
    for p in (broken, known):
        store.detail(p, 3600)
        store.priced(store.state(p.retailer, p.url), 'no_offer', None, 0)
    store.stock_failed('ballzy', broken.url, 'offline', 600)
    assert store.due_bids('ballzy', 1)[0]['url'] == known.url
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)
    assert asyncio.run(goat.resolve(None, [known.style_code]))
    [next_book] = store.due_bids('ballzy', 1)
    assert next_book['signal'] is None and next_book['url'] == known.url
    assert store.due_bids('ballzy', 1, fair=True)[0]['url'] == broken.url


def test_previous_eu_skips_requeued_once_without_making_stock_claims(setup):
    cfg, db, store = setup
    opp = air_max(cfg, db)
    p = opp.retail
    p.retailer = 'sportland'
    store.detail(p, 3600)
    db.put_goat_product('sku:' + p.style_code, opp.goat.product)
    item = store.state(p.retailer, p.url)
    store.priced(item, 'size_unverified', None, 3600)
    store.wake_unpriced_books()
    [retry] = store.due_bids('sportland', 1)
    assert retry['stock_checked_at'] == item['stock_checked_at']
    store.priced(retry, 'size_unverified', None, 3600)
    store.wake_unpriced_books()
    assert not store.due_bids('sportland', 1)


def test_restock_bypasses_old_empty_book_and_shares_new_read(setup):
    cfg, db, store = setup
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)

    async def run():
        gp = await goat.resolve(None, ['KJ1033'])
        db.put_goat_snapshot(packet_snapshot_key(gp.product_id), [], {})
        db.conn.execute('UPDATE goat_snapshots SET fetched_at=?', ((utcnow()-timedelta(hours=2)).isoformat(),))
        db.conn.commit()
        assert await goat.quotes(gp, 30) == ([], False)
        goat.inventory_signal = True
        assert (await goat.quotes(gp, 30))[0]
        assert (await goat.quotes(gp, 30))[0]
        assert fake.price_calls == 1
    asyncio.run(run())


def test_sweep_cache_only_freight_and_no_permanent_discount(setup, capsys):
    cfg, db, store = setup
    p = fixtures.retail_products()[0]
    store.detail(p, 3600)
    args = SimpleNamespace(config=None, retailer='ballzy', discount_pct=38, refresh=False)
    with patch('arb.config.load_config', return_value=cfg), patch('arb.cli._build_goat') as client:
        assert asyncio.run(command(args)) == 0
        client.assert_not_called()
    report = json.loads(capsys.readouterr().out)
    assert report['pairs'] and all(row['cost_eur'] == 50.97 for row in report['pairs'])
    assert all(row['eu'] != '45' for row in report['pairs'])
    assert store.product(p.retailer, p.url).landed_cost == 79
    assert Sweep(cfg, .62).estimates(db.conn, 'sportland') == []


def test_refresh_shared_cache_and_skip_unrelated_retailers(setup):
    cfg, db, store = setup
    other, p = fixtures.retail_products()[:2]
    other.retailer = 'sportland'
    store.detail(other, 3600)
    store.detail(p, 3600)
    fake = LiveAliasPacket()
    goat = GoatMarket(fake, db, cfg.goat)
    assert asyncio.run(fill_missing(cfg, db, goat, 'ballzy', .8)) == 1
    assert asyncio.run(fill_missing(cfg, db, goat, 'ballzy', .6)) == 0
    assert fake.price_calls == fake.searches == 1


def test_yield_uses_completed_charges_and_unique_first_pairs(setup):
    cfg, db, store = setup
    ops = PacketOperations(db)
    opp = air_max(cfg, db)
    assert usage_summary(db.conn)['efficiency']['pairs_per_1000'] is None
    for key in [opp.key, opp.key, "another-store"]:
        db.record_alert(key, 12, True, opp.model_dump_json())
    db.record_alert(opp.key, 5, True, sx_origin(cfg, db).model_dump_json())
    for status in (200, 200, 429):
        ops.finish(ops.begin('/v1/alias/prices', 'refresh', 'shoe', 1), status)
    ops.begin('/v1/alias/prices', 'refresh', 'pending', 1)
    assert usage_summary(db.conn)['efficiency']['realized_profit_eur'] is None
    for venue in ("alias", "stockx"):
        db.record_sale(retailer="ballzy", style_code=None, title=None, size_label=None, variant_id=None,
                       paid_eur=100, bid_eur=200, payout_eur=117, predicted_payout=140, venue=venue)
    assert usage_summary(db.conn)['efficiency'] == dict(completed_credits=2, products_priced=1,
        new_pairs=1, pairs_per_1000=500, sales=1, realized_profit_eur=17)
