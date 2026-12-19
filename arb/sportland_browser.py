"""Coordinate short-lived pickup jobs inside the live Railway deployment.

Only the existing inventory process can apply observations, price or alert.
The browser has no database handle, webhook, token or marketplace credentials.
"""
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing
from datetime import datetime, timezone

from .db import Database
from .inventory_store import now, later
from .inventory_schedule import background_stock_wait
from .models import Product, RetailSize
from .matching import normalize_style_code, style_code_candidates_from_sku
from .product_codes import sport_color
from . import sportland_catalog as catalog
from .sportland_catalog import URL
from .retail import valid_price

HOST = 'sportland.ee'
SHOP = 'sportland'
OWNER = 'sportland:browser:owner'
JOB = 'sportland:browser:job'
INBOX = 'sportland:browser:inbox'
LAST = 'sportland:browser:last'
MAX_AGE = 240
WINDOW = 180
PER_BATCH = 4
SIZE = re.compile(r'[1-5]\d(?:\.5| [12]/3)?')


def active(db):
    return db is not None and float(db.kv_get(OWNER) or 0) > time.time()


def fresh(at):
    return type(at) in (float, int) and 0 <= time.time() - at < MAX_AGE


def _set(db, key, value):
    # Caller holds the transaction. Database.kv_set would commit midway.
    db.conn.execute('INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)', (key, json.dumps(value)))


def targets(db):
    """Favor missed confirmations, previous alerts and shoes with market matches.
    Give one turn to cold inventory even if the priority pool is busy.
    """
    rows = db.conn.execute("""
        WITH previous AS (
          SELECT json_extract(payload_json,'$.retail.url') url, max(last_alerted) sent
          FROM opportunities WHERE key LIKE 'sportland|%' AND json_valid(payload_json)
          GROUP BY 1)
        SELECT i.url, json_extract(r.product_json,'$.retailer_sku') sku,
               q.requested_at, p.sent, i.stock_checked_at, i.profitable,
               EXISTS(SELECT 1 FROM goat_products g WHERE g.stockx_product_id='sku:'||i.product_key
                      AND g.found=1) OR EXISTS(SELECT 1 FROM stockx_products s
                      WHERE s.cache_key=i.product_key AND s.found=1 AND s.confidence=1) matched,
               r.on_sale, r.price, r.list_price
        FROM inventory_state i JOIN retail_products r USING(retailer,url)
        LEFT JOIN inventory_rechecks q USING(retailer,url) LEFT JOIN previous p ON p.url=i.url
        WHERE i.retailer='sportland' AND i.next_stock_at<=? AND r.style_code IS NOT NULL
          AND json_valid(r.product_json) AND (r.in_stock OR q.url IS NOT NULL OR p.sent IS NOT NULL)
          AND (q.url IS NOT NULL OR p.sent IS NOT NULL OR i.profitable OR
            r.name LIKE '%shoe%' OR r.name LIKE '%sneaker%' OR r.name LIKE '%boot%'
            OR r.name LIKE '%slides%' OR r.name LIKE '%trainer%' OR r.name LIKE '%sandal%'
            OR EXISTS (SELECT 1 FROM inventory_sizes z WHERE z.retailer=i.retailer
                        AND z.url=i.url AND z.system='EU' AND z.label GLOB '[2-5][0-9]*'))
        ORDER BY (q.requested_at IS NOT NULL) DESC, i.profitable DESC,
                 (p.sent IS NOT NULL) DESC, p.sent DESC, matched DESC, r.on_sale DESC,
                 coalesce(i.stock_checked_at,''), i.url""", (now(),)).fetchall()
    valid = [r for r in rows if r['sku'] and URL.fullmatch(r['url'])]
    if len(valid) > PER_BATCH and not valid[PER_BATCH-1]['requested_at']:
        cold = min(valid[PER_BATCH-1:], key=lambda r: (r['stock_checked_at'] or '', r['url']))
        valid = valid[:PER_BATCH-1] + [cold]
    return [dict(url=r['url'], sku=r['sku']) for r in valid[:PER_BATCH]]


