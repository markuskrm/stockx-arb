"""Discovery hints only. These rows cannot establish a price or stock for an alert."""
from contextlib import closing
import json
import re
import time

from .inventory_store import now

ROOT = 'https://sportland.ee'
PRODUCT = ROOT + '/product/'
URL = re.compile(r'https://sportland\.ee/product/[a-z0-9_-]{3,160}')
SITEMAP = ROOT + '/media/sitemap_EE.xml'
PAGES = (SITEMAP, ROOT+'/kampaania/uued-tooted', ROOT+'/ostufestival',
         ROOT+'/mehed/jalanoud/vabaajajalatsid', ROOT+'/naised/jalanoud/vabaajajalatsid',
         ROOT+'/mehed/sport/jooksmine/jalanoud/jooksujalatsid')
FOOTWEAR = re.compile(r'shoe|sneaker|footwear|boot|slides?|trainer|sandal|runner|cleats?|'
                      r'jalats|tossud|jalanõu|air_max|air_force|dunk_|jordan_[1-9]|gazelle|'
                      r'spezial|samba_|superstar|campus_|pegasus|gel_kayano|clifton|bondi',re.I)
CURSOR = 'sportland:catalog:next'


def prepare(db):
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS sportland_sweep(
            url TEXT PRIMARY KEY, priority INTEGER NOT NULL, reason TEXT NOT NULL,
            queued TEXT NOT NULL, checked TEXT, hint REAL)""")


def due_page(db):
    state = json.loads(db.kv_get(CURSOR) or '{}')
    return next((url for url in PAGES if state.get(url,0) <= time.time()), None)


def queue(db, hints=(), *, sweep=False):
    """Include new pages and formerly full-price items. Never renew a stock timestamp."""
    known = {row['url']:row for row in db.conn.execute("""
        SELECT r.url,r.name,r.price,r.list_price,r.on_sale,r.first_seen,
          ? AND EXISTS(SELECT 1 FROM inventory_sizes s WHERE s.retailer=r.retailer
            AND s.url=r.url AND s.system='EU' AND s.label GLOB '[2-5][0-9]*') sized
        FROM retail_products r WHERE r.retailer='sportland'""",(sweep,))}
    candidates = {}
    if sweep:
        recent = time.strftime('%Y-%m-%d',time.gmtime(time.time()-7*86400))
        drops = dict(db.conn.execute("""
            SELECT url,max(observed_at) FROM inventory_events WHERE observed_at>=? AND retailer='sportland'
            AND json_extract(after_json,'$.price') < json_extract(before_json,'$.price')
            GROUP BY url
        """,(recent,)))
        newest = time.strftime('%Y-%m-%d',time.gmtime(time.time()-3*86400))
        for url, r in known.items():
            if not URL.fullmatch(url):
                continue
            shoe = bool(r['sized'] or FOOTWEAR.search(url+' '+(r['name'] or '')))
            if url in drops:
                rank = 85 + (10 if shoe else 0) + (5 if drops[url]>=newest else 0)
                candidates[url] = (rank,'price_drop',None)
            elif (r['first_seen'] or '') >= recent:
                candidates[url] = (75 if shoe else 30,'recent',None)
            elif not shoe:
                continue
            elif r['list_price'] and r['price']<=r['list_price']*.6:
                candidates[url] = (60,'clearance',None)
            else:
                candidates[url] = (45,'review',None)
    for hint in hints:
        if not isinstance(hint,dict):
            continue
        url = hint.get('url')
        if not isinstance(url,str) or not URL.fullmatch(url):
            continue
        r = known.get(url)
        amount = hint.get('price')
        if type(amount) not in (int,float) or not 0 < amount < 10000:
            amount = None
        if r and amount and amount < r['price']-.009:
            candidates[url] = (110,'lower_listed_price',amount)
        elif not r:
            shoe = FOOTWEAR.search(url) or hint.get('footwear') is True
            candidates[url] = (105 if shoe else 25,'unseen',amount)
    stamp = now()
    # Keep batches short even on a large initial backlog.
    jobs = [(url,rank,reason,stamp,amount) for url,(rank,reason,amount) in candidates.items()]
    for start in range(0,len(jobs),250):
        with db.conn:
            db.conn.executemany("""INSERT INTO sportland_sweep(url,priority,reason,queued,hint)
                VALUES(?,?,?,?,?) ON CONFLICT(url) DO UPDATE SET
                priority=excluded.priority,reason=excluded.reason,queued=excluded.queued,
                checked=NULL,hint=excluded.hint
                WHERE excluded.priority>sportland_sweep.priority
                   OR (excluded.hint IS NOT NULL AND excluded.hint<coalesce(sportland_sweep.hint,10000))
                   OR (sportland_sweep.checked IS NOT NULL AND sportland_sweep.checked<
                       strftime('%Y-%m-%dT%H:%M:%S','now','-24 hours'))""",jobs[start:start+250])
    return len(jobs)


def save_page(db, url, hints):
    if url not in PAGES or not isinstance(hints,list) or len(hints)>50000:
        return
    if hints:
        queue(db, hints)
    state=json.loads(db.kv_get(CURSOR) or '{}')
    interval = 3600 if url==SITEMAP else 1200
    state[url]=time.time()+(interval if hints else 600)
    db.kv_set(CURSOR,json.dumps(state))
    db.kv_set('sportland:catalog:last',json.dumps(dict(at=now(),page=url,links=len(hints))))


def ready(db):
    return bool(db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='sportland_sweep'").fetchone())


def stock_batch(db, regular):
    """Reserve part of an existing detail batch for the sweep without extra calls."""
    slots = len(regular)//4
    if not slots:
        return regular
    leads = db.conn.execute("""SELECT i.* FROM sportland_sweep q
        JOIN inventory_state i ON i.retailer='sportland' AND i.url=q.url
        WHERE q.checked IS NULL AND i.next_stock_at<=?
        ORDER BY q.priority DESC,q.queued DESC,q.url LIMIT ?""",(now(),slots)).fetchall()
    ordered = regular[:-slots]+leads+regular[-slots:]
    return list({r['url']:r for r in ordered}.values())[:len(regular)]


def blend(db, regular):
    """Keep live rechecks moving while draining the one-off discovery queue."""
    if not ready(db):
        return regular
    pending = db.conn.execute("""WITH ranked AS (
        SELECT q.url,json_extract(r.product_json,'$.retailer_sku') sku, q.priority,
            row_number() OVER (PARTITION BY q.reason='unseen'
                ORDER BY q.priority DESC,q.queued DESC,q.url) AS slot
        FROM sportland_sweep q
        LEFT JOIN retail_products r ON r.retailer='sportland' AND r.url=q.url
        LEFT JOIN inventory_state i ON i.retailer='sportland' AND i.url=q.url
        WHERE q.checked IS NULL AND (i.next_stock_at IS NULL OR i.next_stock_at<=?
            OR (q.reason='lower_listed_price' AND i.stock_error IS NULL))
    ) SELECT * FROM ranked WHERE slot<=6 ORDER BY slot,priority DESC""",(now(),)).fetchall()
    extra=[dict(url=r['url'],sku=r['sku']) for r in pending if URL.fullmatch(r['url'])]
    return list({r['url']:r for r in regular[:1]+extra[:2]+regular[1:]+extra[2:]}.values())[:4]


def main():
    from .config import load_config
    from .db import Database
    with closing(Database.open_worker(load_config().db_file)) as db:
        prepare(db)
        sitemap = json.loads(db.kv_get('sitemap:sportland') or '{}')
        queue(db, [dict(url=PRODUCT+s) for s in sitemap.get('slugs',[])], sweep=True)
        print('Sportland pending verification',dict(db.conn.execute(
              'SELECT reason,count(*) FROM sportland_sweep WHERE checked IS NULL GROUP BY reason')))


if __name__ == '__main__':
    main()
