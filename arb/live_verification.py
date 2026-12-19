"""Bounded live verification: existing data, authenticated dashboard and provider reads."""
from contextlib import closing
from datetime import datetime,timedelta,timezone
import asyncio,base64,hashlib,http.client,json,os,sqlite3,threading,time
from pathlib import Path
from .goat.operations import packet_job

# Only immutable identities/history are compared; live prices and stock may change.
IDENTITIES={'retail_products':['retailer','url','first_seen'],
            'inventory_state':['retailer','url'],
            'opportunities':['key','first_alerted'],
            'sales':['id','sold_at','paid_eur','payout_eur','predicted_payout','venue'],
            'packet_usage':['id','started_at','endpoint','purpose','estimated_credits','status']}

def row_digest(rows):
    digest=hashlib.sha256();count=0
    for row in rows:
        digest.update(json.dumps(list(row),separators=(',',':'),ensure_ascii=True).encode()+b'\n');count+=1
    return {'count':count,'sha256':digest.hexdigest()}

def make_baseline(conn):
    result={'identities':{},'accounting':{},'inventory_sizes':conn.execute('SELECT count(*) FROM inventory_sizes').fetchone()[0]}
    for table,columns in IDENTITIES.items():
        maximum=conn.execute('SELECT coalesce(max(rowid),0) FROM '+table).fetchone()[0]
        rows=conn.execute('SELECT '+','.join(columns)+' FROM '+table+' WHERE rowid<=? ORDER BY rowid',(maximum,))
        result['identities'][table]={'max_rowid':maximum,**row_digest(rows)}
    for table,columns in [('api_requests','ts'),('goat_api_requests','ts,cost')]:
        latest=conn.execute('SELECT max(ts) FROM '+table).fetchone()[0]
        buckets={}
        for (hour,) in conn.execute('SELECT distinct substr(ts,1,13) FROM '+table):
            rows=conn.execute('SELECT '+columns+' FROM '+table+' WHERE substr(ts,1,13)=? ORDER BY '+columns,(hour,))
            buckets[hour]=row_digest(rows)
        result['accounting'][table]={'latest':latest,'buckets':buckets}
    return result

def audit_baseline(conn,baseline,at=None):
    at=at or datetime.now(timezone.utc)
    result={}
    for table,expected in baseline['identities'].items():
        rows=conn.execute('SELECT '+','.join(IDENTITIES[table])+' FROM '+table+' WHERE rowid<=? ORDER BY rowid',(expected['max_rowid'],))
        observed=row_digest(rows)
        result[table]={'expected':expected['count'],'observed':observed['count'],'preserved':observed['sha256']==expected['sha256']}
    floor=(at-timedelta(hours=24)).replace(minute=0,second=0,microsecond=0)+timedelta(hours=1)
    for table,columns in [('api_requests','ts'),('goat_api_requests','ts,cost')]:
        spec=baseline['accounting'][table];checks=[];count=0
        for hour,expected in spec['buckets'].items():
            if hour<floor.isoformat()[:13]:continue # Expired rolling-budget reservations are legitimately pruned.
            rows=conn.execute('SELECT '+columns+' FROM '+table+' WHERE substr(ts,1,13)=? AND ts<=? ORDER BY '+columns,(hour,spec['latest']))
            observed=row_digest(rows);checks.append(observed['sha256']==expected['sha256']);count+=observed['count']
        result[table]={'preserved':all(checks),'checked_hours':len(checks),'retained_requests':count}
    result['inventory_sizes']={'baseline':baseline['inventory_sizes'],'current':conn.execute('SELECT count(*) FROM inventory_sizes').fetchone()[0],
                               'note':'Mutable live size observations; identities and accounting are checked separately'}
    return result

def dashboard_probe(port,username,password):
    auth='Basic '+base64.b64encode((username+':'+password).encode()).decode()
    result={}
    for path in ('/api/runtime','/api/stats','/api/inventory?limit=1','/sportland'):
        conn=http.client.HTTPConnection('127.0.0.1',port,timeout=30)
        try:
            conn.request('GET',path,headers={'Authorization':auth})
            response=conn.getresponse()
            if path=='/sportland':
                markup=response.read()
                result[path]={'http_status':response.status,
                              'valid':response.status==200 and b'Sportland Estonia' in markup and b'<table>' in markup,
                              'rows':markup.count(b'<tr><td><a ')}
                continue
            body=json.loads(response.read())
            valid=response.status==200 and not body.get('error')
            if path=='/api/stats':valid=valid and all(key in body for key in ('scanner','coverage','alerts'))
            if path.startswith('/api/inventory'):valid=valid and isinstance(body.get('summary'),list)
            result[path]={'http_status':response.status,'valid':bool(valid)}
        finally:conn.close()
    return result

