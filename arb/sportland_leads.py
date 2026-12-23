"""Sportland products that would pay at Kust's price, for a person to look up.

A lead is a hint. Kust knows neither sizes nor colours, and Sportland's own
stock was last read before it refused this scanner. Nothing here is stored as
stock, joins the alert queue or counts as an opportunity.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone

from . import sportland_catalog as catalog
from .funnel import CacheReader, cached_candidates
from .goat.operations import packet_job
from .inventory_store import now
from .matching import normalize_style_code
from .product_codes import code_for, stockx_matches
from .retail import apply_policy
from .sportland_kust import BASE, MAX_AGE, PATH, STATE, norm, prepare as prepare_kust
from .stockx.client import BudgetExhausted, StockXAPIError

log = logging.getLogger(__name__)
LEADS = 'sportland:leads:v1'
SENT = 'sportland:leads:sent'
LABEL = 'Sportland lead, size not checked'
ROUND_S = 600
ROUND_CALLS = 60
BUDGET_SHARE = .75          # leave the rest of the StockX day to live listings
BID_MINUTES = {'StockX': 60, 'GOAT': 360}
CHECKS_PER_HOUR = 30        # each may cost a GOAT credit
CHECK_TTL_S = 120


def prepare(db):
    prepare_kust(db)
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS sportland_size_checks(
            id INTEGER PRIMARY KEY, url TEXT NOT NULL, system TEXT NOT NULL, label TEXT NOT NULL,
            price REAL NOT NULL, requested_at TEXT NOT NULL, completed_at TEXT, result_json TEXT)""")


def links(conn, at):
    """(Kust card, product URL) where title and product identify each other.

    Colourways often share a title. Products already gone from Sportland's
    catalog before the refusal cannot be meant, any other doubt drops the card.
    """
    state = json.loads((conn.execute('SELECT v FROM kv WHERE k=?', (STATE,)).fetchone() or ['{}'])[0])
    last = conn.execute("SELECT max(catalog_seen_at) FROM inventory_state WHERE retailer='sportland'").fetchone()[0]
    if not last or not state.get('baseline'):
        return []
    since = (datetime.fromisoformat(last) - timedelta(hours=48)).isoformat()
    by_name = {}
    for url, name in conn.execute("""SELECT r.url,r.name FROM retail_products r JOIN inventory_state i
            USING(retailer,url) WHERE r.retailer='sportland' AND i.catalog_seen_at>=?""", (since,)):
        if name and catalog.URL.fullmatch(url):
            by_name[norm(name)] = None if norm(name) in by_name else url
    cards = conn.execute('SELECT * FROM sportland_kust WHERE observed>=?',
                         ((at - timedelta(seconds=MAX_AGE)).isoformat(),)).fetchall()
    titles = Counter(norm(c['name']) for c in cards)
    # A card that appeared later may be a colour we have never seen.
    return [(c, by_name[norm(c['name'])]) for c in cards
            if c['status'] == 'in' and titles[norm(c['name'])] == 1 and by_name.get(norm(c['name']))
            and c['first_seen'] < state['baseline'] and PATH.fullmatch(c['path'])]


def listed_sizes(conn, url):
    """Sizes Sportland itself has listed, with our last observation of each."""
    rows = conn.execute("""SELECT system,label,in_stock,observed_at FROM inventory_sizes
        WHERE retailer='sportland' AND url=?""", (url,)).fetchall()
    return {(r['system'], r['label']): dict(system=r['system'], label=r['label'], observed_at=r['observed_at'],
            in_stock=None if r['in_stock'] is None else bool(r['in_stock'])) for r in rows}


def priced_product(row, price, sizes, cfg, regular=None):
    """A scratch copy for arithmetic only. Never pass it to the inventory store."""
    from .scanner import _product_from_row
    p = apply_policy(_product_from_row(dict(row)), cfg)
    p.price, p.currency, p.in_stock = price, 'EUR', True
    p.list_price, p.on_sale = regular, bool(regular and regular > price)
    p.sizes = [s.model_copy(update=dict(in_stock=True, price=None)) for s in p.sizes
               if (s.system, s.label) in sizes]
    return p


