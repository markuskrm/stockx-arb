"""Persistent shop inventory, size facts and a fair, restart-safe bid queue."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from .models import Product, RetailSize
from .retail import same_identity
from .product_codes import alternate_listing, code_for, market_code

SCHEMA = """
CREATE TABLE IF NOT EXISTS inventory_state (
 retailer TEXT NOT NULL, url TEXT NOT NULL, product_key TEXT NOT NULL,
 revision INTEGER NOT NULL DEFAULT 1, priced_revision INTEGER NOT NULL DEFAULT 0,
 catalog_hash TEXT, stock_hash TEXT, catalog_seen_at TEXT, stock_checked_at TEXT,
 next_stock_at TEXT NOT NULL DEFAULT '', stock_error TEXT,
 bid_checked_at TEXT, next_bid_at TEXT NOT NULL DEFAULT '', bid_error TEXT,
 goat_status TEXT NOT NULL DEFAULT 'pending', backfill_pending INTEGER NOT NULL DEFAULT 1,
 bid_attempts INTEGER NOT NULL DEFAULT 0,profitable INTEGER NOT NULL DEFAULT 0,
 PRIMARY KEY(retailer,url)
);
CREATE INDEX IF NOT EXISTS idx_inventory_stock ON inventory_state(retailer,next_stock_at,stock_checked_at);
CREATE INDEX IF NOT EXISTS idx_inventory_verified ON inventory_state(retailer,stock_checked_at)
 WHERE stock_error IS NULL AND stock_checked_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_inventory_bid ON inventory_state(retailer,next_bid_at,backfill_pending);
CREATE INDEX IF NOT EXISTS idx_inventory_actionable ON inventory_state(retailer,next_bid_at)
 WHERE goat_status!='stock_pending' OR next_bid_at='';
