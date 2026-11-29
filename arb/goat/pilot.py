"""Start, inspect and review a representative GOAT credit-efficiency pilot."""
from __future__ import annotations

import argparse
import hashlib
import json
from collections import Counter
from datetime import datetime, timedelta, timezone

from ..config import load_config
from ..db import Database
from .operations import PILOT_KEY, PacketOperations, usage_summary


def cohort(db, limit):
    sx = {r['cache_key']: json.loads(r['product_json'])['product_id']
          for r in db.conn.execute('SELECT cache_key,product_json FROM stockx_products WHERE found=1')}
    matches = {r['stockx_product_id']: (bool(r['found']), json.loads(r['product_json']) if r['found'] else None)
               for r in db.conn.execute('SELECT * FROM goat_products')}
    snapshots = {r['goat_product_id'].split(':')[-1]: bool(json.loads(r['quotes_json']))
                 for r in db.conn.execute("SELECT * FROM goat_snapshots WHERE goat_product_id LIKE '%sell-now-v3:%'")}
    groups = {}
    category_by_code = {}
    for r in db.conn.execute("SELECT r.style_code,r.retailer,s.stock_error,s.stock_checked_at FROM retail_products r "
            "JOIN inventory_state s ON s.retailer=r.retailer AND s.url=r.url WHERE r.in_stock=1 AND r.style_code IS NOT NULL "
            "AND r.retailer IN ('sportland','ballzy','teamsport','reede')"):
        if r['retailer'] == 'reede' and r['stock_error']:
            continue  # host-blocked pages remain monitored, but cannot inform resale cost estimates
        code = r['style_code'].upper()
        match = matches.get(sx.get(code, 'sku:'+code))
        category = ('unresolved' if match is None else 'no_match' if not match[0] else
                    'with_bid' if snapshots.get(str(match[1]['product_id'])) else 'no_offer')
        category_by_code[code] = category
        # Prefer usable stock evidence within each category, without selecting only winners.
        priority = (bool(r['stock_error']), not bool(r['stock_checked_at']),
                    hashlib.sha256(code.encode()).hexdigest())
        key = (category, r['retailer'])
        groups.setdefault(key, {})[code] = priority
    ordered = {key: iter(sorted(rows, key=rows.get)) for key, rows in sorted(groups.items())}
    selected = []
    # Regression controls validate the historical false bid and regional discrepancy.
    for code in ('CD3463-101', 'IW1282-600'):
        if any(code in rows for rows in groups.values()):
            selected.append(code)
    while len(selected) < limit and ordered:
        for key, rows in list(ordered.items()):
            for code in rows:
                if code not in selected:
                    selected.append(code)
                    break
            else:
                del ordered[key]
            if len(selected) >= limit:
                break
    categories = Counter()
    for code in selected:
        categories[next(key[0] for key, rows in groups.items() if code in rows)] += 1
    return selected, dict(categories), {code: category_by_code[code] for code in selected}, dict(Counter(category_by_code.values()))


def start(db, limit=300, hours=48, credits=2000):
    operations = PacketOperations(db)
    old = operations.pilot()
    if old.get('phase') in {'pilot', 'review'}:
        raise ValueError('An existing pilot must be reviewed before starting another')
    codes, categories, category_by_code, universe = cohort(db, limit)
    at = datetime.now(timezone.utc)
    pilot = {'phase': 'pilot', 'started_at': at.isoformat(),
             'ends_at': (at+timedelta(hours=hours)).isoformat(), 'credit_limit': credits,
             'codes': codes, 'categories': categories, 'minimum_hours': hours,
             'category_by_code': category_by_code, 'universe_at_start': universe,
             'automatic_expansion': False}
    db.kv_set(PILOT_KEY, json.dumps(pilot))
    with db.conn:
        db.conn.execute("UPDATE inventory_state SET next_bid_at='',backfill_pending=1 "
            "WHERE product_key IN (SELECT value FROM json_each(?))", (json.dumps(codes),))
    return status(db)


def status(db):
    operations = PacketOperations(db)
    pilot = operations.pilot()
    rows = [dict(r) for r in db.conn.execute('SELECT product_key,goat_status,stock_error,bid_error,bid_checked_at '
        'FROM inventory_state WHERE product_key IN (SELECT value FROM json_each(?))',
        (json.dumps(pilot.get('codes', [])),))]
    checked = {r['product_key'] for r in rows if r['bid_checked_at'] and
               r['bid_checked_at'] >= pilot.get('started_at', '') and
               r['goat_status'] in {'available', 'no_offer', 'no_match'}}
    return {'usage': usage_summary(db.conn), 'cohort_listing_states': dict(Counter(r['goat_status'] for r in rows)),
            'product_codes_checked': len(checked), 'cohort_size': len(pilot.get('codes', [])),
            'provider_checked_fraction': len(checked)/len(pilot['codes']) if pilot.get('codes') else 0}


def review(db, expand=False):
    report = status(db)
    pilot = PacketOperations(db).pilot()
    if pilot.get('spending_mode') == 'daily_operating':
        if expand:
            raise ValueError('Already operating with renewable daily budgets; pilot expansion is not applicable')
        report['operating'] = report['usage'].get('operating')
        report['note'] = 'Historical pilot records retained; renewable operating limits replace its cumulative allowance.'
        return report
    elapsed = (datetime.now(timezone.utc)-datetime.fromisoformat(pilot['started_at'])).total_seconds()/3600
    errors = db.conn.execute('SELECT count(*) FROM packet_usage WHERE started_at>=? AND (status!=200 OR error_kind IS NOT NULL)',
                             (pilot['started_at'],)).fetchone()[0]
    calls = db.conn.execute('SELECT count(*) FROM packet_usage WHERE started_at>=?', (pilot['started_at'],)).fetchone()[0]
    reasons = []
    if elapsed < pilot['minimum_hours']:
        reasons.append('Pilot measurement window is incomplete')
    if report['provider_checked_fraction'] < .70:
        reasons.append('Fewer than 70% of cohort codes have a provider result; investigate stock or pricing failures')
    if calls == 0 or errors/max(calls, 1) > .05:
        reasons.append('Provider error rate exceeds 5%, or no requests were recorded')
    if report['usage']['pilot']['credits_used'] >= pilot['credit_limit']:
        reasons.append('Pilot reached its allowance; investigate recurring consumption before expansion')
    validation = json.loads(db.kv_get('packet:validation') or '{}')
    if not validation.get('passed'):
        reasons.append('Live workflow validation has not passed')
    report['expansion_ready'] = not reasons
    report['review_reasons'] = reasons
    report['observed_cohort_credits_per_day'] = round(report['usage']['pilot']['credits_used']/max(elapsed/24, .01), 2)
    report['note'] = 'Project full coverage by cohort category, separating startup searches from recurring price checks.'
    if expand:
        if reasons:
            raise ValueError('; '.join(reasons))
        pilot.update(phase='expanded', reviewed_at=datetime.now(timezone.utc).isoformat(),
                     review=report, codes=[])
        db.kv_set(PILOT_KEY, json.dumps(pilot))
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('start', 'status', 'review', 'expand'))
    args = parser.parse_args()
    db = Database(load_config().db_file)
    try:
        result = start(db) if args.action == 'start' else status(db) if args.action == 'status' else review(db, args.action == 'expand')
        print(json.dumps(result, indent=2))
    finally:
        db.close()


if __name__ == '__main__':
    main()