def lease(db, cfg):
    rc = cfg.retailers.get(SHOP)
    if (not rc or not rc.enabled or rc.mode != 'live' or cfg.execution_country != 'EE'
            or not cfg.inventory.enabled):
        return {'wait': 600}
    stamp = time.time()
    host = json.loads(db.kv_get('retailer:host:'+HOST) or '{}')
    delay = max(6, rc.request_delay_seconds, host.get('delay', 0))
    due = max(host.get('until', 0), host.get('last', 0) + delay)
    if due > stamp:
        # Reserve the next allowed turn shortly before the deadline. The
        # browser and HTTP scraper must not both probe after a refusal.
        if due - stamp < 600:
            db.kv_set(OWNER, str(due + 180))
        return {'wait': math.ceil(due-stamp) + 2, 'until': due}
    job = json.loads(db.kv_get(JOB) or '{}')
    if job.get('expires', 0) > stamp:
        return {'wait': math.ceil(job['expires']-stamp)+1}
    inbox = json.loads(db.kv_get(INBOX) or '[]')
    if inbox:
        if any(fresh(r['at']) for r in inbox):
            return {'wait': 30}
        db.kv_set(INBOX, '[]')
    items = catalog.blend(db, targets(db))
    page = catalog.due_page(db)
    if not items and not page:
        return {'wait': 180}
    with db.conn:
        db.conn.execute('BEGIN IMMEDIATE')
        # Re-read after selection, before handing out a unique batch.
        other = json.loads(db.kv_get(JOB) or '{}')
        if (other.get('expires', 0) > stamp or db.retailer_host_cooldown(HOST) > stamp
                or json.loads(db.kv_get(INBOX) or '[]')):
            return {'wait': 30}
        job = dict(id=secrets.token_hex(12), start=time.time(), expires=time.time()+WINDOW,
                   delay=delay, items=items, page=page)
        _set(db, OWNER, stamp+420)
        _set(db, JOB, job)
    return job


def valid_branches(names):
    return (isinstance(names, list) and 1 <= len(names) <= 80 and all(
        isinstance(n, str) and re.fullmatch(r"(Sportland|Outlet|Kuressaare) [\w .’'()-]{1,70}", n)
        for n in names) and len(set(names)) == len(names))


