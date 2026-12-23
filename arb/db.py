"""SQLite state: retail snapshots, StockX catalog cache, market snapshots,
opportunity dedup, review queue, API request budget, scan history."""
from __future__ import annotations

import json
import asyncio
import re
import sqlite3
import time
from weakref import WeakValueDictionary
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from .models import (GoatProduct, GoatSizeQuote, MarketData, Product,
                     StockXProduct, StockXVariant)
from .matching import normalize_style_code, style_ids_match


def _style_expression(field):
    # Do not concatenate separate SKUs in a slash/comma listing. Only normalize
    # ordinary punctuation, and keep the query identical to the SQLite index.
    return ("CASE WHEN json_valid(product_json) THEN "
            f"upper(replace(replace(replace(replace(json_extract(product_json,'$.{field}'),"
            "'-',''),' ',''),'_',''),'.','')) END")


_STYLE_SX = _style_expression("style_id")
_STYLE_GOAT = _style_expression("sku")

# Columns added after the first deployments; SQLite has no "ADD COLUMN IF NOT
# EXISTS", so they are applied defensively at open time.
_MIGRATIONS = [
    "ALTER TABLE retail_products ADD COLUMN on_sale INTEGER DEFAULT 0",
    "ALTER TABLE retail_products ADD COLUMN list_price REAL",
    "ALTER TABLE retail_products ADD COLUMN product_json TEXT",
    "ALTER TABLE sales ADD COLUMN venue TEXT DEFAULT 'stockx'",
]

