"""Slow only confirmed duplicates. Retail changes and new sizes always wake the queue."""
from __future__ import annotations

from datetime import datetime, timedelta
import json

from .goat.market import packet_snapshot_key
from .models import utcnow


def _signature(db, item, opportunities):
    rows = []
    books = {}
    for opp in opportunities:
        if not getattr(opp, 'key', None):
            return None
        sent = db.conn.execute("SELECT last_alerted FROM opportunities WHERE key=? AND was_in_stock=1",
                               (opp.key,)).fetchone()
        if not sent:
            return None
        if opp.goat_sell_now:
            pid = opp.goat.product.product_id
            if pid not in books:
                # Changes to any size reset the cadence, even before an alert.
                book = db.get_goat_snapshot(packet_snapshot_key(pid), 5)
                if not book or any(not q.execution_verified for q in book):
                    return None
                books[pid] = sorted((q.size, q.offer_usd) for q in book)
        rows.append((opp.key, sent[0], round(opp.retail.landed_cost, 2),
                     opp.market.highest_bid if opp.market else None,
                     opp.goat.quote.offer_usd if opp.goat_sell_now else None))
    if not books:
        return None  # leave StockX-only checks alone
    return json.dumps([item['revision'], item['stock_hash'], sorted(rows), books], sort_keys=True)


def followup_seconds(cfg, db, item, opportunities, sent, error, wait):
    """Two identical follow-ups precede the first slowdown. Never extend error retries."""
    ident = item['retailer'], item['url']
    prior = db.conn.execute("SELECT signature,unchanged,checked_at FROM inventory_followups "
                            "WHERE retailer=? AND url=?", ident).fetchone()
    signature = None if error else _signature(db, item, opportunities)
    if not signature:
        if prior:
            with db.conn:
                db.conn.execute('DELETE FROM inventory_followups WHERE retailer=? AND url=?', ident)
        return wait
    now = utcnow()
    stable = 0
    if (prior and not sent and prior[0] == signature
            and timedelta(0) <= now - datetime.fromisoformat(prior[2]) <= timedelta(minutes=45)):
        stable = min(4, prior[1] + 1)
    with db.conn:
        db.conn.execute("INSERT OR REPLACE INTO inventory_followups VALUES (?,?,?,?,?)",
                        (*ident, signature, stable, now.isoformat()))
    hot = cfg.inventory.hot_bid_minutes * 60
    return max(wait, min(hot * (1 + stable // 2), 15 * 60, cfg.inventory.bid_refresh_minutes * 60))


def live_check_scheduled(db, group):
    """Idle reverse watches share the live scheduler. Never defer a purchase check."""
    now = utcnow()
    try:
        heartbeat = datetime.fromisoformat(db.kv_get('scanner_heartbeat') or '')
        if not timedelta(0) <= now - heartbeat < timedelta(minutes=2):
            return False
    except (TypeError, ValueError):
        return False
    if not db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='inventory_followups'").fetchone():
        return False
    for o in group:
        row = db.conn.execute("""
            SELECT i.next_bid_at FROM inventory_state i JOIN inventory_followups f USING(retailer,url)
            WHERE i.retailer=? AND i.url=? AND i.profitable=1 AND i.bid_error IS NULL
                AND i.stock_error IS NULL AND i.revision=i.priced_revision
                AND f.unchanged>=2 AND f.checked_at>=?
            """, (o.retail.retailer,o.retail.url,(now-timedelta(minutes=16)).isoformat())).fetchone()
        if row and now.isoformat() < row[0] <= (now+timedelta(minutes=15)).isoformat():
            return True
    return False
