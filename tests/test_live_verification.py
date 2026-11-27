"""Migration preservation, dashboard reads and bounded live-probe behaviour."""
from datetime import datetime,timedelta,timezone
import asyncio,json
from types import SimpleNamespace
import pytest
from arb.db import Database
from arb.inventory_store import InventoryStore
from arb.goat.operations import PacketOperations
from arb.live_verification import make_baseline,audit_baseline,dashboard_probe,provider_probes
from test_railway_runtime import runtime,server_for


def seed(path):
    db=Database(path);InventoryStore(db);PacketOperations(db)
    stamp=datetime.now(timezone.utc).isoformat()
    db.conn.execute('INSERT INTO retail_products(retailer,url,first_seen,price) VALUES (?,?,?,?)',('reede','https://example.test/a',stamp,10))
    db.conn.execute('INSERT INTO inventory_state(retailer,url,product_key) VALUES (?,?,?)',('reede','https://example.test/a','SKU'))
    db.conn.execute('INSERT INTO opportunities(key,first_alerted) VALUES (?,?)',('historic-alert',stamp))
    db.conn.execute('INSERT INTO api_requests VALUES (?)',(stamp,))
    db.conn.execute('INSERT INTO goat_api_requests VALUES (?,?)',(stamp,1))
    db.conn.commit();return db


def test_baseline_preserves_identities_while_live_prices_and_rows_change(tmp_path):
    db=seed(tmp_path/'state.db');baseline=make_baseline(db.conn)
    db.conn.execute('UPDATE retail_products SET price=20,last_seen=?',(datetime.now(timezone.utc).isoformat(),))
    db.conn.execute('INSERT INTO retail_products(retailer,url,first_seen) VALUES (?,?,?)',('reede','https://example.test/b','new'))
    db.conn.commit()
    result=audit_baseline(db.conn,baseline)
    assert all(x['preserved'] for x in result.values() if 'preserved' in x)
    db.conn.execute("DELETE FROM opportunities WHERE key='historic-alert'");db.conn.commit()
    assert not audit_baseline(db.conn,baseline)['opportunities']['preserved']
    db.close()


def test_budget_audit_allows_only_expired_rolling_reservations_to_disappear(tmp_path):
    db=seed(tmp_path/'state.db');at=datetime.now(timezone.utc)
    old=(at-timedelta(hours=30)).isoformat();fresh=(at-timedelta(hours=2)).isoformat()
    db.conn.execute('INSERT INTO api_requests VALUES (?)',(old,));db.conn.execute('INSERT INTO api_requests VALUES (?)',(fresh,));db.conn.commit()
    baseline=make_baseline(db.conn)
    db.conn.execute('DELETE FROM api_requests WHERE ts=?',(old,));db.conn.commit()
    assert audit_baseline(db.conn,baseline,at)['api_requests']['preserved']
    db.conn.execute('DELETE FROM api_requests WHERE ts=?',(fresh,));db.conn.commit()
    assert not audit_baseline(db.conn,baseline,at)['api_requests']['preserved']
    db.close()


def test_dashboard_probe_uses_authenticated_read_endpoints(runtime,monkeypatch):
    db=Database(runtime.cfg.db_file);InventoryStore(db);db.close()
    with server_for(runtime,monkeypatch) as server:
        result=dashboard_probe(server.server_port,'test-user','test-password')
    assert all(r['valid'] and r['http_status']==200 for r in result.values())
    assert not runtime.marker.exists()


def test_provider_probes_are_bounded_and_never_expose_secret_errors(runtime,monkeypatch):
    db=seed(runtime.cfg.db_file)
    db.conn.execute('INSERT INTO market_snapshots VALUES (?,?,?,?)',('v','product','2026-11-27',json.dumps({'highest_bid':10})))
    db.conn.execute('INSERT INTO goat_products VALUES (?,?,?,?)',('product',1,json.dumps({'slug':'slug'}),'2026-11-27'));db.conn.commit();db.close()
    calls=[]
    class Client:
        async def close(self):calls.append('closed')
    class Provider:
        async def get_market_data(self,product):
            calls.append('stockx');return {'v':SimpleNamespace(highest_bid=100)}
    class Packet(Client):
        def __init__(self,*args):pass
        async def alias_prices(self,slug):
            calls.append('packet');raise RuntimeError('private-api-key-must-not-leak')
    monkeypatch.setattr('arb.config.Secrets',lambda:SimpleNamespace(packet_api_key='private'))
    monkeypatch.setattr('arb.cli._build_stockx',lambda *args:(Client(),None,Provider()))
    monkeypatch.setattr('arb.goat.client.PacketClient',Packet)
    result=asyncio.run(provider_probes(runtime.cfg))
    assert result['stockx']['success'] and result['stockx']['with_bid']==1
    assert not result['packet_alias']['success']
    assert calls.count('stockx')==1 and calls.count('packet')==1
    assert 'private-api-key' not in json.dumps(result)