SCHEMA = """
CREATE TABLE IF NOT EXISTS retail_products (
    retailer     TEXT NOT NULL,
    url          TEXT NOT NULL,
    style_code   TEXT,
    name         TEXT,
    brand        TEXT,
    price        REAL,
    currency     TEXT,
    sizes_json   TEXT,
    in_stock     INTEGER,
    on_sale      INTEGER DEFAULT 0,   -- marked down right now
    list_price   REAL,                -- pre-markdown price, when the shop states it
    first_seen   TEXT,
    last_seen    TEXT,
    product_json TEXT,
    PRIMARY KEY (retailer, url)
);
CREATE TABLE IF NOT EXISTS stockx_products (
    cache_key    TEXT PRIMARY KEY,          -- normalized style code
    found        INTEGER NOT NULL,          -- 0 = negative cache
    product_json TEXT,
    confidence   REAL,
    resolved_at  TEXT
);
CREATE TABLE IF NOT EXISTS stockx_variants (
    product_id   TEXT NOT NULL,
    variant_id   TEXT NOT NULL,
    variant_json TEXT,
    PRIMARY KEY (product_id, variant_id)
);
-- How close each matched product last came to being profitable. Drives how
-- often we spend an API call re-checking its bids: near-misses are watched
-- closely, hopeless ones rarely. Without this, a flat refresh of everything
-- would burn the whole daily budget on shoes whose bid is 13% of retail.
CREATE TABLE IF NOT EXISTS sku_watch (
    product_id  TEXT PRIMARY KEY,
    best_profit REAL,          -- best sell-now profit at last evaluation
    checked_at  TEXT
);
CREATE TABLE IF NOT EXISTS retail_watch (
    product_id TEXT NOT NULL,
    retailer TEXT NOT NULL,
    url TEXT NOT NULL,
    best_profit REAL,
    checked_at TEXT NOT NULL,
    PRIMARY KEY (product_id, retailer, url)
);
CREATE TABLE IF NOT EXISTS stockx_gtins (
    gtin         TEXT PRIMARY KEY,          -- EAN/UPC printed on the shoe box
    found        INTEGER NOT NULL,          -- 0 = StockX has no such barcode
    variant_json TEXT,
    resolved_at  TEXT
);
CREATE TABLE IF NOT EXISTS market_snapshots (
    variant_id   TEXT PRIMARY KEY,
    product_id   TEXT,
    fetched_at   TEXT,
    data_json    TEXT
);
CREATE TABLE IF NOT EXISTS market_history (
    variant_id   TEXT,
    fetched_at   TEXT,
    lowest_ask   REAL,
    highest_bid  REAL
);
CREATE TABLE IF NOT EXISTS packet_finds (
    product_id TEXT NOT NULL, size TEXT NOT NULL, first_seen TEXT NOT NULL,
    PRIMARY KEY (product_id, size)
);
CREATE TABLE IF NOT EXISTS opportunities (
    key           TEXT PRIMARY KEY,
    first_alerted TEXT,
    last_alerted  TEXT,
    last_profit   REAL,
    was_in_stock  INTEGER DEFAULT 1,
    payload_json  TEXT
);
CREATE TABLE IF NOT EXISTS review_queue (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT,
    retailer      TEXT,
    url           TEXT,
    style_code    TEXT,
    reason        TEXT,
    detail_json   TEXT,
    resolved      INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS api_requests (
    ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS scan_log (
    started_at    TEXT,
    retailer      TEXT,
    products_seen INTEGER,
    candidates    INTEGER,
    opportunities INTEGER,
    alerts_sent   INTEGER
);
-- Completed sales, entered by hand after money actually lands. This is the
-- only place REAL outcomes live: everything else in this DB is a prediction.
-- Comparing predicted_payout against payout_eur is what tells us whether the
-- fee model matches reality (the first logged sale showed the model EUR 3.80
-- optimistic, because shipping_to_stockx_eur was set below the true label cost).
CREATE TABLE IF NOT EXISTS sales (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    sold_at           TEXT,
    retailer          TEXT,
    style_code        TEXT,
    title             TEXT,
    size_label        TEXT,
    variant_id        TEXT,
    paid_eur          REAL,      -- landed cost you actually paid
    bid_eur           REAL,      -- the bid you sold into
    payout_eur        REAL,      -- what StockX actually paid you
    predicted_payout  REAL,      -- what the fee model said you would get
    note              TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    k TEXT PRIMARY KEY,
    v TEXT
);
-- GOAT (via Packet / pckt.sh). Keyed on the StockX product, because that is what the
-- retail listing already resolved to: one StockX product -> one GOAT template.
CREATE TABLE IF NOT EXISTS goat_products (
    stockx_product_id TEXT PRIMARY KEY,
    found             INTEGER NOT NULL,     -- 0 = negative cache
    product_json      TEXT,
    resolved_at       TEXT
);
CREATE TABLE IF NOT EXISTS goat_snapshots (
    goat_product_id TEXT PRIMARY KEY,
    fetched_at      TEXT,
    quotes_json     TEXT,                   -- parsed: [GoatSizeQuote]
    raw_json        TEXT                    -- Packet's body, for debugging the parser
);
-- Daily reads in a row that found no bid at all. Any bid removes the row.
CREATE TABLE IF NOT EXISTS goat_empty_books (
    goat_product_id TEXT PRIMARY KEY,
    streak          INTEGER NOT NULL,
    counted_at      TEXT NOT NULL
);
-- Packet bills weighted credits per request (Alias prices 1, FX rate 0.5),
-- so this records credits spent, not just timestamps.
CREATE TABLE IF NOT EXISTS goat_api_requests (
    ts   TEXT NOT NULL,
    cost REAL NOT NULL DEFAULT 1
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# Sportland's country shops and outlets are separate hostnames on one
# platform. Pacing each hostname on its own let the scanner send seven
# independent request streams at that platform (about 740 connections an hour
# from 2026-12-16), and on 2026-12-18 every one of those hostnames began
# answering 403. They share one request turn and one quiet period.
_SPORTLAND_GROUP = re.compile(r"(?:[a-z0-9-]+\.)?sportland\.(?:ee|lv|lt|fi)")


def pacing_host(host: str) -> str:
    """The host whose turn and cooldown a request to `host` must use."""
    return "sportland.ee" if _SPORTLAND_GROUP.fullmatch(host or "") else host


# One request every ten seconds across the whole group is at most 360 an hour,
# close to the 210-280 connections an hour that ran without refusals for weeks.
# Since the 2026-12-18 refusal: 100 requests an hour, Estonia only. Raise this
# by hand, after at least three days of normal answers. Nothing raises it alone.
SPORTLAND_GROUP_DELAY_S = 36.0
# The published sitemap is over 10 MB. Reading it every 15 minutes was about
# 1 GB a day for a file that lists the same products for hours.
SPORTLAND_SITEMAP_HOURS = 6.0
# A refusal is an answer, not a transient fault. While refused, the hosted
# browser asks once a day for the whole group and every other client stays quiet.
SPORTLAND_REFUSAL_STREAK = "sportland:refusal_streak"
SPORTLAND_RETRY_S = 86400
SPORTLAND_ATTEMPT = "sportland:attempt"        # start of the last daily check
SPORTLAND_RESUMED = "sportland:resumed_at"     # first normal answer after a refusal


def sportland_refusal_pause(streak: int) -> int:
    return SPORTLAND_RETRY_S


class Database:
    @classmethod
    def open_worker(cls, path: Path):
        """Join an existing scanner DB without re-running migrations or taking a writer lock."""
        db = cls.__new__(cls)
        db.conn = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=rw', uri=True, timeout=20)
        db.conn.row_factory = sqlite3.Row
        db._alert_locks = WeakValueDictionary()
        return db

    def __init__(self, path: Path | str):
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        # A server-only pre-Packet release used a different GOAT cache schema.
        # Retain it intact for rollback, then let SCHEMA create the new cache.
        old_goat = {r[1] for r in self.conn.execute("PRAGMA table_info(goat_products)")}
        if old_goat and "stockx_product_id" not in old_goat:
            if old_goat != {"cache_key", "found", "goat_id", "slug", "sku", "resolved_at"}:
                raise RuntimeError("Unrecognized legacy GOAT cache schema; migration refused")
            suffix = 0
            while True:
                archive = "goat_products_legacy" + (f"_{suffix}" if suffix else "")
                if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name=?", (archive,)).fetchone():
                    break
                suffix += 1
            self.conn.execute(f"ALTER TABLE goat_products RENAME TO {archive}")
        self.conn.executescript(SCHEMA)
        if not self.kv_get('packet:finds_initialized'):
            # Seed from surviving alert records once. A later update to an
            # opportunity must never erase or recount a previous Alias find.
            with self.conn:
                self._packet_finds()
                self.conn.execute("INSERT OR IGNORE INTO kv VALUES ('packet:finds_initialized','1')")
        retail_payload_added = False
        for statement in _MIGRATIONS:
            try:
                self.conn.execute(statement)
                if "ADD COLUMN product_json" in statement:
                    retail_payload_added = True
            except sqlite3.OperationalError as e:
                if "duplicate column name" not in str(e).lower():
                    raise
        self.conn.commit()
        if retail_payload_added:
            # Earlier retail rows omitted metadata that alert payloads kept.
            # Recover known identities only; current price/stock columns remain
            # authoritative and every replay still requires page confirmation.
            self.conn.execute("""UPDATE retail_products SET product_json=(
                SELECT json_extract(o.payload_json, '$.retail') FROM opportunities o
                WHERE json_valid(o.payload_json)
                  AND json_extract(o.payload_json, '$.retail.retailer')=retail_products.retailer
                  AND json_extract(o.payload_json, '$.retail.url')=retail_products.url
                ORDER BY o.last_alerted DESC LIMIT 1)
                WHERE product_json IS NULL""")
            self.conn.commit()
        self._alert_locks = WeakValueDictionary()
        self.conn.executescript(f"""
            CREATE INDEX IF NOT EXISTS idx_api_ts ON api_requests(ts);
            CREATE INDEX IF NOT EXISTS idx_stockx_style ON stockx_products({_STYLE_SX}) WHERE found=1;
            CREATE INDEX IF NOT EXISTS idx_goat_style ON goat_products({_STYLE_GOAT}) WHERE found=1;
            CREATE INDEX IF NOT EXISTS idx_scan_retailer_time ON scan_log(retailer, started_at DESC);
            CREATE INDEX IF NOT EXISTS idx_market_history_time ON market_history(fetched_at);
            CREATE INDEX IF NOT EXISTS idx_scan_time ON scan_log(started_at);
            CREATE INDEX IF NOT EXISTS idx_retail_style ON retail_products(style_code, retailer);
            CREATE INDEX IF NOT EXISTS idx_stockx_coverage ON stockx_products(cache_key COLLATE NOCASE,found);
            CREATE INDEX IF NOT EXISTS idx_retail_stock_summary ON retail_products(retailer,url,in_stock);
            CREATE INDEX IF NOT EXISTS idx_watch_upside ON retail_watch(retailer,url,checked_at)
                WHERE best_profit>0;
            CREATE INDEX IF NOT EXISTS idx_active_alert_url ON opportunities(
                CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.retail.url') END)
                WHERE was_in_stock=1;
            CREATE INDEX IF NOT EXISTS idx_snapshot_time ON market_snapshots(fetched_at);
            CREATE INDEX IF NOT EXISTS idx_review_open ON review_queue(resolved, url, reason);
            CREATE INDEX IF NOT EXISTS idx_resolution_product ON stockx_products(
                json_extract(product_json, '$.product_id')) WHERE found=1;
            CREATE INDEX IF NOT EXISTS idx_gtin_product ON stockx_gtins(
                json_extract(variant_json, '$.product_id')) WHERE found=1;
            CREATE INDEX IF NOT EXISTS idx_retail_normalized_style ON retail_products(
                upper(trim(style_code)));
            CREATE INDEX IF NOT EXISTS idx_retail_ean ON retail_products(
                json_extract(product_json, '$.ean'));
        """)

    def close(self) -> None:
        self.conn.close()

    def alert_lock(self, key: str) -> asyncio.Lock:
        lock = self._alert_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._alert_locks[key] = lock
        return lock

    def prune_diagnostics_batch(self, market_days: int, scan_days: int, limit: int = 1000):
        """Bound each inventory-loop cleanup by row count. Never lock a writer for an empty sweep."""
        if min(market_days, scan_days, limit) < 1:
            raise ValueError("Invalid history retention or batch size")
        now = datetime.now(timezone.utc)
        for table, column, days in (('market_history', 'fetched_at', market_days),
                                    ('scan_log', 'started_at', scan_days)):
            before = (now - timedelta(days=days)).isoformat()
            if self.conn.execute(f"SELECT 1 FROM {table} WHERE {column}<? LIMIT 1", (before,)).fetchone():
                with self.conn:
                    self.conn.execute(f"""DELETE FROM {table} WHERE rowid IN
                        (SELECT rowid FROM {table} WHERE {column}<? ORDER BY {column} LIMIT ?)""",
                        (before, limit))

    def prune_history(self, market_days: int, scan_days: int) -> None:
        """Bound diagnostic history. Sales, alerts and current state are retained."""
        if market_days < 1 or scan_days < 1:
            raise ValueError("history retention must be at least one day")
        now = datetime.now(timezone.utc)
        with self.conn:
            self.conn.execute("DELETE FROM market_history WHERE fetched_at < ?",
                              ((now - timedelta(days=market_days)).isoformat(),))
            self.conn.execute("DELETE FROM scan_log WHERE started_at < ?",
                              ((now - timedelta(days=scan_days)).isoformat(),))
            self.conn.execute("DELETE FROM retail_watch WHERE checked_at < ?",
                              ((now - timedelta(hours=48)).isoformat(),))

    # -- kv ------------------------------------------------------------------
    def kv_get(self, key: str) -> Optional[str]:
        row = self.conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else None

    def kv_set(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO kv (k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
            (key, value))
        self.conn.commit()

    # -- retail products -----------------------------------------------------
    def upsert_retail_product(self, p: Product) -> dict:
        """Store latest sighting; returns {is_new, price_dropped, restocked, old_price}."""
        row = self.conn.execute(
            "SELECT price, in_stock FROM retail_products WHERE retailer=? AND url=?",
            (p.retailer, p.url)).fetchone()
        flags = {"is_new": row is None, "price_dropped": False, "restocked": False,
                 "old_price": row["price"] if row else None}
        if row is not None:
            if row["price"] is not None and p.price < row["price"] - 0.01:
                flags["price_dropped"] = True
            if not row["in_stock"] and p.in_stock:
                flags["restocked"] = True
        sizes_json = json.dumps([s.model_dump() for s in p.sizes])
        self.conn.execute(
            """INSERT INTO retail_products
               (retailer, url, style_code, name, brand, price, currency, sizes_json,
                in_stock, on_sale, list_price, first_seen, last_seen, product_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(retailer, url) DO UPDATE SET
                 style_code=excluded.style_code, name=excluded.name, brand=excluded.brand,
                 price=excluded.price, currency=excluded.currency,
                 sizes_json=excluded.sizes_json, in_stock=excluded.in_stock,
                 on_sale=excluded.on_sale, list_price=excluded.list_price,
                 last_seen=excluded.last_seen, product_json=excluded.product_json""",
            (p.retailer, p.url, p.style_code, p.name, p.brand, p.price, p.currency,
             sizes_json, int(p.in_stock), int(p.on_sale), p.list_price,
             _now(), _now(), p.model_dump_json()))
        if not p.in_stock:
            self.conn.execute("DELETE FROM retail_watch WHERE retailer=? AND url=?",
                              (p.retailer, p.url))
        self.conn.commit()
        return flags

    def find_by_style_code(self, retailer: str, style_code: str) -> Optional[dict]:
        """Same shoe at another storefront, if we've seen it there."""
        row = self.conn.execute(
            "SELECT name, price, currency, in_stock, url, sizes_json "
            "FROM retail_products WHERE retailer=? AND style_code=? LIMIT 1",
            (retailer, style_code)).fetchone()
        return dict(row) if row else None

    # -- stockx catalog cache ------------------------------------------------
    def _same_code(self, code, *, goat=False):
        """Recover the one unambiguous exact product across other cache keys."""
        key = normalize_style_code(code)
        if len(key) < 5 or any(c in code for c in "/,:"):
            return None
        if goat:
            query = f"SELECT product_json, 1 FROM goat_products WHERE found=1 AND {_STYLE_GOAT}=?"
        else:
            query = (f"SELECT product_json, confidence FROM stockx_products WHERE found=1 "
                     f"AND confidence>=0.95 AND {_STYLE_SX}=?")
        hit = None
        score = 0.0
        for payload, confidence in self.conn.execute(query, (key,)):
            try:
                p = (GoatProduct if goat else StockXProduct).model_validate_json(payload)
            except (TypeError, ValueError):
                return None
            if goat and not p.slug:
                continue
            if not style_ids_match(code, p.sku if goat else p.style_id,
                                   p.name if goat else p.title):
                continue
            if hit and (hit.product_id != p.product_id or
                        (goat and (hit.slug, hit.gender) != (p.slug, p.gender))):
                return None
            hit = p
            score = max(score, confidence)
        return (hit, score) if hit else None

    def get_resolution(self, cache_key: str, negative_ttl_days: int
                       ) -> Optional[tuple[Optional[StockXProduct], float]]:
        """None = never resolved (or negative cache expired).
        (None, 0.0) = cached 'not on StockX'. (product, confidence) = hit."""
        row = self.conn.execute(
            "SELECT * FROM stockx_products WHERE cache_key=?", (cache_key,)).fetchone()
        if not row or not row["found"] or row["confidence"] < .95:
            exact = self._same_code(cache_key)
            if exact:
                return exact
        if row is None:
            return None
        if not row["found"]:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["resolved_at"])
            if age > timedelta(days=negative_ttl_days):
                return None
            return (None, 0.0)
        return (StockXProduct.model_validate_json(row["product_json"]), row["confidence"])

    def record_sale(self, *, retailer: str, style_code: Optional[str],
                    title: Optional[str], size_label: Optional[str],
                    variant_id: Optional[str], paid_eur: float,
                    bid_eur: Optional[float], payout_eur: float,
                    predicted_payout: Optional[float],
                    note: str = "", venue: str = "stockx") -> int:
        """Log a completed sale. Returns the new row id."""
        cur = self.conn.execute(
            """INSERT INTO sales (sold_at, retailer, style_code, title,
                                  size_label, variant_id, paid_eur, bid_eur,
                                  payout_eur, predicted_payout, note, venue)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
            (_now(), retailer, style_code, title, size_label, variant_id,
             paid_eur, bid_eur, payout_eur, predicted_payout, note, venue))
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def sales(self) -> list:
        return self.conn.execute(
            "SELECT * FROM sales ORDER BY sold_at").fetchall()

    def drop_resolution(self, cache_key: str) -> None:
        """Forget a cached match. Used when a cached hit no longer satisfies the
        current matching rules, so a logic fix can heal already-poisoned rows
        instead of only applying to codes nobody has looked up yet."""
        self.conn.execute("DELETE FROM stockx_products WHERE cache_key=?",
                          (cache_key,))
        self.conn.commit()

    def put_resolution(self, cache_key: str, product: Optional[StockXProduct],
                       confidence: float) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO stockx_products VALUES (?,?,?,?,?)",
            (cache_key, int(product is not None),
             product.model_dump_json() if product else None, confidence, _now()))
        self.conn.commit()

    def get_watch(self, product_id: str) -> Optional[dict]:
        row = self.conn.execute(
            "SELECT best_profit, checked_at FROM sku_watch WHERE product_id=?",
            (product_id,)).fetchone()
        return dict(row) if row else None

    def stockx_product_by_id(self, product_id: str) -> Optional[StockXProduct]:
        row = self.conn.execute("SELECT product_json FROM stockx_products WHERE found=1 "
                                "AND json_extract(product_json, '$.product_id')=? LIMIT 1",
                                (product_id,)).fetchone()
        return StockXProduct.model_validate_json(row[0]) if row else None

    def put_watch(self, product_id: str, best_profit: Optional[float],
                  retailer: Optional[str] = None, url: Optional[str] = None,
                  checked_at: Optional[str] = None) -> None:
        stamp = checked_at or _now()
        if retailer is not None and url is not None:
            self.conn.execute("INSERT OR REPLACE INTO retail_watch VALUES (?,?,?,?,?)",
                              (product_id, retailer, url, best_profit, stamp))
            cutoff = (datetime.now(timezone.utc) - timedelta(hours=48)).isoformat()
            row = self.conn.execute(
                "SELECT MAX(best_profit) AS best, MIN(checked_at) AS checked "
                "FROM retail_watch WHERE product_id=? AND checked_at>=?",
                (product_id, cutoff)).fetchone()
            best_profit, stamp = row["best"], row["checked"] or stamp
        self.conn.execute("INSERT OR REPLACE INTO sku_watch VALUES (?,?,?)",
                          (product_id, best_profit, stamp))
        self.conn.commit()

    def due_watches(self, min_profit: float, near_miss: float,
                    hot_ttl_minutes: int, warm_ttl_minutes: int,
                    limit: int) -> list[dict]:
        """Hot/warm SKUs whose bids are older than their tier allows.

        Feeds the watch-refresh loop. A product's re-check cadence used to be
        bounded by its RETAILER's scan interval, not its tier: a "hot" SKU at a
        retailer scanned every 120 minutes was re-priced every 120 minutes, and
        the 45-minute hot TTL never applied. Selecting by tier here decouples
        the two. Hot first, then by how close each came, so the scarce API
        slots go to the most promising SKU system-wide.
        """
        now = datetime.now(timezone.utc)
        hot_cut = (now - timedelta(minutes=hot_ttl_minutes)).isoformat()
        warm_cut = (now - timedelta(minutes=warm_ttl_minutes)).isoformat()
        rows = self.conn.execute(
            """SELECT product_id, best_profit, checked_at FROM sku_watch
               WHERE best_profit IS NOT NULL
                 AND best_profit >= ?
                 AND checked_at < CASE WHEN best_profit >= ? THEN ? ELSE ? END
               ORDER BY (best_profit >= ?) DESC, best_profit DESC
               LIMIT ?""",
            (min_profit - near_miss, min_profit, hot_cut, warm_cut,
             min_profit, limit)).fetchall()
        return [dict(r) for r in rows]

    def retail_rows_for_product(self, product_id: str,
                                max_age_hours: int = 48) -> list[dict]:
        """In-stock retail listings that resolved to this StockX product.

        Joins through the resolution cache: a retail row's style code is the
        cache key (or the cached product's own style_id) of the stockx_products
        row whose product_json carries this product_id. Only recently-seen,
        in-stock rows: a listing nobody has seen for two days is not something
        to spend a market-data call on.
        """
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(hours=max_age_hours)).isoformat()
        rows = self.conn.execute(
            """SELECT rp.* FROM retail_products rp
               WHERE (upper(trim(rp.style_code)) IN (
                        SELECT upper(trim(cache_key)) FROM stockx_products
                        WHERE found=1 AND json_extract(product_json, '$.product_id')=?
                        UNION
                        SELECT upper(trim(json_extract(product_json, '$.style_id')))
                        FROM stockx_products
                        WHERE found=1 AND json_extract(product_json, '$.product_id')=?)
                      OR json_extract(rp.product_json, '$.ean') IN (
                        SELECT gtin FROM stockx_gtins WHERE found=1
                        AND json_extract(variant_json, '$.product_id')=?))
                 AND rp.in_stock = 1
                 AND rp.last_seen > ?""",
            (product_id, product_id, product_id, cutoff)).fetchall()
        return [dict(r) for r in rows]

    def prior_best_profit(self, style_codes: list[str]) -> Optional[float]:
        """What the last evaluation of this shoe concluded, if anything.

        Used to ORDER candidates before any API call is spent: a product whose
        cached verdict was +EUR 76 should be re-priced before a thousand
        markdowns nobody has ever checked. None = never evaluated, or no bid.
        """
        keys = [k for k in style_codes if k]
        if not keys:
            return None
        row = self.conn.execute(
            """SELECT w.best_profit FROM stockx_products sp
                JOIN sku_watch w
                  ON w.product_id = json_extract(sp.product_json, '$.product_id')
                WHERE sp.found = 1 AND sp.cache_key IN (SELECT value FROM json_each(?))
                ORDER BY w.best_profit DESC LIMIT 1""",
            (json.dumps(keys),)).fetchone()
        return row["best_profit"] if row else None

    def get_gtin(self, gtin: str) -> Optional[tuple[Optional[StockXVariant]]]:
        """None = never looked up. (None,) = cached 'StockX has no such
        barcode'. (variant,) = hit. Barcodes are immutable, so no TTL."""
        row = self.conn.execute(
            "SELECT found, variant_json FROM stockx_gtins WHERE gtin=?",
            (gtin,)).fetchone()
        if row is None:
            return None
        if not row["found"]:
            return (None,)
        return (StockXVariant.model_validate_json(row["variant_json"]),)

    def put_gtin(self, gtin: str, variant: Optional[StockXVariant]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO stockx_gtins VALUES (?,?,?,?)",
            (gtin, int(variant is not None),
             variant.model_dump_json() if variant else None, _now()))
        self.conn.commit()

    def get_variants(self, product_id: str) -> list[StockXVariant]:
        rows = self.conn.execute(
            "SELECT variant_json FROM stockx_variants WHERE product_id=?",
            (product_id,)).fetchall()
        return [StockXVariant.model_validate_json(r["variant_json"]) for r in rows]

    def put_variants(self, product_id: str, variants: list[StockXVariant]) -> None:
        self.conn.executemany(
            "INSERT OR REPLACE INTO stockx_variants VALUES (?,?,?)",
            [(product_id, v.variant_id, v.model_dump_json()) for v in variants])
        self.conn.commit()

    # -- market data ---------------------------------------------------------
    def get_market_snapshot(self, variant_id: str, max_age_minutes: int
                            ) -> Optional[MarketData]:
        row = self.conn.execute(
            "SELECT * FROM market_snapshots WHERE variant_id=?", (variant_id,)).fetchone()
        if row is None:
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["fetched_at"])
        if age > timedelta(minutes=max_age_minutes):
            return None
        return MarketData.model_validate_json(row["data_json"])

    def put_market_data(self, product_id: str, md: MarketData) -> None:
        self.put_market_batch(product_id, [md])

    def put_market_batch(self, product_id, quotes):
        """Publish the complete StockX response and history in one short transaction."""
        snapshots, history = [], []
        for md in quotes:
            stamp = md.fetched_at.isoformat()
            snapshots.append((md.variant_id, product_id, stamp, md.model_dump_json()))
            history.append((md.variant_id, stamp, md.lowest_ask, md.highest_bid))
        with self.conn:
            self.conn.executemany("INSERT OR REPLACE INTO market_snapshots VALUES (?,?,?,?)", snapshots)
            self.conn.executemany(
                "INSERT INTO market_history (variant_id, fetched_at, lowest_ask, highest_bid) "
                "VALUES (?,?,?,?)", history)

    # -- opportunity dedup ---------------------------------------------------
    def should_alert(self, key: str, profit: float, in_stock: bool,
                     re_alert_delta: float) -> tuple[bool, str]:
        """Alert on: never seen, material profit change, or restock."""
        row = self.conn.execute(
            "SELECT last_profit, was_in_stock FROM opportunities WHERE key=?",
            (key,)).fetchone()
        if row is None:
            return True, "new"
        if not row["was_in_stock"] and in_stock:
            return True, "restock"
        if abs(profit - row["last_profit"]) >= re_alert_delta:
            return True, "profit_change"
        return False, "duplicate"

    def _packet_finds(self, key=None):
        when = 'first_alerted' if key is None else 'last_alerted'
        where = '' if key is None else 'key=? AND was_in_stock=1 AND'
        self.conn.execute(f"""INSERT OR IGNORE INTO packet_finds
            SELECT json_extract(payload_json,'$.goat.product.product_id'),
                   json_extract(payload_json,'$.goat.quote.size'), min({when})
            FROM opportunities WHERE {where} json_valid(payload_json)
              AND json_extract(payload_json,'$.goat.quote.source')='packet_alias_eu_sell_now_v1'
              AND CAST(json_extract(payload_json,'$.goat.sell_now.profit') AS REAL)>0
            GROUP BY 1,2""", () if key is None else (key,))

    def record_alert(self, key: str, profit: float, in_stock: bool,
                     payload_json: str) -> None:
        self.conn.execute(
            """INSERT INTO opportunities (key, first_alerted, last_alerted, last_profit,
                                          was_in_stock, payload_json)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(key) DO UPDATE SET
                 last_alerted=excluded.last_alerted, last_profit=excluded.last_profit,
                 was_in_stock=excluded.was_in_stock, payload_json=excluded.payload_json""",
            (key, _now(), _now(), profit, int(in_stock), payload_json))
        self._packet_finds(key)
        self.conn.commit()

    def mark_out_of_stock(self, key: str) -> None:
        self.conn.execute(
            "UPDATE opportunities SET was_in_stock=0 WHERE key=?", (key,))
        self.conn.commit()

    def sync_alert_stock(self, product: Product) -> None:
        """Only explicit stock evidence can re-arm an alert; missing pages cannot."""
        rows = self.conn.execute(
            "SELECT key, payload_json FROM opportunities WHERE was_in_stock=1 "
            "AND CASE WHEN json_valid(payload_json) THEN json_extract(payload_json,'$.retail.url') END=? "
            "AND key LIKE ?", (product.url, product.retailer + "|%")).fetchall()
        for row in rows:
            try:
                old = json.loads(row["payload_json"])
                if old["retail"]["url"] != product.url:
                    continue
                label = old.get("size_label")
                size = next((s for s in product.sizes if s.label == label
                             and s.system.upper() == old.get("size_system", "EU").upper()), None)
                gone = (not product.in_stock or
                        (label is not None and size is not None and size.in_stock is False))
                if gone:
                    self.conn.execute("UPDATE opportunities SET was_in_stock=0 WHERE key=?",
                                      (row["key"],))
            except (ValueError, TypeError, KeyError):
                continue
        self.conn.commit()

    # -- review queue --------------------------------------------------------
    def add_review(self, retailer: str, url: str, style_code: Optional[str],
                   reason: str, detail: dict) -> None:
        # one open entry per url+reason is enough
        row = self.conn.execute(
            "SELECT id FROM review_queue WHERE url=? AND reason=? AND resolved=0",
            (url, reason)).fetchone()
        if row:
            return
        self.conn.execute(
            "INSERT INTO review_queue (created_at, retailer, url, style_code, reason, "
            "detail_json) VALUES (?,?,?,?,?,?)",
            (_now(), retailer, url, style_code, reason, json.dumps(detail, default=str)))
        self.conn.commit()

    def list_reviews(self, *, limit: int = 50, reason: Optional[str] = None,
                     retailer: Optional[str] = None,
                     resolved: bool = False) -> list:
        """Newest review rows, optionally narrowed for manual triage."""
        clauses = ["resolved=?"]
        params: list[object] = [int(resolved)]
        if reason:
            clauses.append("reason=?")
            params.append(reason)
        if retailer:
            clauses.append("retailer=?")
            params.append(retailer)
        params.append(max(1, limit))
        return self.conn.execute(
            "SELECT * FROM review_queue WHERE " + " AND ".join(clauses)
            + " ORDER BY id DESC LIMIT ?", params).fetchall()

    def resolve_review(self, review_id: int) -> bool:
        """Mark one manually inspected row resolved; return whether it existed."""
        cur = self.conn.execute(
            "UPDATE review_queue SET resolved=1 WHERE id=? AND resolved=0",
            (review_id,))
        self.conn.commit()
        return cur.rowcount > 0

    def review_reason_counts(self) -> list:
        return self.conn.execute(
            """SELECT reason, COUNT(*) AS n FROM review_queue
               WHERE resolved=0 GROUP BY reason ORDER BY n DESC, reason""").fetchall()

    # -- api budget ----------------------------------------------------------
    def record_api_request(self) -> None:
        self.conn.execute("INSERT INTO api_requests VALUES (?)", (_now(),))
        self.conn.commit()

    def api_requests_last_24h(self) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM api_requests WHERE ts >= ?", (cutoff,)).fetchone()
        return row["n"]

    def reserve_api_request(self, limit: int) -> bool:
        """Atomically claim one physical request, including across processes."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO api_requests(ts) SELECT ? "
                "WHERE (SELECT COUNT(*) FROM api_requests WHERE ts>=?) < ?",
                (_now(), cutoff, limit))
            self.conn.execute("DELETE FROM api_requests WHERE ts < ?", (cutoff,))
        return cur.rowcount == 1

    # -- GOAT via Packet ------------------------------------------------------
    def get_goat_product(self, stockx_product_id: str, negative_ttl_days: int
                         ) -> Optional[tuple[Optional[GoatProduct]]]:
        """None = never resolved (or negative cache expired). (None,) =
        cached 'GOAT has no exact match'. (product,) = hit."""
        row = self.conn.execute(
            "SELECT found, product_json, resolved_at FROM goat_products "
            "WHERE stockx_product_id=?", (stockx_product_id,)).fetchone()
        if stockx_product_id.startswith("sku:") and (row is None or not row["found"]):
            code = stockx_product_id[4:]
            if not self.kv_get("alias:ambiguous:" + normalize_style_code(code)):
                exact = self._same_code(code, goat=True)
                if exact:
                    return (exact[0],)
        if row is None:
            return None
        if not row["found"]:
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["resolved_at"])
            return None if age > timedelta(days=negative_ttl_days) else (None,)
        return (GoatProduct.model_validate_json(row["product_json"]),)

    def put_goat_product(self, stockx_product_id: str,
                         product: Optional[GoatProduct]) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO goat_products VALUES (?,?,?,?)",
            (stockx_product_id, int(product is not None),
             product.model_dump_json() if product else None, _now()))
        self.conn.commit()

    def get_goat_snapshot(self, goat_product_id: str, max_age_minutes: int
                          ) -> Optional[list[GoatSizeQuote]]:
        row = self.conn.execute(
            "SELECT fetched_at, quotes_json FROM goat_snapshots "
            "WHERE goat_product_id=?", (goat_product_id,)).fetchone()
        if row is None:
            return None
        age = datetime.now(timezone.utc) - datetime.fromisoformat(row["fetched_at"])
        if age > timedelta(minutes=max_age_minutes):
            return None
        return [GoatSizeQuote.model_validate(q)
                for q in json.loads(row["quotes_json"] or "[]")]

    def _count_empty_book(self, goat_product_id: str) -> None:
        """Count at most one empty read a day, so extra reads after a price
        drop or restock cannot push the next check further away."""
        now = datetime.now(timezone.utc)
        row = self.conn.execute("SELECT streak, counted_at FROM goat_empty_books "
                                "WHERE goat_product_id=?", (goat_product_id,)).fetchone()
        if row is None:     # empty reads from before this table count as one
            row = self.conn.execute("SELECT 1, fetched_at FROM goat_snapshots WHERE goat_product_id=? "
                                    "AND quotes_json='[]'", (goat_product_id,)).fetchone()
        streak, counted = tuple(row) if row else (0, None)
        if counted is None or now - datetime.fromisoformat(counted) >= timedelta(hours=20):
            streak, counted = streak + 1, now.isoformat()
        self.conn.execute("INSERT OR REPLACE INTO goat_empty_books VALUES (?,?,?)",
                          (goat_product_id, streak, counted))

    def empty_book_minutes(self, goat_product_id: str, base: int) -> int:
        """How long an empty GOAT book is trusted: 1, then 3, then 7 times `base`."""
        row = self.conn.execute("SELECT streak FROM goat_empty_books WHERE goat_product_id=?",
                                (goat_product_id,)).fetchone()
        return base * (1, 3, 7)[min(row[0] if row else 1, 3) - 1]

    def put_goat_snapshot(self, goat_product_id: str,
                          quotes: list[GoatSizeQuote], raw: object) -> None:
        if quotes:
            self.conn.execute("DELETE FROM goat_empty_books WHERE goat_product_id=?", (goat_product_id,))
        else:
            self._count_empty_book(goat_product_id)
        self.conn.execute(
            "INSERT OR REPLACE INTO goat_snapshots VALUES (?,?,?,?)",
            (goat_product_id, _now(),
             json.dumps([q.model_dump(mode="json") for q in quotes]),
             json.dumps(raw, default=str)))
        self.conn.commit()

    def reserve_goat_api_request(self, cost: float, limit: Optional[float],
                                 hourly_limit: Optional[float] = None) -> Optional[int]:
        """Atomically claim `cost` credits of the rolling 24h budget, across
        processes (same single-statement pattern as reserve_api_request).
        Returns the reservation id, or None when it would exceed `limit`."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO goat_api_requests(ts, cost) SELECT ?, ? "
                "WHERE (? IS NULL OR (SELECT COALESCE(SUM(cost), 0) FROM goat_api_requests "
                "       WHERE ts>=?) + ? <= ?) "
                "AND (? IS NULL OR (SELECT COALESCE(SUM(cost), 0) FROM goat_api_requests "
                "     WHERE ts>=?) + ? <= ?)",
                (_now(), cost, limit, cutoff, cost, limit, hourly_limit,
                 (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
                 cost, hourly_limit))
            self.conn.execute("DELETE FROM goat_api_requests WHERE ts < ?",
                              (cutoff,))
        return cur.lastrowid if cur.rowcount == 1 else None

    def retailer_host_turn(self, host: str, delay: float, now: float) -> float:
        """Atomically pace a host across scanner/watch/manual processes.

        Do not book future slots: a cooling host must not accumulate a queue.
        """
        key = f"retailer:host:{pacing_host(host)}"
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            state = json.loads(self.kv_get(key) or "{}")
            delay = max(delay, state.get("delay", 0))
            wait = max(state.get("last", 0) + delay, state.get("until", 0),
                       self._sportland_closed(host, now)) - now
            if wait <= 0:
                state["last"] = now
                state["delay"] = delay
                self.conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                                  (key, json.dumps(state)))
            self.conn.commit()
            return max(0.0, wait)
        except BaseException:
            self.conn.rollback()
            raise

    def sportland_refused(self) -> bool:
        try:
            return int(self.kv_get(SPORTLAND_REFUSAL_STREAK) or 0) > 0
        except (TypeError, ValueError):
            return True

    def sportland_next_attempt(self) -> float:
        """When the group may next be asked: a day after the last check while refused."""
        until = json.loads(self.kv_get("retailer:host:sportland.ee") or "{}").get("until", 0)
        if self.sportland_refused():
            refusal = json.loads(self.kv_get("sportland:last_refusal") or "{}")
            last = max(refusal.get("checked_at", 0), float(self.kv_get(SPORTLAND_ATTEMPT) or 0))
            until = max(until, last + SPORTLAND_RETRY_S if last else 0)
        return until

    def _sportland_closed(self, host: str, now: float) -> float:
        """Regional shops and outlets stay off. While refused, only the hosted
        browser may ask, so ordinary clients never find an open turn."""
        if pacing_host(host) != "sportland.ee":
            return 0
        if host != "sportland.ee":
            return now + SPORTLAND_RETRY_S
        return max(self.sportland_next_attempt(), now + 300) if self.sportland_refused() else 0

    def retailer_host_cooldown(self, host: str, until: float = 0) -> float:
        key = f"retailer:host:{pacing_host(host)}"
        if not until:
            return max(json.loads(self.kv_get(key) or "{}").get("until", 0),
                       self._sportland_closed(host, time.time()))
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            state = json.loads(self.kv_get(key) or "{}")
            state["until"] = max(state.get("until", 0), until)
            if until:
                self.conn.execute("INSERT OR REPLACE INTO kv(k,v) VALUES (?,?)",
                                  (key, json.dumps(state)))
            self.conn.commit()
            return state["until"]
        except BaseException:
            self.conn.rollback()
            raise

    def goat_budget_available(self, cost: float, limit: Optional[float]) -> bool:
        if limit is None:
            return True
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        used = self.conn.execute("SELECT COALESCE(SUM(cost), 0) FROM goat_api_requests WHERE ts>=?",
                                 (cutoff,)).fetchone()[0]
        return used + cost <= limit

    def release_goat_api_request(self, reservation: int) -> None:
        """Refund a reservation whose request Packet did not bill (non-2xx)."""
        with self.conn:
            self.conn.execute("DELETE FROM goat_api_requests WHERE rowid=?",
                              (reservation,))

    def goat_api_credits_last_24h(self) -> float:
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
        with self.conn:
            self.conn.execute("DELETE FROM goat_api_requests WHERE ts < ?", (cutoff,))
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost), 0) AS n FROM goat_api_requests "
            "WHERE ts >= ?", (cutoff,)).fetchone()
        return float(row["n"])

    # -- scan log ------------------------------------------------------------
    def log_scan(self, retailer: str, started_at: str, products_seen: int,
                 candidates: int, opportunities: int, alerts_sent: int) -> None:
        self.conn.execute(
            "INSERT INTO scan_log VALUES (?,?,?,?,?,?)",
            (started_at, retailer, products_seen, candidates, opportunities, alerts_sent))
        self.conn.commit()