CREATE INDEX IF NOT EXISTS idx_inventory_key ON inventory_state(product_key);
CREATE TABLE IF NOT EXISTS inventory_sizes (
 retailer TEXT NOT NULL,url TEXT NOT NULL,system TEXT NOT NULL,label TEXT NOT NULL,
 in_stock INTEGER,us_size TEXT,price REAL,currency TEXT,ean TEXT,
 observed_at TEXT NOT NULL,source TEXT NOT NULL,
 PRIMARY KEY(retailer,url,system,label)
);
CREATE TABLE IF NOT EXISTS inventory_events (
 id INTEGER PRIMARY KEY,retailer TEXT NOT NULL,url TEXT NOT NULL,
 observed_at TEXT NOT NULL,source TEXT NOT NULL,before_json TEXT,after_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_inventory_event_time ON inventory_events(observed_at);
CREATE TABLE IF NOT EXISTS inventory_rechecks (
 retailer TEXT NOT NULL, url TEXT NOT NULL, requested_at TEXT NOT NULL,
 PRIMARY KEY(retailer,url)
);
CREATE TABLE IF NOT EXISTS inventory_signals (
 retailer TEXT NOT NULL,url TEXT NOT NULL,reason TEXT NOT NULL,observed_at TEXT NOT NULL,
 PRIMARY KEY(retailer,url)
);
CREATE TABLE IF NOT EXISTS inventory_followups (
 retailer TEXT NOT NULL,url TEXT NOT NULL,signature TEXT NOT NULL,unchanged INTEGER NOT NULL,
 checked_at TEXT NOT NULL,PRIMARY KEY(retailer,url)
);
CREATE TABLE IF NOT EXISTS inventory_missing (
 retailer TEXT NOT NULL,url TEXT NOT NULL,first_missing TEXT NOT NULL,
 last_missing TEXT NOT NULL,retired_at TEXT,PRIMARY KEY(retailer,url)
);
"""

# A product page that no longer exists. Its stock is UNKNOWN, never a sellout.
MISSING_PAGE = ('HTTP 404', 'HTTP 410', 'Product URL returned search results')
RETIRE_AFTER_S = 24 * 3600         # two missing answers at least this far apart
CATALOG_QUIET_S = 48 * 3600        # and no recent sighting in the shop's catalog
SEED_AGE_S = 14 * 86400            # older rows wait until the shop lists them again

NOT_RETIRED = """ AND NOT EXISTS (SELECT 1 FROM inventory_missing m
    WHERE m.retailer={0}.retailer AND m.url={0}.url AND m.retired_at IS NOT NULL)"""
# No alert can be confirmed on a missing page, so do not spend a bid check on
# it. A later catalog sighting reopens the listing, retired or not.
PAGE_PRESENT = """ AND NOT EXISTS (SELECT 1 FROM inventory_missing m
    WHERE m.retailer={0}.retailer AND m.url={0}.url AND (m.retired_at IS NOT NULL
        OR m.last_missing>coalesce({0}.catalog_seen_at,'')))"""


def page_missing(error):
    return str(error or '').startswith(MISSING_PAGE)


def now():
    return datetime.now(timezone.utc).isoformat()


def later(seconds):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


def product_key(p):
    return (code_for(p) or p.ean or p.url).strip().upper().replace('_', '-')


def buy_signal(before, after):
    """Compare the same listing's buyable sizes, including size-specific prices."""
    if not after.in_stock:
        return None
    if before is None or not same_identity(before, after):
        return 'new'
    if not before.in_stock:
        return 'restock'
    if after.currency == before.currency and after.price < before.price - .009:
        return 'price_drop'
    old = {(s.system.upper(), s.label):s for s in before.sizes}
    for s in after.sizes:
        if s.in_stock is not True:
            continue
        prior = old.get((s.system.upper(), s.label))
        if not prior or prior.in_stock is not True:
            return 'restock'
        if (s.price is not None and (s.currency or after.currency) == (prior.currency or before.currency)
                and s.price < (prior.price or before.price) - .009):
            return 'price_drop'
    return None


def facts(p):
    # SQLite/Pydantic round-trip whole prices as floats. Equal money values
    # must not become stock changes solely because one caller supplied an int.
    sizes = [s.model_dump() for s in p.sizes]
    for size in sizes:
        if size.get('uk_size') is None:
            size.pop('uk_size', None)  # Keep unaffected pre-upgrade stock hashes stable.
        if size['price'] is not None:
            size['price'] = float(size['price'])
    return {'code': p.style_code, 'price': float(p.price), 'currency': p.currency,
            'in_stock': p.in_stock, 'sizes': sorted(
                sizes, key=lambda s: (s['system'], s['label']))}


def digest(p):
    return hashlib.sha256(json.dumps(facts(p), sort_keys=True).encode()).hexdigest()


class InventoryStore:
    def __init__(self, db):
        self.db = db
        db.conn.executescript(SCHEMA)

    def seed(self, retailers):
        """Existing observations enter the first-pass queue, not fresh-stock claims.

        A shop that joins later may hold thousands of rows from an old crawl.
        Only the ones seen lately are worth a page check. The rest return when
        the shop lists them again.
        """
        with self.db.conn:
            self.db.conn.execute("""INSERT OR IGNORE INTO inventory_state(retailer,url,product_key)
                SELECT retailer,url,upper(replace(coalesce(style_code,url),'_','-'))
                FROM retail_products WHERE retailer IN (SELECT value FROM json_each(?))
                AND last_seen>=?""", (json.dumps(list(retailers)), later(-SEED_AGE_S)))

    def track_missing(self, retailers):
        """Adopt pages already recorded as missing before this table existed.

        Their first failure time was never stored, so the clock starts now.
        Listings still in the catalog wait for their next real page check.
        """
        at = now()
        errors = ' OR '.join('stock_error LIKE ?' for _ in MISSING_PAGE)
        with self.db.conn:
            return self.db.conn.execute("""INSERT OR IGNORE INTO inventory_missing
                SELECT retailer,url,?,?,NULL FROM inventory_state
                WHERE retailer IN (SELECT value FROM json_each(?))
                AND coalesce(catalog_seen_at,'')<? AND (""" + errors + ")",
                (at, at, json.dumps(list(retailers)), later(-CATALOG_QUIET_S),
                 *(prefix + '%' for prefix in MISSING_PAGE))).rowcount

    def _record_missing(self, retailer, url):
        """Call inside a transaction, after a page answered that it is gone."""
        at = now()
        self.db.conn.execute("""INSERT INTO inventory_missing VALUES (?,?,?,?,NULL)
            ON CONFLICT(retailer,url) DO UPDATE SET last_missing=excluded.last_missing""",
            (retailer, url, at, at))
        retired = self.db.conn.execute("""UPDATE inventory_missing SET retired_at=?
            WHERE retailer=? AND url=? AND retired_at IS NULL AND first_missing<=?
            AND EXISTS (SELECT 1 FROM inventory_state i WHERE i.retailer=inventory_missing.retailer
                AND i.url=inventory_missing.url AND coalesce(i.catalog_seen_at,'')<?)""",
            (at, retailer, url, later(-RETIRE_AFTER_S), later(-CATALOG_QUIET_S))).rowcount
        if retired:
            self.db.conn.execute('UPDATE inventory_state SET profitable=0 WHERE retailer=? AND url=?',
                                 (retailer, url))

    def update_market_keys(self, shops):
        """Repair queue lookups once. Leave stock evidence and retry protections intact."""
        for shop in shops:
            marker = "inventory:market_keys:v1:" + shop
            if self.db.kv_get(marker):
                continue
            rows = self.db.conn.execute("""
                SELECT r.style_code,r.brand,r.name,r.url,i.product_key,
                       CASE WHEN json_valid(r.product_json) THEN json_extract(r.product_json,'$.retailer_sku') END
                FROM retail_products r JOIN inventory_state i USING(retailer,url)
                WHERE r.retailer=? AND r.style_code IS NOT NULL""", (shop,))
            updates = []
            for raw, brand, name, url, key, shop_sku in rows:
                code = market_code(shop, raw, brand, name, shop_sku)
                fixed = code.strip().upper().replace('_', '-')
                if key != fixed or alternate_listing(code):
                    updates.append((fixed, shop, url))
            with self.db.conn:
                self.db.conn.executemany("""UPDATE inventory_state SET product_key=?,
                    next_bid_at=CASE WHEN stock_error IS NULL AND profitable=0 THEN '' ELSE next_bid_at END
                    WHERE retailer=? AND url=?""", updates)
                self.db.conn.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (marker, str(len(updates))))

    def wake_unpriced_books(self):
        """Once, revisit Sportland pages previously skipped solely for EU labels."""
        with self.db.conn:
            if self.db.conn.execute(
                    "INSERT OR IGNORE INTO kv VALUES ('inventory:eu_books:v1','1')").rowcount:
                self.db.conn.execute("""UPDATE inventory_state SET next_bid_at=''
                    WHERE retailer='sportland' AND goat_status='size_unverified'
                    AND stock_error IS NULL AND bid_error IS NULL AND EXISTS (
                        SELECT 1 FROM goat_products g WHERE g.found=1
                        AND g.stockx_product_id='sku:'||inventory_state.product_key)""")

    def state(self, retailer, url):
        return self.db.conn.execute('SELECT * FROM inventory_state WHERE retailer=? AND url=?',
                                    (retailer, url)).fetchone()

    def product(self, retailer, url):
        from .scanner import _product_from_row
        row = self.db.conn.execute('SELECT * FROM retail_products WHERE retailer=? AND url=?',
                                   (retailer, url)).fetchone()
        return _product_from_row(dict(row)) if row else None

    def _event(self, p, source, before):
        reason = buy_signal(before, p)
        if reason or not p.in_stock:
            self.db.conn.execute('DELETE FROM inventory_followups WHERE retailer=? AND url=?',
                                 (p.retailer, p.url))
        if reason:
            self.db.conn.execute('INSERT OR REPLACE INTO inventory_signals VALUES (?,?,?,?)',
                                 (p.retailer, p.url, reason, now()))
        elif not p.in_stock:
            self.db.conn.execute('DELETE FROM inventory_signals WHERE retailer=? AND url=?',
                                 (p.retailer, p.url))
        self.db.conn.execute('INSERT INTO inventory_events(retailer,url,observed_at,source,before_json,after_json) '
                             'VALUES (?,?,?,?,?,?)', (p.retailer, p.url, now(), source,
                              json.dumps(facts(before)) if before else None, json.dumps(facts(p))))

    def _sizes(self, p, source, complete):
        old = self.db.conn.execute('SELECT * FROM inventory_sizes WHERE retailer=? AND url=?',
                                   (p.retailer, p.url)).fetchall()
        sizes = {(s.system.upper(), s.label): s for s in p.sizes}
        for row in old:
            key = row['system'], row['label']
            if key not in sizes:
                sizes[key] = RetailSize(label=row['label'], system=row['system'],
                    us_size=row['us_size'], in_stock=False if complete else None)
        for (system, label), s in sizes.items():
            self.db.conn.execute('''INSERT INTO inventory_sizes VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(retailer,url,system,label) DO UPDATE SET
                in_stock=excluded.in_stock,us_size=excluded.us_size,price=excluded.price,
                currency=excluded.currency,ean=excluded.ean,observed_at=excluded.observed_at,
                source=excluded.source''',
                (p.retailer, p.url, system, label, s.in_stock, s.us_size, s.price,
                 s.currency or p.currency, s.ean, now(), source))

    def catalog(self, p):
        old = self.product(p.retailer, p.url)
        state = self.state(p.retailer, p.url)
        changed = state is None or state['catalog_hash'] != digest(p)
        merged = p.model_copy(deep=True)
        identity = old is not None and same_identity(old, p)
        if identity:
            if not p.sizes:
                merged.sizes = old.sizes
            else:
                previous = {(s.system.upper(), s.label): s for s in old.sizes}
                for size in merged.sizes:
                    known = previous.get((size.system.upper(), size.label))
                    if known:
                        size.us_size, size.ean = known.us_size, known.ean
                        size.uk_size = known.uk_size
                current = {(s.system.upper(), s.label) for s in merged.sizes}
                merged.sizes.extend(s.model_copy(update={'in_stock': False, 'price': None})
                    for key, s in previous.items() if key not in current)
            if state and state['stock_checked_at']:
                if not changed:
                    merged = old.model_copy(deep=True)
            if not p.in_stock:
                merged.in_stock = False
                merged.sizes = [s.model_copy(update={'in_stock': False}) for s in merged.sizes]
        elif old:
            with self.db.conn:
                self.db.conn.execute('DELETE FROM inventory_sizes WHERE retailer=? AND url=?',
                                     (p.retailer, p.url))
            # The previous item at this URL no longer has stock at this listing.
            self.db.sync_alert_stock(old.model_copy(update={'in_stock': False}))
        self.db.upsert_retail_product(merged)
        with self.db.conn:
            self.db.conn.execute("""INSERT OR IGNORE INTO inventory_state
                (retailer,url,product_key,backfill_pending) VALUES (?,?,?,0)""",
                (p.retailer, p.url, product_key(p)))
            self.db.conn.execute("""UPDATE inventory_state SET catalog_seen_at=?,catalog_hash=?,product_key=?,
                revision=revision+?,next_stock_at=CASE WHEN ? THEN '' ELSE next_stock_at END,
                next_bid_at=CASE WHEN ? THEN '' ELSE next_bid_at END WHERE retailer=? AND url=?""",
                (now(), digest(p), product_key(p), int(changed), changed, changed, p.retailer, p.url))
            # Listed again after retirement: check its page and bids at once.
            if self.db.conn.execute("""DELETE FROM inventory_missing WHERE retailer=? AND url=?
                    AND retired_at IS NOT NULL""", (p.retailer, p.url)).rowcount:
                self.db.conn.execute("""UPDATE inventory_state SET next_stock_at='',next_bid_at=''
                    WHERE retailer=? AND url=?""", (p.retailer, p.url))
            if changed:
                self._event(p, 'catalog', old)
            if (p.sizes or not p.in_stock) and (changed or not state['stock_checked_at'] or not identity
                                                or (old.in_stock and not p.in_stock)):
                self._sizes(merged, 'catalog', True)
        self.db.sync_alert_stock(merged)
        return changed

    def detail(self, p, refresh_seconds, *, source='product_page'):
        old, state = self.product(p.retailer, p.url), self.state(p.retailer, p.url)
        if old is not None and not same_identity(old, p):
            raise ValueError('Inventory detail changed product identity')
        if old:
            present = {(s.system.upper(), s.label) for s in p.sizes}
            p.sizes.extend(s.model_copy(update={
                'in_stock': None if p.size_stock_unverified or source == 'browser_pickup' else False,
                'price': None})
                for s in old.sizes if (s.system.upper(), s.label) not in present)
        if state is None:
            self.catalog(p)
            state = self.state(p.retailer, p.url)
        changed = state['stock_hash'] != digest(p)
        self.db.upsert_retail_product(p)
        with self.db.conn:
            retry = self.db.conn.execute(
                'DELETE FROM inventory_rechecks WHERE retailer=? AND url=?',
                (p.retailer, p.url)).rowcount
            retry += self.db.conn.execute(
                'DELETE FROM inventory_missing WHERE retailer=? AND url=?',
                (p.retailer, p.url)).rowcount
            self.db.conn.execute("""UPDATE inventory_state SET stock_checked_at=?,stock_hash=?,stock_error=NULL,
                next_stock_at=?,revision=revision+?,product_key=?,
                next_bid_at=CASE WHEN ? OR (? AND bid_error IS NULL)
                    OR goat_status IN ('stock_pending','stock_unverified') THEN '' ELSE next_bid_at END,
                goat_status=CASE WHEN goat_status IN ('stock_pending','stock_unverified') THEN 'stock_ready' ELSE goat_status END
                WHERE retailer=? AND url=?""", (now(), digest(p), later(refresh_seconds),
                    int(changed), product_key(p), changed, retry, p.retailer, p.url))
            self._sizes(p, source, not p.size_stock_unverified and source != 'browser_pickup')
            if changed:
                self._event(p, source, old)
        self.db.sync_alert_stock(p)
        return changed

    def stock_failed(self, retailer, url, error, retry_seconds):
        with self.db.conn:
            self.db.conn.execute('DELETE FROM inventory_rechecks WHERE retailer=? AND url=?', (retailer, url))
            self.db.conn.execute('UPDATE inventory_state SET stock_error=?,next_stock_at=? '
                'WHERE retailer=? AND url=?', (str(error)[:300], later(retry_seconds), retailer, url))
            if page_missing(error):
                self._record_missing(retailer, url)

    def request_stock(self, item):
        """Queue source work; never bypass a failed page's retry deadline."""
        with self.db.conn:
            self.db.conn.execute("""UPDATE inventory_state SET
                next_stock_at=CASE WHEN stock_error IS NULL THEN '' ELSE next_stock_at END,
                goat_status='stock_pending' WHERE retailer=? AND url=?""",
                (item['retailer'], item['url']))

    def retry_confirmation(self, retailer, url, observed_at):
        """One priority turn after an inconclusive product page, only when due.

        A missed confirmation is neither a price/stock change nor a sale.
        No stock, bid or delivery state is inferred from this scheduling hint.
        """
        with self.db.conn:
            return self.db.conn.execute("""INSERT OR IGNORE INTO inventory_rechecks
                SELECT retailer,url,? FROM inventory_state WHERE retailer=? AND url=?
                AND coalesce(stock_checked_at,'')<?""", (observed_at, retailer, url, observed_at)).rowcount

    def due_stock(self, retailer, limit, *, fair=False):
        # Preserve a first healthy slot and regular oldest-due turns. During
        # recovery prefer pages seen in the live catalog over retired URLs.
        retry = []
        at = now()
        active = NOT_RETIRED.format('inventory_state')
        if limit >= 2 and fair:
            retry = self.db.conn.execute("""SELECT * FROM inventory_state WHERE retailer=?
                AND next_stock_at<=? AND stock_error IS NOT NULL""" + active + """
                ORDER BY next_stock_at,url LIMIT ?""", (retailer, at, limit // 2)).fetchall()
        elif limit >= 2:
            retry = self.db.conn.execute("""SELECT i.* FROM inventory_rechecks q
                JOIN inventory_state i USING(retailer,url)
                WHERE q.retailer=? AND i.next_stock_at<=? AND q.requested_at>=?""" + NOT_RETIRED.format('i') + """
                ORDER BY q.requested_at,i.url LIMIT ?""", (retailer, at, later(-72*3600), limit // 2)).fetchall()
            slots = max(0, limit // 3 - len(retry))
            if slots:
                retry.extend(self.db.conn.execute("""SELECT * FROM inventory_state WHERE retailer=?
                    AND next_stock_at<=? AND stock_error IS NOT NULL AND catalog_seen_at>=?
                    AND stock_error NOT LIKE 'HTTP 404%' AND stock_error NOT LIKE 'HTTP 410%'
                    AND stock_error NOT LIKE 'Product URL returned search results%'
                    ORDER BY next_stock_at,url LIMIT ?""", (retailer, at, later(-86400), slots)))
        priority = ("" if fair else """profitable DESC,
            EXISTS(SELECT 1 FROM inventory_signals z WHERE z.retailer=inventory_state.retailer
                AND z.url=inventory_state.url AND z.reason!='new') DESC,
            coalesce(stock_error IS NULL AND julianday(next_stock_at)-julianday(stock_checked_at)<0.0125, 0) DESC,
            EXISTS(SELECT 1 FROM retail_watch w WHERE w.retailer=inventory_state.retailer
                AND w.url=inventory_state.url AND w.best_profit>0
                AND w.checked_at>=strftime('%Y-%m-%dT%H:%M:%S','now','-72 hours')) DESC,
            (goat_status='stock_pending') DESC,
            EXISTS(SELECT 1 FROM goat_products g WHERE g.stockx_product_id='sku:'||product_key AND g.found=1) DESC,
            EXISTS(SELECT 1 FROM stockx_products x WHERE x.cache_key=product_key AND x.found=1 AND x.confidence=1) DESC,""")
        rows = self.db.conn.execute("""SELECT * FROM inventory_state WHERE retailer=? AND next_stock_at<=?""" + active + """
            ORDER BY (stock_error IS NOT NULL),""" + priority + "coalesce(stock_checked_at,''),next_stock_at,url LIMIT ?",
            (retailer, at, limit)).fetchall()
        if not retry or not rows:
            return rows
        return list({r['url']: r for r in [rows[0], *retry, *rows[1:]]}.values())[:limit]

    def due_bids(self, retailer, limit, preferred_keys=(), *, fair=False, wait_for_stock=False):
        # A reserved fairness turn ignores changing priority flags. Sorting by
        # the last actual assessment prevents stock/catalog churn from keeping
        # an already-due listing behind dirty or profitable work forever.
        # A large stream of newly refreshed unmatched listings must not keep
        # existing seller markets behind stock_ready forever after an outage.
        # This is only a queue hint: execution still checks exact SKU, actual
        # stock digest/age, supported size, quote freshness and spending bounds.
        # The reserved fair turn remains independent of these priority flags.
        order = ("coalesce(bid_checked_at,''),next_bid_at,url" if fair else
                 "(product_key IN (SELECT value FROM json_each(?))) DESC,"
                 "profitable DESC,"
                 # SQLite sorts false ahead of NULL in descending order. Keep
                 # healthy listings ahead of stock failures even without signals.
                 "(stock_error IS NULL) DESC,"
                 "(coalesce(signal,'') IN ('price_drop','restock')) DESC,"
                 "(coalesce(signal,'')='new') DESC,"
                 "EXISTS(SELECT 1 FROM goat_products g "
                 "WHERE g.stockx_product_id='sku:'||inventory_state.product_key AND g.found=1) DESC,"
                 "(goat_status='stock_ready') DESC,backfill_pending DESC,"
                 "(revision!=priced_revision) DESC,next_bid_at,url")
        params = ((retailer, now(), limit) if fair else
                  (retailer, now(), json.dumps(list(preferred_keys)), limit))
        # A pending listing was already screened. detail() wakes even an
        # unchanged stock check, and catalog changes clear next_bid_at.
        ready = " AND (goat_status!='stock_pending' OR next_bid_at='')" if wait_for_stock else ""
        return self.db.conn.execute("""SELECT inventory_state.*,
            (SELECT reason FROM inventory_signals z WHERE z.retailer=inventory_state.retailer
              AND z.url=inventory_state.url) AS signal
            FROM inventory_state WHERE retailer=? AND next_bid_at<=?""" + ready +
            PAGE_PRESENT.format('inventory_state') + " ORDER BY " + order + " LIMIT ?", params).fetchall()

    def due_listing(self, retailer, url, wait_for_stock):
        """Only queue identities are reusable. Read current facts and signal together."""
        row = self.listing(retailer, url)
        if row and row['next_bid_at'] > now():
            return None
        if row and wait_for_stock and row['goat_status'] == 'stock_pending' and row['next_bid_at']:
            return None
        return row

    def listing(self, retailer, url):
        return self.db.conn.execute("""SELECT i.*,z.reason AS signal FROM inventory_state i
            LEFT JOIN inventory_signals z USING(retailer,url)
            WHERE i.retailer=? AND i.url=?""", (retailer, url)).fetchone()

    def priced(self, item, status, error, refresh_seconds, profitable=False):
        """A concurrent stock revision remains dirty for an immediate recheck."""
        error = str(error)[:300] if error else None
        with self.db.conn:
            # A stock batch can finish while a StockX-only evaluation awaits
            # network I/O. Its wakeup must survive the older pending result,
            # including an unchanged stock hash/revision.
            current = self.state(item['retailer'], item['url'])
            completed = (status in ('stock_pending', 'stock_unverified') and
                (current['goat_status'] == 'stock_ready' or
                 current['stock_checked_at'] != item['stock_checked_at']))
            if completed:
                status, error = 'stock_ready', None
            if (not error and item['revision'] == current['revision'] and
                    status not in ('stock_pending','stock_ready','stock_unverified','unavailable','pilot_deferred')):
                self.db.conn.execute('DELETE FROM inventory_signals WHERE retailer=? AND url=?',
                                     (item['retailer'], item['url']))
            self.db.conn.execute("""UPDATE inventory_state SET bid_checked_at=?,goat_status=?,bid_error=?,
                bid_attempts=bid_attempts+1,profitable=CASE WHEN ? IS NULL THEN ? ELSE profitable END,
                backfill_pending=CASE WHEN ? IS NULL OR bid_attempts>=1 THEN 0 ELSE backfill_pending END,
                priced_revision=CASE WHEN revision=? AND ? IS NULL THEN ? ELSE priced_revision END,
                next_bid_at=CASE WHEN ? OR revision!=? THEN '' ELSE ? END WHERE retailer=? AND url=?""",
                (now(), status, error, error, int(profitable), error,
                 item['revision'], error, item['revision'], completed, item['revision'],
                 later(refresh_seconds), item['retailer'], item['url']))

    def prune(self, days=30):
        expired = later(-72*3600)
        if self.db.conn.execute('SELECT 1 FROM inventory_rechecks WHERE requested_at<? LIMIT 1',
                                (expired,)).fetchone():
            with self.db.conn:
                self.db.conn.execute('DELETE FROM inventory_rechecks WHERE requested_at<?', (expired,))
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        if self.db.conn.execute('SELECT 1 FROM inventory_events WHERE observed_at<? LIMIT 1',
                                (cutoff,)).fetchone():
            with self.db.conn:
                self.db.conn.execute('''DELETE FROM inventory_events WHERE id IN
                    (SELECT id FROM inventory_events WHERE observed_at<? ORDER BY observed_at LIMIT 500)''',
                    (cutoff,))


def inventory_summary(conn):
    return [dict(r) for r in conn.execute("""SELECT s.retailer,count(*) listings,
        count(DISTINCT s.product_key) products,sum(r.in_stock) in_stock,
        sum(s.stock_checked_at IS NOT NULL) stock_checked,sum(s.backfill_pending) initial_bid_checks_left,
        max(s.catalog_seen_at) last_catalog_update,max(s.stock_checked_at) last_stock_check,
        max(s.bid_checked_at) last_bid_check,sum(s.stock_error IS NOT NULL) stock_errors,
        sum(s.bid_error IS NOT NULL) bid_errors FROM inventory_state s JOIN retail_products r
        ON r.retailer=s.retailer AND r.url=s.url GROUP BY s.retailer""")]