def survey(conn, cfg, at=None):
    """(leads, bids to refresh, counts) from stored facts. Contacts nobody."""
    at = at or datetime.now(timezone.utc)
    db = CacheReader(conn)
    leads, due, counts = [], {}, Counter()
    floor = cfg.filters.min_profit_eur
    # Most products are not on StockX. Leave them out before building anything.
    known = {r[0] for r in conn.execute("""SELECT i.url FROM inventory_state i JOIN stockx_products s
        ON s.cache_key=i.product_key WHERE i.retailer='sportland' AND s.found=1 AND s.confidence>=?""",
        (cfg.filters.alert_min_confidence,))}
    for card, url in links(conn, at):
        counts['linked'] += 1
        if url not in known:
            continue
        row = conn.execute("SELECT * FROM retail_products WHERE retailer='sportland' AND url=?", (url,)).fetchone()
        sizes = listed_sizes(conn, url)
        if not row['style_code'] or not sizes:
            continue
        try:
            p = priced_product(row, card['price'] / 100, sizes, cfg,
                               card['regular'] and card['regular'] / 100)
        except (ValueError, TypeError):
            continue
        code = code_for(p)
        hit = db.get_resolution(code, cfg.stockx.negative_cache_days) if code else None
        if (not hit or hit[0] is None or hit[1] < cfg.filters.alert_min_confidence
                or not stockx_matches(code, hit[0])):
            continue
        counts['matched'] += 1
        _, found = cached_candidates(p, db, cfg, 365 * 1440)
        best = max((f[0] for f in found), default=None)
        stamp = conn.execute('SELECT max(fetched_at) FROM market_snapshots WHERE variant_id IN '
                             '(SELECT variant_id FROM stockx_variants WHERE product_id=?)',
                             (hit[0].product_id,)).fetchone()[0]
        age = (at - datetime.fromisoformat(stamp)).total_seconds() / 60 if stamp else float('inf')
        near = best is not None and best >= floor - cfg.inventory.near_profit_eur
        if age >= (30 if near else 1440 if best is None else 720):
            due[hit[0].product_id] = (not near, -age)
        good = []
        for profit, venue, label, bid, currency, quoted, _, _ in found:
            quote_age = (at - datetime.fromisoformat(quoted)).total_seconds() / 60
            if profit <= 0 or profit < floor or quote_age > BID_MINUTES[venue]:
                continue
            seen = next((s for (_, name), s in sizes.items() if name == label), None)
            if seen:
                good.append(dict(seen, venue=venue, bid=bid, currency=currency, quoted_at=quoted,
                                 profit=round(profit, 2), max_price=round(p.landed_cost + profit - floor, 2)))
        if good:
            good.sort(key=lambda s: (not s['in_stock'], -s['profit']))
            leads.append(dict(label=LABEL, code=p.style_code, name=p.name, url=url, kust=BASE + card['path'],
                              price=card['price'] / 100, price_read_at=card['observed'], sizes=good))
    leads.sort(key=lambda d: (not d['sizes'][0]['in_stock'], -d['sizes'][0]['profit']))
    counts['found'] = len(leads)
    return leads, sorted(due, key=due.get), dict(counts)