@packet_job("Provider verification")
async def provider_probes(cfg):
    from .config import Secrets
    from .db import Database
    from .cli import _build_stockx
    from .goat.client import PacketClient
    result={};db=Database(cfg.db_file);secrets=Secrets();client=None;packet=None
    try:
        row=db.conn.execute('SELECT product_id FROM market_snapshots WHERE json_extract(data_json,\'$.highest_bid\')>0 ORDER BY fetched_at DESC LIMIT 1').fetchone()
        try:
            if not row:raise ValueError('No known matched StockX sample')
            client,_,provider=_build_stockx(cfg,secrets,db)
            quotes=await provider.get_market_data(row[0])
            result['stockx']={'checked_at':datetime.now(timezone.utc).isoformat(),'source':'official_live_api',
                              'variants':len(quotes),'with_bid':sum(q.highest_bid is not None and q.highest_bid>0 for q in quotes.values()),'success':bool(quotes)}
        except Exception as error:result['stockx']={'success':False,'error_type':type(error).__name__,'http_status':getattr(error,'status',None)}
        try:
            row=db.conn.execute('SELECT product_json FROM goat_products WHERE found=1 ORDER BY resolved_at DESC LIMIT 1').fetchone()
            if not row:raise ValueError('No known matched Alias sample')
            slug=json.loads(row[0])['slug']
            packet=PacketClient(secrets.packet_api_key,db,cfg.goat)
            raw=await packet.alias_prices(slug)
            rows=raw['availability']
            result['packet_alias']={'checked_at':raw.fetched_at.isoformat(),'source':'validated_live_alias_prices','region_id':'2',
                                    'sizes':len(rows),'with_bid':sum(int(r.get('highest_offer_cents') or 0)>0 for r in rows),'success':True}
        except Exception as error:result['packet_alias']={'success':False,'error_type':type(error).__name__,'http_status':getattr(error,'status',None)}
    finally:
        if client is not None:await client.close()
        if packet is not None:await packet.close()
        db.close()
    return result

def run_verification(runtime,port):
    report_path=runtime.directory/'live-verification.json'
    session_start = datetime.now(timezone.utc).isoformat()
    while not runtime.stopping.wait(10):
        if runtime.importing or not runtime.imported.exists() or not runtime.marker.exists():continue
        try:
            report={'checked_at':datetime.now(timezone.utc).isoformat()}
            baseline=json.loads(os.environ['ARB_MIGRATION_BASELINE'])
            with closing(sqlite3.connect(runtime.cfg.db_file.as_uri()+'?mode=ro',uri=True)) as conn:
                conn.row_factory=sqlite3.Row
                report['preservation']=audit_baseline(conn,baseline)
                from .inventory_store import inventory_summary
                report['inventory']=inventory_summary(conn)
                from .goat.operations import usage_summary
                usage=usage_summary(conn)
                report['packet_accounting']={key:usage.get(key) for key in ('credits_24h','remaining','provider_pause_until','last_price_success_at','by_endpoint_and_purpose')}
                report['packet_accounting']['pilot_phase']=(usage.get('pilot') or {}).get('phase')
                from .goat.budget import sweep_evidence, SWEEP_RELEASE
                account = usage.get('operating') or {}
                report['packet_accounting']['shared_budget'] = account
                # Passive verification only. No credit exceptions during rotation.
                if account.get('authority_verified'):
                    auth = conn.execute("""SELECT status,completed_at FROM packet_usage
                        WHERE started_at>=? AND (status BETWEEN 200 AND 299 OR status IN (401,403))
                        ORDER BY id DESC LIMIT 1""", (session_start,)).fetchone()
                    report['packet_accounting']['session_auth'] = (
                        {'http_status': auth[0], 'observed_at': auth[1]} if auth else None)
                if account.get('sweep_hold') and datetime.now(timezone.utc) < SWEEP_RELEASE:
                    report['packet_accounting']['sweep_audit'] = sweep_evidence(conn)
                report['packet_accounting']['jobs'] = [
                    {'job': item['worker'], 'credits': round(item['credits'], 3)}
                    for item in usage.get('by_worker', [])[:15]]
                report['retailers']={name:{key:(conn.execute('SELECT v FROM kv WHERE k=?',(f'scan_{key}:{name}',)).fetchone() or [None])[0]
                    for key in ('status','finished')} for name,rc in runtime.cfg.retailers.items() if rc.enabled}
            report['dashboard']=dashboard_probe(port,os.environ['DASHBOARD_USERNAME'],os.environ['DASHBOARD_PASSWORD'])
            previous=json.loads(report_path.read_text()) if report_path.exists() else {}
            last=previous.get('provider_attempted_at')
            providers=previous.get('providers',{})
            complete=all(providers.get(name,{}).get('success') for name in ('stockx','packet_alias'))
            attempts=previous.get('provider_attempts',0)
            if not complete and attempts<3 and (not last or (datetime.now(timezone.utc)-datetime.fromisoformat(last)).total_seconds()>=900):
                # One bounded read per provider, through normal shared pacing/budgets. No notifier.
                report['provider_attempted_at']=datetime.now(timezone.utc).isoformat()
                report['provider_attempts']=attempts+1
                report_path.write_text(json.dumps(report),encoding='utf-8')
                report['providers']=asyncio.run(provider_probes(runtime.cfg))
            else:
                report['provider_attempted_at']=last;report['provider_attempts']=attempts;report['providers']=providers
            report_path.write_text(json.dumps(report),encoding='utf-8');os.chmod(report_path,0o600)
            print('LIVE_VERIFICATION '+json.dumps(report,separators=(',',':')),flush=True)
        except Exception as error:
            print('LIVE_VERIFICATION_ERROR '+type(error).__name__,flush=True)
        if runtime.stopping.wait(300):return

def start_verification(runtime,port):
    threading.Thread(target=run_verification,args=(runtime,port),daemon=True).start()
