import asyncio
from threading import Event

import pytest

from arb import ghost_worker
from arb.ghost_inventory import load, save


def worker(tmp_path):
    instance = ghost_worker.GhostWorker(tmp_path / 'state.db', tmp_path, tmp_path / 'scanner.enabled', Event())
    instance.directory.mkdir()
    return instance


def test_relay_authentication_and_stock_only_payload(tmp_path):
    instance = worker(tmp_path)
    (instance.directory / 'relay.token').write_text('x' * 40, encoding='ascii')
    assert not instance.authorized('Bearer wrong')
    assert instance.authorized('Bearer ' + 'x' * 40)
    assert instance.sync({'listings': [['sportland:abc', 'StockX', 120, 'LISTED'],
                                      ['ballzy:def', 'Alias', 149, 'DELISTED']]}) == {
        'enabled': False, 'board': None,
    }
    with pytest.raises(ValueError):
        instance.sync({'listings': [['invalid']]})
    assert load(instance.controls, []) == [['sportland:abc', 'StockX', 120, 'LISTED']]


def test_outbox_records_success_and_retries_failed_delivery(tmp_path, monkeypatch):
    instance = worker(tmp_path)
    delivered = []

    class Discord:
        def __init__(self, _):
            pass

        async def send(self, text):
            delivered.append(text)
            return 'STOCK LOST' in text

        async def close(self):
            pass

    events = [{'notify': True, 'delivered': False, 'cells': ['t', 'Pair', 'sku', '42', kind, 'detail']}
              for kind in ('STOCK LOST', 'PRICE RISK')]
    save(instance.state, {'changes': events})
    monkeypatch.setattr(ghost_worker, 'DiscordNotifier', Discord)
    assert asyncio.run(instance.deliver({'changes': events})) == 1
    assert [event['delivered'] for event in load(instance.state, {})['changes']] == [True, False]
    assert asyncio.run(instance.deliver({'changes': events})) == 0
    assert len(delivered) == 3