def read(cfg):
    with closing(sqlite3.connect(cfg.db_file.resolve().as_uri() + '?mode=ro', uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        return survey(conn, cfg)


def message(lead):
    lines = [f"**{LABEL}**", f"{lead['name']} · {lead['code']} · €{lead['price']:.2f} on Kust"]
    lines += [f"{s['system']} {s['label']}: {s['venue']} {s['currency']} {s['bid']:g}, about €{s['profit']:.2f} "
              f"profit, pay at most €{s['max_price']:.2f}" for s in lead['sizes'][:6]]
    return '\n'.join([*lines, lead['url']])


async def cycle(cfg, db, provider, notifier=None, hold=None):
    hold = {} if hold is None else hold         # products StockX did not answer for
    _, due, _ = await asyncio.to_thread(read, cfg)
    due = [p for p in due if hold.get(p, 0) <= time.monotonic()]
    ceiling = cfg.stockx.daily_request_budget * BUDGET_SHARE
    refreshed = 0
    for product_id in due[:ROUND_CALLS]:
        if db.api_requests_last_24h() >= ceiling:
            break
        try:
            answered = await provider.get_market_data(product_id)
        except BudgetExhausted:
            break
        except StockXAPIError as error:
            log.info('Sportland lead bids unavailable (%s)', type(error).__name__)
            answered = None
        if answered:
            refreshed += 1
        else:
            hold[product_id] = time.monotonic() + 6 * 3600
    leads, waiting, counts = await asyncio.to_thread(read, cfg)
    db.kv_set(LEADS, json.dumps(dict(at=now(), leads=leads, waiting=len(waiting), **counts)))
    log.info('Sportland leads %s', json.dumps(dict(counts, refreshed=refreshed, waiting=len(waiting))))
    if notifier is not None and cfg.inventory.sportland_leads_discord:
        sent = json.loads(db.kv_get(SENT) or '{}')
        for lead in leads:
            if sent.get(lead['url']) != lead['price'] and await notifier.send(message(lead)):
                sent[lead['url']] = lead['price']
                db.kv_set(SENT, json.dumps(sent))


async def run(cfg, db, provider, notifier=None):
    hold = {}
    while True:
        try:
            prepare(db)
            await cycle(cfg, db, provider, notifier, hold)
        except Exception as error:
            log.warning('Sportland leads deferred (%s)', type(error).__name__)
        await asyncio.sleep(ROUND_S)


# -- one size the owner has seen in a shop or their own browser ---------------

def find(conn, code):
    """Sportland's own listings of a style code, with their listed sizes."""
    wanted = normalize_style_code((code or '').strip()[:40])
    if not wanted:
        return []
    out = []
    for row in conn.execute("""SELECT url,name,style_code,price FROM retail_products
            WHERE retailer='sportland' AND upper(replace(replace(style_code,'-',''),' ',''))=?""", (wanted,)):
        sizes = listed_sizes(conn, row['url'])
        if sizes and catalog.URL.fullmatch(row['url']):
            out.append(dict(dict(row), sizes=sorted(sizes.values(), key=lambda s: (s['system'], s['label']))))
    return out


def request_check(db, data):
    url, system, label, price = (data.get(k) for k in ('url', 'system', 'label', 'price'))
    if type(price) not in (int, float) or not 1 <= price <= 5000 or round(price, 2) != price:
        raise ValueError('Enter a price between €1 and €5,000')
    if (not all(isinstance(v, str) for v in (url, system, label)) or not catalog.URL.fullmatch(url)
            or (system, label) not in listed_sizes(db.conn, url)):
        raise ValueError('Sportland has not listed that size for this product')
    hour = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    with db.conn:
        db.conn.execute('BEGIN IMMEDIATE')
        if db.conn.execute('SELECT count(*) FROM sportland_size_checks WHERE requested_at>=?',
                           (hour,)).fetchone()[0] >= CHECKS_PER_HOUR:
            raise ValueError(f'Limit of {CHECKS_PER_HOUR} checks an hour reached')
        cur = db.conn.execute("""INSERT INTO sportland_size_checks(url,system,label,price,requested_at)
            VALUES (?,?,?,?,?)""", (url, system, label, price, now()))
        return dict(id=cur.lastrowid)


def check_result(conn, check_id):
    row = conn.execute('SELECT * FROM sportland_size_checks WHERE id=?', (check_id,)).fetchone()
    if row is None:
        raise ValueError('Unknown check')
    return dict(id=row['id'], done=bool(row['completed_at']), **json.loads(row['result_json'] or '{}'))


@packet_job('Size check')
async def check_size(cfg, db, provider, goat, item):
    """Fresh bids on both venues for one size at the price the owner entered."""
    row = db.conn.execute("SELECT * FROM retail_products WHERE retailer='sportland' AND url=?",
                          (item['url'],)).fetchone()
    p = priced_product(row, item['price'], {(item['system'], item['label'])}, cfg)
    # The entered price is what will be paid: no standing discount on top.
    p.discount_pct = p.sale_discount_pct = p.extra_cost_eur = 0
    code, notes, started = code_for(p), {}, datetime.now(timezone.utc)
    hit = db.get_resolution(code, cfg.stockx.negative_cache_days) if code else None
    if (not hit or hit[0] is None or hit[1] < cfg.filters.alert_min_confidence
            or not stockx_matches(code, hit[0])):
        notes['StockX'] = 'No certain match for this style code'
    else:
        try:
            await provider.get_market_data(hit[0].product_id)
        except (BudgetExhausted, StockXAPIError):
            notes['StockX'] = 'StockX did not answer'
    if goat is None:
        notes['GOAT'] = 'GOAT is off'
    else:
        gp = await goat.resolve(None, [code])
        gp = await goat.prepare_product(gp, p) if gp else None
        if gp is None:
            notes['GOAT'] = 'No match, or GOAT did not answer'
        elif (await goat.quotes(gp, -1))[0] is None:
            notes['GOAT'] = 'GOAT did not answer'
    _, found = cached_candidates(p, db, cfg, 5)
    venues = []
    for venue in ('StockX', 'GOAT'):
        best = max((f for f in found if f[1] == venue
                    and datetime.fromisoformat(f[5]) >= started - timedelta(minutes=2)),
                   key=lambda f: f[0], default=None)
        if best and venue not in notes:
            venues.append(dict(venue=venue, bid=best[3], currency=best[4], profit=round(best[0], 2),
                               max_price=round(p.landed_cost + best[0] - cfg.filters.min_profit_eur, 2), quoted_at=best[5]))
        else:
            venues.append(dict(venue=venue, note=notes.get(venue, 'No bid on this size')))
    return dict(code=p.style_code, name=p.name, size=item['system'] + ' ' + item['label'],
                price=item['price'], venues=venues)


async def next_check(cfg, db, provider, goat):
    """Answer the oldest waiting request. False when there is none."""
    oldest = (datetime.now(timezone.utc) - timedelta(seconds=CHECK_TTL_S)).isoformat()
    item = db.conn.execute("""SELECT * FROM sportland_size_checks WHERE completed_at IS NULL
        AND requested_at>=? ORDER BY id LIMIT 1""", (oldest,)).fetchone()
    if item is None:
        return False
    try:
        result = await asyncio.wait_for(check_size(cfg, db, provider, goat, item), 60)
    except Exception as error:
        log.warning('Size check failed (%s)', type(error).__name__)
        result = dict(error='The check failed. Try again.')
    with db.conn:
        db.conn.execute('UPDATE sportland_size_checks SET completed_at=?,result_json=? WHERE id=?',
                        (now(), json.dumps(result), item['id']))
    return True


async def run_checks(cfg, db, provider, goat):
    ready = False
    while True:
        try:
            if not ready:
                prepare(db)
                ready = True
            busy = await next_check(cfg, db, provider, goat)
        except Exception as error:
            log.warning('Size checks deferred (%s)', type(error).__name__)
            busy = False
        if not busy:
            await asyncio.sleep(2)