def confirmed_sku(sku, expected):
    if not isinstance(sku,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{2,64}',sku):
        return False
    if expected.get('sku'):
        return sku == expected['sku']
    return expected['url'].lower().replace('-','_').endswith('_'+sku.lower().replace('-','_'))


def valid_row(row, expected):
    if not isinstance(row, dict) or not fresh(row.get('at')):
        return False
    prices = row.get('prices')
    branches = row.get('branches')
    grid = row.get('grid')
    unavailable = row.get('unavailable')
    if not (confirmed_sku(row.get('sku'),expected) and row.get('url') == expected['url']
            and URL.fullmatch(row['url']) and isinstance(prices, dict)
            and isinstance(branches, dict) and isinstance(grid, list)
            and isinstance(unavailable, list) and 1 <= len(grid) <= 40
            and len(unavailable) <= 40 and all(isinstance(s, str) and SIZE.fullmatch(s)
                                              for s in grid+unavailable)
            and len(set(grid+unavailable)) == len(grid)+len(unavailable)
            and set(grid) == set(prices) == set(branches)):
        return False
    regular = row.get('regular')
    if regular is not None and (type(regular) not in (int,float) or not 0 < regular <= 10000):
        return False
    return all(type(v) in (float, int) and 0 < v <= 10000 and round(v, 2) == v
               for v in prices.values()) and all(valid_branches(v) for v in branches.values())


def submit(db, data):
    stamp = time.time()
    with db.conn:
        db.conn.execute('BEGIN IMMEDIATE')
        job = json.loads(db.kv_get(JOB) or '{}')
        if not job or data.get('id') != job['id'] or stamp >= job['expires']:
            return {'expired': True}
        expected = {r['url']: r for r in job['items']}
        rows = data.get('rows', [])
        if len(rows) > len(expected) or len({r['url'] for r in rows}) != len(rows):
            raise ValueError('Invalid browser batch')
        for row in rows:
            target = expected.get(row['url'])
            if not target or not valid_row(row, target) or row['at'] < job['start'] - 3:
                raise ValueError('Unverified browser result')
        _set(db, JOB, {})
        pause = data.get('pause', 0)
        if pause:
            if not isinstance(pause, int) or pause < 0:
                raise ValueError('Invalid pause')
            key = 'retailer:host:'+HOST
            host = json.loads(db.kv_get(key) or '{}')
            status = data.get('status')
            floor = 3600 if status in (401, 403, 429) else 120
            host['until'] = max(host.get('until', 0), stamp + max(pause, floor))
            _set(db, key, host)
            if status in (401, 403, 429):
                _set(db, 'sportland:last_refusal', dict(status=status, resource='browser',
                     checked_at=stamp, retry_at=host['until']))
            rows = []
        if not pause and db.retailer_host_cooldown(HOST) <= stamp:
            missing = (set(data.get('missing', [])) & expected.keys()) - {r['url'] for r in rows}
            for url in missing:
                # A missing listing is unknown. Defer it without retiring stock or its recheck.
                db.conn.execute("""UPDATE inventory_state SET next_stock_at=max(next_stock_at,?),
                     stock_error='Pickup page unavailable. Stock unknown.'
                     WHERE retailer='sportland' AND url=?""", (later(6*3600), url))
            if catalog.ready(db):
                db.conn.executemany("UPDATE sportland_sweep SET checked=? WHERE url=?",
                    [(now(),u) for u in missing | {r['url'] for r in rows}])
            _set(db, INBOX, rows)
            # Leave a quiet gap after rendering, then let normal catalog, stock
            # and price workers resume between browser sessions.
            _set(db, OWNER, stamp+max(job['delay'],15))
        else:
            rows = []
        summary = dict(at=now(), accepted=len(rows), planned=len(expected), pause=pause,
                       missing=len(data.get('missing', [])))
        _set(db, LAST, summary)
    if not pause and job.get('page') and 'hints' in data:
        catalog.save_page(db, job['page'], data['hints'])
    return summary


def receive(store, cfg):
    """Return one verified observation. Never trust a catalog row on its own."""
    db = store.db
    rows = json.loads(db.kv_get(INBOX) or '[]')
    while rows:
        row = rows.pop(0)
        p = store.product(SHOP, row['url'])
        if not p and valid_row(row,dict(url=row['url'],sku=None)):
            name, sku = row.get('name'), row['sku']
            candidates = style_code_candidates_from_sku(sku)
            if (candidates and isinstance(name,str) and 2 <= len(name) <= 165 and
                    not re.search(r'[@<>\r\n]',name)):
                p = Product(retailer=SHOP, name=name, url=row['url'], retailer_sku=sku,
                            style_code=sport_color(name,sku) or candidates[0],
                            price=min(row['prices'].values()), currency='EUR')
        if (not p or p.retailer != SHOP or p.country_code != 'EE' or not p.style_code
                or not valid_row(row, dict(url=p.url, sku=p.retailer_sku))):
            db.kv_set(INBOX, json.dumps(rows))
            continue
        if not p.retailer_sku and normalize_style_code(row['sku']) != normalize_style_code(p.style_code):
            db.kv_set(INBOX, json.dumps(rows))
            continue
        state = store.state(SHOP, p.url)
        checked = datetime.fromtimestamp(row['at'], timezone.utc)
        if state and (state['stock_checked_at'] and
                datetime.fromisoformat(state['stock_checked_at']) > checked):
            db.kv_set(INBOX, json.dumps(rows))
            continue
        # Every positive size has its own price and one or more pickup locations.
        # Never turn an omitted historical size into a sellout.
        p.sizes = [RetailSize(label=s, system='EU', in_stock=True,
                   price=row['prices'][s], currency='EUR') for s in row['grid']]
        p.sizes.extend(RetailSize(label=s, system='EU', in_stock=False) for s in row['unavailable'])
        p.retailer_sku = row['sku']
        p.price, p.currency = min(row['prices'].values()), 'EUR'
        p.in_stock = p.price_verified = p.pickup_available = True
        regular = row.get('regular')
        p.on_sale = bool(regular and regular > max(row['prices'].values())+.009)
        p.list_price = regular if p.on_sale else None
        p.size_stock_unverified, p.units_by_size, p.stock_note = False, {}, None
        p.scraped_at = checked
        if not valid_price(p, cfg):
            db.kv_set(INBOX, json.dumps(rows))
            continue
        wait = background_stock_wait(p, cfg, db)
        store.detail(p, wait, source='browser_pickup')
        db.kv_set(INBOX, json.dumps(rows))
        for key, value in [('scan_status:sportland', 'partial'),
                           ('scan_error:sportland', 'Browser pickup and catalog checks in progress.'),
                           ('inventory:stock_progress:sportland', json.dumps(dict(
                               at=now(), sku=p.style_code, source='browser_pickup', confirmed=1)))]:
            db.kv_set(key, value)
        db.kv_set('sportland:browser:verified', json.dumps(row))
        return p, row
    return None


def isolated_session(job):
    """Separate the renderer from application credentials and the mounted DB."""
    import pwd
    user = pwd.getpwnam('arb-browser')
    with tempfile.TemporaryDirectory(prefix='pickup-') as home:
        os.chown(home, user.pw_uid, user.pw_gid)
        env = dict(PATH='/usr/local/bin:/usr/bin:/bin', HOME=home, TMPDIR=home,
                   LANG='C.UTF-8', PYTHONDONTWRITEBYTECODE='1',
                   PLAYWRIGHT_BROWSERS_PATH='/opt/arb-browsers')
        with subprocess.Popen([sys.executable, '-m', 'arb.pickup_worker'],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, user=user.pw_uid, group=user.pw_gid, extra_groups=[],
                umask=0o077, env=env, text=True, encoding='utf-8') as child:
            try:
                output, err = child.communicate(json.dumps(job), timeout=WINDOW-5)
            except subprocess.TimeoutExpired:
                os.killpg(child.pid, signal.SIGKILL)
                child.communicate()
                raise
            if child.returncode:
                # The child has no secrets. Avoid emitting HTML, URLs and page text.
                names = re.findall(r'(?m)^([a-zA-Z.]+Error):', err)
                reason = names[-1] if names else 'exit '+str(child.returncode)
                raise RuntimeError('Browser session failed: '+reason)
            for line in err.splitlines():
                if line.startswith(('WARNING Sportland HTTP','WARNING Browser did not',
                                    'WARNING Missing public','INFO ')) or ' unverified (' in line:
                    print('Sportland browser '+line[:155], flush=True)
            return json.loads(output)


def hosted_cycle(cfg):
    with closing(Database.open_worker(cfg.db_file)) as db:
        catalog.prepare(db)
        # A healthy bulk scan covers many more products per request. Let an
        # active scan finish instead of taking its next HTTP slot mid-batch.
        host = json.loads(db.kv_get('retailer:host:'+HOST) or '{}')
        if host.get('last',0) > time.time()-60 and host.get('until',0) <= time.time():
            return 60
        job = lease(db, cfg)
    if 'wait' in job:
        remaining = job['wait']
        return remaining - 300 if remaining > 600 else remaining
    print('Sportland browser checking %d listings' % len(job['items']), flush=True)
    data = isolated_session(job)
    with closing(Database.open_worker(cfg.db_file)) as db:
        result = submit(db, data)
    print('Sportland browser receipt '+json.dumps(result), flush=True)
    return max(90, result.get('pause', 0) - 300)


def start_hosted(cfg, stopping):
    def watch():
        ready = False
        while not stopping.is_set():
            try:
                if not ready:
                    result = isolated_session({'probe':True})
                    if not result.get('ready'):
                        raise RuntimeError('No browser renderer')
                    print('Sportland hosted Firefox %s ready (offline check)' % result['version'],
                          flush=True)
                    ready = True
                delay = hosted_cycle(cfg)
            except Exception as exc:
                reason = str(exc)[:100] if isinstance(exc, RuntimeError) else type(exc).__name__
                print('Sportland hosted check deferred: '+reason, flush=True)
                delay = 60
            stopping.wait(max(5, min(delay, 3600)))
    threading.Thread(target=watch, name='sportland-pickup', daemon=True).start()
    threading.Thread(target=_sportland_gap_report, args=(cfg,), name='sportland-gap-report', daemon=True).start()


def _sportland_gap_report(cfg):
    """One-off, read-only scenario. Historical evidence must never go to the notifier."""
    import sqlite3
    from collections import Counter
    from .sourcing import _retail
    from .sourcing_market import targets
    from .reverse_supply import freight
    from .sourcing_plan import cents
    from .inventory_store import digest
    from .product_codes import code_for

    start = '2026-12-18T15:17:38+00:00'
    stamp = datetime.now(timezone.utc)
    if not start < stamp.isoformat() < '2026-12-19T22:35:00+00:00':
        return
    report = {}
    def emit(**info):
        print('SPORTLAND_PEAK_REPORT ' + json.dumps(info,default=str), flush=True)
    try:
        with closing(sqlite3.connect(cfg.db_file.resolve().as_uri()+'?mode=ro', uri=True, timeout=3)) as c:
            c.row_factory = sqlite3.Row
            c.execute('PRAGMA query_only=ON')
            def one(sql, args=(start,)):
                return c.execute(sql,args).fetchone()[0]
            report['catalog'] = one("SELECT count(*) FROM retail_products WHERE retailer='sportland'",())
            report['new'] = one("SELECT count(*) FROM retail_products WHERE retailer='sportland' AND first_seen>=?")
            report['events'] = one("SELECT count(*) FROM inventory_events WHERE retailer='sportland' AND observed_at>=?")
            report['stock'] = one("SELECT count(*) FROM inventory_state WHERE retailer='sportland' AND stock_checked_at>=?")
            report['last_stock'] = one("SELECT max(stock_checked_at) FROM inventory_state WHERE retailer='sportland'",())
            report['bid_checks'] = one("SELECT count(*) FROM inventory_state WHERE retailer='sportland' AND bid_checked_at>=?")
            report['alerts'] = one("SELECT count(*) FROM opportunities WHERE key LIKE 'sportland|%' AND last_alerted>=?")
            report['rechecks'] = one("SELECT count(*) FROM inventory_rechecks WHERE retailer='sportland'",())
            report['queue'] = one("SELECT count(*) FROM sportland_sweep WHERE checked IS NULL",())
            report['at'] = stamp.isoformat()
            emit(**report)
            # Extend the historical lookup window only in this isolated report.
            view = cfg.model_copy(deep=True)
            view.sourcing = cfg.sourcing.model_copy(update={'market_age_minutes':math.ceil(
                (stamp-datetime.fromisoformat(start)).total_seconds()/60)})
            counts = Counter()
            styles = targets(c, view, stamp, counts)
            from .sourcing_market import _catalog, _stockx, Style, Target, chart_eu
            from .sourcing_plan import Quote
            history = {r[0]:(r[1],r[2],r[3]) for r in c.execute("""
                SELECT variant_id,max(highest_bid),fetched_at,count(*) FROM market_history
                WHERE fetched_at>=? AND highest_bid>0 GROUP BY variant_id""",(start,))}
            emit(peak_variants=len(history),records=sum(v[2] for v in history.values()))
            # Historical StockX peaks do not prove liquidity or an executable trade.
            ids = {r[0] for r in c.execute("SELECT DISTINCT product_id FROM market_snapshots WHERE fetched_at>=?",(start,))}
            for code,sx,gp in _catalog(c,view,counts):
                if not sx or sx.product_id not in ids:
                    continue
                variants, books = _stockx(c,sx,stamp,view.sourcing.market_age_minutes,counts)
                style = styles.setdefault(code,Style(variants,gp,[]))
                for v in variants:
                    if v.variant_id not in books or v.variant_id not in history:
                        continue
                    bid, observed, _ = history[v.variant_id]
                    if not math.isfinite(bid) or bid<=0:
                        continue
                    q = Quote('StockX:'+v.variant_id,datetime.fromisoformat(observed),bid,sx.url)
                    t = next((t for t in style.targets if t.variant==v),None)
                    if t:
                        t.quotes=[old for old in t.quotes if old.venue!='StockX']+[q]
                    else:
                        style.targets.append(Target(sx.style_id,sx.title,sx.gender,sx.retail_price,v,chart_eu(v),None,[q]))
            actions = {(r[0],r[1]):list(r[2:]) for r in c.execute("""
                SELECT json_extract(payload_json,'$.retail.url'),json_extract(payload_json,'$.size_label'),
                max(last_alerted),last_profit,was_in_stock FROM opportunities WHERE key LIKE 'sportland|%'
                AND json_valid(payload_json) GROUP BY 1,2""")}
            metrics, best = Counter(), {}
            for p,style,at,_,conflicts in _retail(c,view,styles,counts,stamp,shop='sportland'):
                metrics['styles_with_market_data'] += 1
                if not p.in_stock or not at or p.size_stock_unverified:
                    continue
                state = c.execute("SELECT stock_hash FROM inventory_state WHERE retailer='sportland' AND url=?",(p.url,)).fetchone()
                if not state or state[0]!=digest(p):
                    continue
                matched = {}
                for size in p.sizes:
                    if size.system.upper()!='EU' or (size.system,size.label) in conflicts:
                        continue
                    target = style.match(size)
                    if target is not None:
                        matched.setdefault(target.key,[]).append((size,target))
                for pairs in matched.values():
                    if len(pairs)!=1 or pairs[0][0].in_stock is not True:
                        continue
                    size,t=pairs[0]
                    exact = p.for_size(size)
                    delivery = freight('sportland',cents(exact.price))
                    if delivery is None or not valid_price(exact,view,t.msrp):
                        continue
                    cost=cents(exact.price+max(delivery,exact.extra_cost_eur))
                    for q in t.quotes:
                        if not q.price or q.at.isoformat()<start:
                            continue
                        if q.venue=='Alias' and not t.msrp and q.price*q.fx>cost*view.goat.max_offer_vs_reference:
                            continue
                        metrics[q.venue+'_quoted_sizes'] += 1
                        shipped=round(q.pnl(view,cost).profit,2)
                        profit=round(q.pnl(view,exact.price).profit,2)
                        key=code_for(p),size.label
                        if key not in best or profit>best[key]['margin']:
                            best[key]=dict(sku=key[0],eu=key[1],saved=exact.price,cost=cost,market=q.venue,
                                bid=q.price,currency=q.currency,margin=profit,shipped=shipped,previous=actions.get((p.url,size.label)),observed=q.at.isoformat(),
                                last_stock=at,slug=p.url.split('/')[-1])
            rows=sorted(best.values(),key=lambda x:-x['margin'])
            emit(status='historical_only',counts=dict(metrics),pairs=len(rows),
                 pickup_positive=sum(r['margin']>0 for r in rows),web_positive=sum(r['shipped']>0 for r in rows),
                 re_alert_delta=view.alerts.re_alert_profit_delta_eur,
                 cached_styles=len(styles),filtered=dict(counts))
            for row in rows[:6]:
                emit(**row)
            emit(complete=True)
    except Exception as e:
        import traceback
        emit(error=type(e).__name__,reason=str(e)[:100],line=traceback.extract_tb(e.__traceback__)[-1].lineno)
