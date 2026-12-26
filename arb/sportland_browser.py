"""Coordinate short-lived pickup jobs inside the live Railway deployment.

Only the existing inventory process can apply observations, price or alert.
The browser has no database handle, webhook, token or marketplace credentials.
"""
import json
import logging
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

from .db import (Database, SPORTLAND_ATTEMPT, SPORTLAND_REFUSAL_STREAK, SPORTLAND_RESUMED,
                 sportland_refusal_pause)
from .inventory_store import now, later
from .inventory_schedule import background_stock_wait
from .models import Product, RetailSize
from .matching import normalize_style_code, style_code_candidates_from_sku
from .product_codes import sport_color
from . import sportland_catalog as catalog
from .sportland_catalog import URL
from .retail import valid_price

log = logging.getLogger(__name__)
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


def recovery_target(db):
    """Use a current lead only to pick a URL. Never take its sizes or prices."""
    from .sportland_leads import LEADS, ROUND_S
    try:
        report = json.loads(db.kv_get(LEADS) or '{}')
        age = time.time() - datetime.fromisoformat(report['at']).timestamp()
        if not 0 <= age <= 3 * ROUND_S:
            return None
        for lead in report['leads']:
            url = lead['url']
            if not URL.fullmatch(url):
                continue
            row = db.conn.execute("""SELECT json_extract(r.product_json,'$.retailer_sku') sku
                FROM retail_products r JOIN inventory_state i USING(retailer,url)
                WHERE r.retailer='sportland' AND r.url=? AND r.style_code=?
                AND json_valid(r.product_json) AND i.next_stock_at<=?""",
                (url, lead['code'], now())).fetchone()
            if row and row['sku'] and confirmed_sku(row['sku'], {'sku': row['sku']}):
                return dict(url=url, sku=row['sku'])
    except (ValueError, KeyError, TypeError):
        return None


def lease(db, cfg):
    rc = cfg.retailers.get(SHOP)
    if (not rc or not rc.enabled or rc.mode != 'live' or cfg.execution_country != 'EE'
            or not cfg.inventory.enabled):
        return {'wait': 600}
    refused = db.sportland_refused()
    if not refused and db.kv_get(SPORTLAND_RESUMED):
        # The site answers again. Page rendering would not fit the lower request
        # rate, so the paced HTTP checks carry on alone.
        return {'wait': 600}
    stamp = time.time()
    host = json.loads(db.kv_get('retailer:host:'+HOST) or '{}')
    delay = max(6, rc.request_delay_seconds, host.get('delay', 0))
    due = max(db.sportland_next_attempt(), host.get('last', 0) + delay)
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
    if refused:
        target = recovery_target(db)
        items = [target] if target else catalog.blend(db, targets(db))[:1]
        # A normal listing page can also establish recovery when no product
        # is due. Never spend the single daily check on the large sitemap.
        page = None if items else catalog.PAGES[1]
    else:
        items = catalog.blend(db, targets(db))
        page = catalog.due_page(db)
    if not items and not page:
        return {'wait': 180}
    with db.conn:
        db.conn.execute('BEGIN IMMEDIATE')
        # Re-read after selection, before handing out a unique batch.
        other = json.loads(db.kv_get(JOB) or '{}')
        if (other.get('expires', 0) > stamp or db.sportland_next_attempt() > stamp
                or json.loads(db.kv_get(INBOX) or '[]')):
            return {'wait': 30}
        job = dict(id=secrets.token_hex(12), start=time.time(), expires=time.time()+WINDOW,
                   delay=delay, items=items, page=page)
        if refused:
            # Counts even if the browser crashes or the site does not answer.
            _set(db, SPORTLAND_ATTEMPT, stamp)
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
            if status in (401, 403, 429):
                # The browser takes the first turn after a quiet period, so it
                # carries the same daily pause as the HTTP checks.
                try:
                    streak = int(db.kv_get(SPORTLAND_REFUSAL_STREAK) or 0) + 1
                except (TypeError, ValueError):
                    streak = 1
                _set(db, SPORTLAND_REFUSAL_STREAK, streak)
                floor = max(floor, sportland_refusal_pause(streak))
            elif db.sportland_refused():
                floor = sportland_refusal_pause(1)
            host['until'] = max(host.get('until', 0), stamp + max(pause, floor))
            _set(db, key, host)
            if status in (401, 403, 429):
                _set(db, 'sportland:last_refusal', dict(status=status, resource='browser',
                     checked_at=stamp, retry_at=host['until']))
            rows = []
        host = json.loads(db.kv_get('retailer:host:'+HOST) or '{}')
        if not pause and host.get('until', 0) <= stamp:
            # A timeout or an unread page is no sign that the refusal is over.
            welcome = bool(rows) or data.get('answered') is True
            if welcome and db.sportland_refused():
                _set(db, SPORTLAND_RESUMED, stamp)
                # The previous cooldown may have ended hours ago, or the
                # renderer may have taken most of the recovery window.
                host['until'] = stamp
                _set(db, 'retailer:host:'+HOST, host)
                log.info('Sportland accepted the daily check. Resuming paced Estonia stock checks.')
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
            if welcome or not db.sportland_refused():
                _set(db, SPORTLAND_REFUSAL_STREAK, 0)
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
