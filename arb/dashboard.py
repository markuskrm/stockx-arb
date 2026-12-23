"""Live dashboard: a small local web page over the scanner's SQLite state.

Read-only by design — it opens state.db in read-only mode so it can never
interfere with the running scanner. Serves one HTML page plus a /api/stats
JSON endpoint that the page polls.

    python -m arb dashboard            # http://127.0.0.1:8787
"""
from __future__ import annotations

import json
import base64
import binascii
import hmac
import os
import zipfile
import logging
import sqlite3
import statistics
import time
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from typing import Any, Optional

from .config import AppConfig, data_dir
from .models import Opportunity

log = logging.getLogger(__name__)

STALE_AFTER_S = 180        # no log activity for this long => scanner looks down


def _connect_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _age(iso: Optional[str]) -> Optional[float]:
    if not iso:
        return None
    try:
        return (datetime.now(timezone.utc)
                - datetime.fromisoformat(iso)).total_seconds()
    except (ValueError, TypeError):
        return None


def collect_stats(cfg: AppConfig) -> dict[str, Any]:
    """Everything the page shows. Never raises: a partial dashboard beats none."""
    try:
        with closing(_connect_ro(cfg.db_file)) as conn:
            return _collect_stats(cfg, conn)
    except (sqlite3.Error, ValueError, TypeError) as e:
        return {"generated_at": datetime.now(timezone.utc).isoformat(),
                "scanner": {"up": False, "degraded": True},
                "error": f"Cannot read scanner database: {e}. Start the scanner and retry."}


def collect_inventory(cfg, params):
    """Paginated current stock list, scoped to the active pickup stores."""
    from .inventory_store import inventory_summary
    from .regions import STORES, COUNTRIES, country_for, pricing_retailers
    scope = [n for n, rc in cfg.retailers.items() if rc.enabled
             and n in STORES]
    country = params.get('country', [''])[0].upper()
    if country and country not in COUNTRIES:
        raise ValueError('Choose Estonia, Latvia, Lithuania or Finland')
    if country:
        scope = [n for n in scope if country_for(n) == country]
    retailer = params.get('retailer', [''])[0]
    if retailer and retailer not in scope:
        raise ValueError('Choose an active pickup retailer')
    limit = min(200, max(1, int(params.get('limit', ['50'])[0])))
    offset = max(0, int(params.get('offset', ['0'])[0]))
    search = params.get('q', [''])[0][:200]
    with closing(_connect_ro(cfg.db_file)) as conn:
        # Avoid joining every large product payload when paging without search.
        search_clause = """AND EXISTS (SELECT 1 FROM retail_products r WHERE
            r.retailer=s.retailer AND r.url=s.url AND (r.name LIKE ? OR r.style_code LIKE ?))""" if search else ""
        search_args = ('%'+search+'%', '%'+search+'%') if search else ()
        rows = conn.execute(f"""WITH page AS (
            SELECT s.* FROM inventory_state s
            WHERE s.retailer IN (SELECT value FROM json_each(?)) AND (?='' OR s.retailer=?)
            {search_clause}
            ORDER BY s.product_key,s.retailer,s.url LIMIT ? OFFSET ?)
            SELECT r.retailer,r.url,r.name,r.style_code,r.price,r.currency,r.in_stock,
                s.product_key,s.stock_checked_at,s.stock_error,s.bid_checked_at,s.bid_error,
                s.goat_status,s.catalog_seen_at
            FROM page s JOIN retail_products r USING(retailer,url)
            ORDER BY s.product_key,s.retailer,s.url""",
            (json.dumps(scope), retailer, retailer, *search_args, limit, offset))
        items = []
        for row in rows:
            item = {key: row[key] for key in ('retailer','url','name','style_code','price','currency',
                'in_stock','product_key','stock_checked_at','stock_error','bid_checked_at',
                'bid_error','goat_status','catalog_seen_at')}
            item['country_code'] = country_for(item['retailer'])
            item['monitoring_mode'] = cfg.retailers[item['retailer']].mode
            item['fulfilment_service'] = STORES[item['retailer']].fulfilment
            # A shop-wide pickup service is not exact-size branch availability.
            item['pickup_confirmed'] = False
            item['sizes'] = [dict(s) for s in conn.execute(
                'SELECT system,label,in_stock,us_size,price,currency,observed_at,source FROM inventory_sizes '
                'WHERE retailer=? AND url=? ORDER BY system,label', (row['retailer'],row['url']))]
            items.append(item)
        overlaps = [dict(r) for r in conn.execute("""SELECT product_key,count(DISTINCT retailer) shops
            FROM inventory_state WHERE retailer IN (SELECT value FROM json_each(?))
            GROUP BY product_key HAVING count(DISTINCT retailer)>1 ORDER BY shops DESC,product_key LIMIT 100""",
            (json.dumps(scope),))]
        from .goat.operations import usage_summary
        funnel = conn.execute("SELECT v FROM kv WHERE k='inventory:funnel'").fetchone()
        return {'countries': COUNTRIES,
                'funnel': json.loads(funnel[0]) if funnel else None,
                'execution_country': cfg.execution_country,
                'market_checks_enabled': bool(pricing_retailers(cfg, scope)),
                'retailers': [{'id': n, 'label': STORES[n].label, 'country': country_for(n)} for n in scope],
                'summary': [r for r in inventory_summary(conn) if r['retailer'] in scope],
                'packet': usage_summary(conn), 'goat_enabled': cfg.goat.enabled,
                'items': items, 'overlaps': overlaps,
                'offset': offset, 'limit': limit, 'next_offset': offset+len(items) if len(items)==limit else None}


def _retailer_status(cfg, conn, kv):
    retailers = []
    for name, rc in cfg.retailers.items():
        row = conn.execute(
            "SELECT * FROM scan_log WHERE retailer=? ORDER BY started_at DESC LIMIT 1",
            (name,)).fetchone()
        age = _age(row["started_at"]) if row else None
        interval_s = rc.scan_interval_minutes * 60
        started, finished = kv(f"scan_started:{name}"), kv(f"scan_finished:{name}")
        # a scan is in flight when it started more recently than the last finish
        scanning = bool(rc.enabled and started and (not finished or started > finished))
        retailers.append({
            "name": name,
            "enabled": rc.enabled,
            "interval_min": rc.scan_interval_minutes,
            "scanning": scanning,
            "scanning_for_s": round(_age(started) or 0) if scanning else None,
            "last_scan_age_s": round(age) if age is not None else None,
            "overdue": bool(rc.enabled and not scanning and age is not None
                            and age > interval_s * 2),
            "products_seen": row["products_seen"] if row else None,
            "candidates": row["candidates"] if row else None,
            "opportunities": row["opportunities"] if row else None,
            "alerts_sent": row["alerts_sent"] if row else None,
            "consecutive_failures": int(kv(f"consecutive_failures:{name}") or 0),
            "last_status": kv(f"scan_status:{name}"),
            "last_error": kv(f"scan_error:{name}"),
        })
    return sorted(retailers, key=lambda r: (not r["enabled"], r["name"]))


def monitor_stats(cfg):
    """The scheduled monitor only needs these live, indexed fields."""
    now = datetime.now(timezone.utc)
    with closing(_connect_ro(cfg.db_file)) as conn:
        def kv(key):
            row = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
            return row[0] if row else None

        cutoff = (now - timedelta(minutes=cfg.stockx.market_refresh_minutes)).isoformat()
        fresh = conn.execute("SELECT count(*) FROM market_snapshots WHERE fetched_at>=?", (cutoff,)).fetchone()[0]
        used = conn.execute("SELECT count(*) FROM api_requests WHERE ts>=?",
                            ((now - timedelta(hours=24)).isoformat(),)).fetchone()[0]
        return dict(generated_at=now.isoformat(), retailers=_retailer_status(cfg, conn, kv),
                    market=dict(fresh=fresh), api=dict(used_24h=used, budget=cfg.stockx.daily_request_budget),
                    goat=dict(enabled=cfg.goat.enabled, last_success_at=kv("packet:last_price_success_at"),
                              usage=dict(provider_pause_until=kv("packet:provider_pause_until"))))


def _collect_stats(cfg: AppConfig, conn: sqlite3.Connection) -> dict[str, Any]:
    out: dict[str, Any] = {"generated_at": datetime.now(timezone.utc).isoformat()}
    try:
        from .inventory_store import inventory_summary
        out['inventory'] = inventory_summary(conn)
    except sqlite3.OperationalError:
        out['inventory'] = []

    # --- process liveness, inferred from log activity -----------------------
    project = data_dir()
    log_file = project / "scanner.log"
    err_file = project / "scanner.err.log"
    last_activity = None
    if log_file.exists():
        last_activity = time.time() - log_file.stat().st_mtime
    out["scanner"] = {
        "seconds_since_activity": round(last_activity) if last_activity is not None else None,
        "up": False,
        "log_tail": _tail(log_file, 12),
        "recent_errors": [l for l in _tail(err_file, 60)
                          if "Error" in l or "ERROR" in l or "Traceback" in l][-5:],
    }

    q = lambda sql, *a: conn.execute(sql, a).fetchone()[0]  # noqa: E731

    def kv(key: str) -> Optional[str]:
        r = conn.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return r["v"] if r else None

    # --- liveness: heartbeat beats log mtime --------------------------------
    # The scanner writes kv "scanner_heartbeat" only when a scan runs to
    # completion. Log-file activity is kept as a fallback display value, but
    # "up" is judged by the heartbeat: a scanner failing every scan still
    # writes log lines, so mtime alone always reads UP.
    hb_age = _age(kv("scanner_heartbeat"))
    out["scanner"]["seconds_since_heartbeat"] = (
        round(hb_age) if hb_age is not None else None)
    enabled_intervals = [rc.scan_interval_minutes
                         for rc in cfg.retailers.values() if rc.enabled]
    # stale threshold: 2x the fastest enabled interval, floor 30 min
    # (a single scan can legitimately take 20+ min on slow retailers)
    hb_stale_s = max(2 * 60 * min(enabled_intervals, default=15), 1800)
    out["scanner"]["up"] = hb_age is not None and hb_age < hb_stale_s
    out["scanner"]["heartbeat_stale_after_s"] = hb_stale_s

    # --- catalog coverage ---------------------------------------------------
    total_products = q("SELECT COUNT(*) FROM retail_products")
    in_stock = q("SELECT COUNT(*) FROM retail_products WHERE in_stock=1")
    with_code = q("SELECT COUNT(DISTINCT style_code) FROM retail_products "
                  "WHERE style_code IS NOT NULL")
    coverage_rows = conn.execute("""
        SELECT codes.style_code, MAX(sp.found) AS found
        FROM (SELECT DISTINCT style_code FROM retail_products WHERE style_code IS NOT NULL) codes
        LEFT JOIN stockx_products sp ON sp.cache_key = codes.style_code COLLATE NOCASE
        GROUP BY codes.style_code
    """).fetchall()
    resolved = sum(r["found"] == 1 for r in coverage_rows)
    no_match = sum(r["found"] == 0 for r in coverage_rows)
    checked = resolved + no_match
    out["coverage"] = {
        "retail_products": total_products,
        "in_stock": in_stock,
        "distinct_style_codes": with_code,
        "checked_against_stockx": checked,
        "matched_on_stockx": resolved,
        "not_on_stockx": no_match,
        "pending": max(with_code - checked, 0),
        "percent": round(100 * checked / with_code, 1) if with_code else 0.0,
    }

    # --- market data --------------------------------------------------------
    snapshots = q("SELECT COUNT(*) FROM market_snapshots")
    fresh_cutoff = (datetime.now(timezone.utc)
                    - timedelta(minutes=cfg.stockx.market_refresh_minutes)).isoformat()
    fresh = q("SELECT COUNT(*) FROM market_snapshots WHERE fetched_at >= ?",
              fresh_cutoff)
    with_bid = 0
    ratios: list[float] = []
    for row in conn.execute("""SELECT json_extract(data_json, '$.highest_bid') AS bid,
                               json_extract(data_json, '$.lowest_ask') AS ask
                               FROM market_snapshots WHERE json_valid(data_json)"""):
        if isinstance(row["bid"], (int, float)) and row["bid"] > 0:
            with_bid += 1
            if isinstance(row["ask"], (int, float)) and row["ask"] > 0:
                ratios.append(row["bid"] / row["ask"])
    out["market"] = {
        "variant_snapshots": snapshots,
        "fresh": fresh,
        "with_live_bid": with_bid,
        "with_live_bid_pct": round(100 * with_bid / snapshots, 1) if snapshots else 0.0,
        "median_bid_ask_pct": round(100 * statistics.median(ratios), 1) if ratios else None,
    }

    # --- barcode (GTIN) matching -------------------------------------------
    try:
        gtin_total = q("SELECT COUNT(*) FROM stockx_gtins")
        gtin_hit = q("SELECT COUNT(*) FROM stockx_gtins WHERE found=1")
    except sqlite3.Error:
        gtin_total = gtin_hit = 0
    out["gtin"] = {
        "looked_up": gtin_total,
        "matched": gtin_hit,
        "hit_rate": round(100 * gtin_hit / gtin_total, 1) if gtin_total else 0.0,
    }

    # --- StockX API budget --------------------------------------------------
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    used = q("SELECT COUNT(*) FROM api_requests WHERE ts >= ?", cutoff)
    out["api"] = {
        "used_24h": used,
        "budget": cfg.stockx.daily_request_budget,
        "percent": round(100 * used / cfg.stockx.daily_request_budget, 1)
        if cfg.stockx.daily_request_budget else 0.0,
        "hard_limit": 25000,
    }

    # --- GOAT via Packet ----------------------------------------------------
    try:
        goat_matched = q("SELECT COUNT(*) FROM goat_products WHERE found=1")
        goat_looked = q("SELECT COUNT(*) FROM goat_products")
        goat_credits = q("SELECT COALESCE(SUM(cost), 0) FROM goat_api_requests "
                         "WHERE ts >= ?", cutoff)
        goat_snaps = q("SELECT COUNT(*) FROM goat_snapshots")
    except sqlite3.Error:          # DB from before GOAT existed
        goat_matched = goat_looked = goat_credits = goat_snaps = 0
    budget = cfg.goat.daily_credit_budget
    fx = (kv("fx:USD:EUR") or "").split("|")[0]
    out["goat"] = {
        "enabled": cfg.goat.enabled,
        "matched": goat_matched,
        "looked_up": goat_looked,
        "snapshots": goat_snaps,
        "credits_24h": round(goat_credits, 1),
        "budget": budget,
        "percent": round(100 * goat_credits / budget, 1) if budget else None,
        "usd_to_eur": round(float(fx), 4) if fx else None,
    }
    from .goat.operations import usage_summary
    out['goat']['usage'] = usage_summary(conn)
    account = out['goat']['usage'].get('operating') or {}
    if 'credits_available' in account:
        budget = account['credits_per_24h']
        used = account['credits_used']
        out['goat'].update(credits_24h=used, budget=budget, percent=round(100 * used / budget, 1))
    pause = out['goat']['usage'].get('provider_pause_until')
    out['goat']['provider_paused'] = bool(pause and _age(pause) is not None and _age(pause) < 0)
    out['goat']['last_success_at'] = kv('packet:last_price_success_at')

    # --- per-retailer status ------------------------------------------------
    out["retailers"] = retailers = _retailer_status(cfg, conn, kv)
    unhealthy = [r for r in retailers if r["enabled"]
                 and r["last_status"] in {"failed", "blocked", "partial", "empty"}]
    out["scanner"]["degraded"] = bool(unhealthy)

    # --- opportunities + review queue --------------------------------------
    out["alerts"] = {
        "total": q("SELECT COUNT(*) FROM opportunities"),
        "last_24h": q("SELECT COUNT(*) FROM opportunities WHERE last_alerted >= ?",
                      cutoff),
        "review_queue": q("SELECT COUNT(*) FROM review_queue WHERE resolved=0"),
    }
    opportunities = []
    for row in conn.execute(
            "SELECT key, last_alerted, last_profit, was_in_stock, payload_json "
            "FROM opportunities ORDER BY last_profit DESC"):
        item = {"key": row["key"], "profit": row["last_profit"],
                "in_stock": bool(row["was_in_stock"]),
                "last_alerted": row["last_alerted"]}
        try:
            p = json.loads(row["payload_json"])
            checked = Opportunity.model_validate(p)
            goat_profit = checked.goat_sell_now.profit if checked.goat_sell_now else None
            item.update({
                "title": checked.title,
                "size": p["size_label"],
                "size_system": p.get("size_system") or "EU",
                "retailer": p["retail"]["retailer"],
                "price": p["retail"]["price"],
                "url": p["retail"]["url"],
                "stockx_url": (p.get("stockx") or {}).get("url_key"),
                "bid": (p.get("market") or {}).get("highest_bid"),
                "ask": (p.get("market") or {}).get("lowest_ask"),
                # both scenarios, so a list-ask spread is never mistaken for
                # money you can take right now
                "sell_now_profit": (p.get("sell_now") or {}).get("profit"),
                "list_ask_profit": (p.get("list_ask") or {}).get("profit"),
                "goat_offer": ((p.get("goat") or {}).get("quote") or {}).get(
                    "highest_offer"),
                # Only the new, fresh, validated Alias EU contract can qualify.
                # Legacy and expired payloads retain their quote as evidence.
                "goat_profit": goat_profit,
                "goat_status": ("available" if goat_profit is not None else
                                "unverified" if p.get("goat") else "not_checked"),
            })
            stockx_profits = [item['sell_now_profit'], goat_profit]
            if not cfg.filters.require_live_bid:
                stockx_profits.append(item['list_ask_profit'])
            item['profit'] = max((v for v in stockx_profits if v is not None), default=None)
        except (ValueError, KeyError, TypeError):
            item['profit'] = None
        opportunities.append(item)
    opportunities.sort(key=lambda x: x['profit'] if x['profit'] is not None else float('-inf'), reverse=True)
    out["opportunities"] = opportunities[:15]

    # --- scan history (last 20 scans, any retailer) -------------------------
    out["recent_scans"] = [dict(r) for r in conn.execute(
        "SELECT retailer, started_at, products_seen, candidates, opportunities, "
        "alerts_sent FROM scan_log ORDER BY started_at DESC LIMIT 20")]

    out["settings"] = {
        "min_profit_eur": cfg.filters.min_profit_eur,
        "require_live_bid": cfg.filters.require_live_bid,
        "transaction_fee_pct": cfg.profit.transaction_fee_pct,
        "processing_fee_pct": cfg.profit.processing_fee_pct,
        "shipping_eur": cfg.profit.shipping_to_stockx_eur,
        "vat_enabled": cfg.vat.enabled,
    }
    return out


def _tail(path: Path, n: int) -> list[str]:
    if not path.exists():
        return []
    try:
        with path.open("rb") as f:
            f.seek(max(0, path.stat().st_size - 128 * 1024))
            return f.read().decode("utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>stockx-arb dashboard</title>
<meta name="viewport" content="width=device-width,initial-scale=1">
<style>
:root{color-scheme:dark light;--bg:#0f1115;--card:#171a21;--line:#262b36;
--fg:#e6e9ef;--dim:#9aa4b2;--ok:#3fb950;--warn:#d29922;--bad:#f85149;--acc:#58a6ff}
@media(prefers-color-scheme:light){:root{--bg:#f6f7f9;--card:#fff;--line:#e3e6ea;
--fg:#1c2027;--dim:#5b6473;--acc:#0969da}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.5 system-ui,
"Segoe UI",sans-serif;padding:20px}
h1{font-size:18px;margin:0}h2{font-size:13px;text-transform:uppercase;
letter-spacing:.06em;color:var(--dim);margin:22px 0 10px}
header{display:flex;align-items:center;gap:14px;flex-wrap:wrap;margin-bottom:6px}
.pill{padding:3px 10px;border-radius:999px;font-weight:600;font-size:12px}
.up{background:rgba(63,185,80,.15);color:var(--ok)}
.down{background:rgba(248,81,73,.15);color:var(--bad)}
.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(190px,1fr))}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px}
.card .label{color:var(--dim);font-size:12px}
.card .value{font-size:26px;font-weight:650;margin-top:2px;letter-spacing:-.02em}
.card .sub{color:var(--dim);font-size:12px;margin-top:3px}
.bar{height:6px;background:var(--line);border-radius:99px;margin-top:9px;overflow:hidden}
.bar>span{display:block;height:100%;background:var(--acc)}
.scroll{overflow-x:auto}
table{border-collapse:collapse;width:100%;font-size:13px;min-width:560px}
th{text-align:left;color:var(--dim);font-weight:600;font-size:11px;
text-transform:uppercase;letter-spacing:.05em;padding:7px 10px;border-bottom:1px solid var(--line)}
td{padding:7px 10px;border-bottom:1px solid var(--line)}
tr:last-child td{border-bottom:0}
.num{text-align:right;font-variant-numeric:tabular-nums}
.muted{color:var(--dim)}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
.acc{color:var(--acc)}
a{color:var(--acc);text-decoration:none}a:hover{text-decoration:underline}
pre{background:var(--card);border:1px solid var(--line);border-radius:10px;
padding:12px;overflow-x:auto;font-size:12px;color:var(--dim);margin:0}
footer{margin-top:22px;color:var(--dim);font-size:12px}
</style></head><body>
<header><h1>stockx-arb</h1><span id="status" class="pill down">checking…</span>
<span class="muted" id="updated"></span></header>
<div id="app"></div>
<footer>Auto-refreshes every 10s · read-only view of state.db</footer>
<script>
const esc=v=>String(v??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const safeLink=value=>{try{const u=new URL(String(value));return ["https:","http:"].includes(u.protocol)?esc(u.href):null}catch{return null}};
const fmt=n=>n==null?"—":n.toLocaleString();
const ago=s=>s==null?"never":s<60?`${s}s ago`:s<3600?`${Math.round(s/60)}m ago`
  :`${Math.round(s/3600)}h ago`;
function card(label,value,sub,pct){return `<div class="card"><div class="label">${label}</div>
<div class="value">${value}</div>${sub?`<div class="sub">${sub}</div>`:""}
${pct!=null?`<div class="bar"><span style="width:${Math.min(pct,100)}%"></span></div>`:""}</div>`}
async function tick(){
 let d;
 const showError=message=>{
   const st=document.getElementById("status"); st.className="pill down"; st.textContent="Data unavailable";
   document.getElementById("updated").textContent="The dashboard will retry automatically in 10 seconds.";
   document.getElementById("app").innerHTML=`<div role="alert"><h2>Cannot load scanner data</h2><p>${esc(message)}</p><button type="button" id="retry">Try again</button></div>`;
   document.getElementById("retry").onclick=tick;
 };
 try{const response=await fetch("/api/stats",{cache:"no-store"});
   if(!response.ok)throw new Error(`Server returned ${response.status}`);
   d=await response.json();
   if(d.error||!d.scanner||!d.coverage||!d.settings)throw new Error(d.error||"Scanner data is incomplete. Start the scanner and try again.");
 }catch(e){showError(e.message||"Check the dashboard connection and try again.");return}
 const st=document.getElementById("status");
 st.className="pill "+(d.scanner.up&&!d.scanner.degraded?"up":"down");
 st.textContent=d.scanner.degraded?"Scanner needs attention":d.scanner.up?"● scanner running":"● scanner DOWN";
 document.getElementById("updated").textContent=
   "last completed scan "+ago(d.scanner.seconds_since_heartbeat)
   +" · last log activity "+ago(d.scanner.seconds_since_activity);
 const c=d.coverage,m=d.market,a=d.api,al=d.alerts,s=d.settings;
 const usage=d.goat.usage||{}, remaining=usage.remaining?.credits, limits=usage.operating;
 const budget=limits?.credits_per_24h??d.goat.budget;
 const used=limits?.credits_used??usage.credits_24h??d.goat.credits_24h;
 let h=`<div class="grid">
 ${card("Products checked vs StockX",fmt(c.checked_against_stockx),
        `${c.percent}% of ${fmt(c.distinct_style_codes)} style codes · ${fmt(c.pending)} pending`,c.percent)}
 ${card("Matched on StockX",fmt(c.matched_on_stockx),
        `${fmt(c.not_on_stockx)} not carried by StockX`)}
 ${card("Retail products tracked",fmt(c.retail_products),`${fmt(c.in_stock)} currently in stock`)}
 ${card("StockX API used (24h)",fmt(a.used_24h),
        `budget ${fmt(a.budget)} · hard cap ${fmt(a.hard_limit)}`,a.percent)}
 ${card("Market snapshots",fmt(m.variant_snapshots),
        `${fmt(m.fresh)} fresh · ${m.with_live_bid_pct}% have a live bid`)}
 ${card("Median bid vs ask",m.median_bid_ask_pct==null?"—":m.median_bid_ask_pct+"%",
        "why sell-now rarely clears")}
 ${card("Packet balance",remaining==null?"Unknown":fmt(remaining)+" cr",
        `Rolling 24h · ${fmt(used)}${budget==null?"":" of "+fmt(budget)} cr`
        +(limits?.credits_available==null?"":" · "+fmt(limits.credits_available)+" available"
          +" · "+fmt(limits.tracked_credits)+" recorded including "+fmt(limits.pending_credits)+" pending"
          +" · "+fmt(limits.sweep_hold+limits.balance_hold)+" held for other usage")
        +(limits?.authority_verified===false?" · Shared ledger unavailable":"")
        +(usage.remaining?.observed_at?" · Balance at "+esc(usage.remaining.observed_at.slice(0,16).replace("T"," "))+" UTC":""),
        budget?100*used/budget:null)}
 ${usage.efficiency ? card("New Alias pairs / 1,000 cr (24h)",
        usage.efficiency.pairs_per_1000==null?"—":fmt(usage.efficiency.pairs_per_1000),
        `${fmt(usage.efficiency.new_pairs)} new profitable sizes · ${fmt(usage.efficiency.products_priced)} products priced · `
        +(usage.efficiency.sales ? "€"+fmt(usage.efficiency.realized_profit_eur)+" realized on logged Alias sales" : "No Alias sales logged")) : ""}
 ${card("Barcodes resolved",fmt(d.gtin.matched),
        `${fmt(d.gtin.looked_up)} looked up · ${d.gtin.hit_rate}% on StockX · exact size matches`)}
 ${card("Alerts sent",fmt(al.total),`${fmt(al.last_24h)} in last 24h · ${fmt(al.review_queue)} in review queue`)}
 ${card("Profit floor",`€${s.min_profit_eur}`,
        (s.require_live_bid?"sell-now only (live bid)":"best of bid/ask")+
        ` · fees ${(s.transaction_fee_pct*100).toFixed(1)}%+${(s.processing_fee_pct*100).toFixed(0)}% · ship €${s.shipping_eur}`)}
 </div>`;
 h+=`<h2><a href="/ghost">Ghost simulation →</a> &nbsp; <a href="/sourcing">Find pairs to source →</a> &nbsp; <a href="/inventory">Open pickup stock list →</a> &nbsp; <a href="/sportland">Sportland prices →</a></h2>`;
 if(usage.by_worker?.length){
  h+=`<details><summary>Packet use in the last 24 hours · ${fmt(usage.unusable_credits)} credits on unusable responses</summary>
   ${limits?.sweep_hold ? `<p>Earlier clearance sweep · ${fmt(limits.sweep_hold)} credits held until ${esc(limits.sweep_hold_until.slice(0,16).replace("T"," "))} UTC</p>` : ""}
   ${limits?.balance_hold ? `<p>Unexplained account decline · ${fmt(limits.balance_hold)} credits held for 24 hours</p>` : ""}
   <div class="scroll"><table><tr><th>Worker</th><th class="num">Products priced</th><th class="num">Credits</th><th class="num">Unusable</th></tr>
   ${usage.by_worker.map(r=>`<tr><td>${esc(r.worker)}</td><td class="num">${fmt(r.products)}</td><td class="num">${fmt(r.credits)}</td><td class="num">${fmt(r.unusable)}</td></tr>`).join("")}</table></div>
   ${usage.price_responses?.length ? `<div class="scroll"><table><tr><th>Alias price responses</th><th class="num">Requests</th><th class="num">Distinct products</th></tr>
   ${usage.price_responses.map(r=>`<tr><td>${esc(r.outcome==='invalid_response'?'Unclassified failure':r.outcome.replaceAll('_',' '))}</td><td class="num">${fmt(r.requests)}</td><td class="num">${fmt(r.products)}</td></tr>`).join("")}</table></div>
   <p class="muted">A validated response can have no bids. Repeated requests count separately. A product can appear in more than one row.</p>` : ""}
   <p class="muted">Yield counts each profitable Alias product and size on its first delivered alert across stores.
   It uses completed scanner credits, including searches and unusable responses. Logged sales are independent of alert dates.
   Each worker counts distinct products.
   ${usage.unreconciled_drop>0?fmt(usage.unreconciled_drop)+" credits of account decline beyond recorded calls between balance readings. This can include separate scans or reporting delays.":""}
   ${fmt(d.goat.matched)} of ${fmt(d.goat.looked_up)} matched on GOAT${d.goat.usd_to_eur?" · $1 = €"+fmt(d.goat.usd_to_eur):""}</p></details>`;
 }
 h+=`<h2>Retailers</h2><div class="scroll"><table><tr><th>Retailer</th><th>Status</th>
 <th class="num">Last scan</th><th class="num">Products</th><th class="num">Candidates</th>
 <th class="num">Opportunities</th><th class="num">Alerts</th></tr>`;
 for(const r of d.retailers){
  const state=!r.enabled?`<span class="muted">disabled</span>`
    :r.scanning?`<span class="acc">scanning ${ago(r.scanning_for_s)===("never")?"":"("+ago(r.scanning_for_s).replace(" ago","")+")"}</span>`
    :["failed","blocked","partial","empty"].includes(r.last_status)?`<span class="bad">${esc(r.last_status)}: ${esc(r.last_error||"check scanner logs")}</span>`
    :r.last_scan_age_s==null?`<span class="warn">no scan yet</span>`
    :r.overdue?`<span class="bad">overdue</span>`:`<span class="ok">idle</span>`;
  const fails=r.consecutive_failures>0
    ?` <span class="bad">${r.consecutive_failures}× failed</span>`:"";
  h+=`<tr><td>${esc(r.name)}</td><td>${state}${fails}</td><td class="num muted">${ago(r.last_scan_age_s)}</td>
  <td class="num">${fmt(r.products_seen)}</td><td class="num">${fmt(r.candidates)}</td>
  <td class="num">${fmt(r.opportunities)}</td><td class="num">${fmt(r.alerts_sent)}</td></tr>`}
 h+=`</table></div>`;
 h+=`<h2>Top opportunities</h2>`;
 if(!d.opportunities.length){h+=`<div class="card muted">No opportunities recorded yet.</div>`}
 else{h+=`<div class="scroll"><table><tr><th>Shoe</th><th>Size</th><th>Retailer</th>
  <th class="num">Buy</th><th class="num">Bid</th><th class="num">Ask</th>
  <th class="num">Sell now</th><th class="num">List @ ask</th>
  <th class="num">GOAT quote</th><th class="num">Alias Sell Now</th><th>Seen</th></tr>`;
  const money=(v)=>v==null?`<span class="muted">—</span>`
    :`<span class="${v>=s.min_profit_eur?"ok":"bad"}">€${v.toFixed(2)}</span>`;
  for(const o of d.opportunities){
   const href=safeLink(o.url);
   const live=(o.sell_now_profit>0&&o.sell_now_profit>=s.min_profit_eur)
     ||(o.goat_profit>0&&o.goat_profit>=s.min_profit_eur);
   h+=`<tr><td>${href?`<a href="${href}" target="_blank" rel="noopener noreferrer">${esc(o.title||o.key)}</a>`:esc(o.title||o.key)}
   ${live?' <span class="ok">⚡</span>':''}</td>
   <td>${o.size?esc((o.size_system||"EU")+" "+o.size):"—"}</td><td class="muted">${esc(o.retailer||"—")}</td>
   <td class="num">${o.price!=null?"€"+o.price.toFixed(0):"—"}</td>
   <td class="num">${o.bid!=null?"€"+o.bid.toFixed(0):`<span class="muted">none</span>`}</td>
   <td class="num muted">${o.ask!=null?"€"+o.ask.toFixed(0):"—"}</td>
   <td class="num">${money(o.sell_now_profit)}</td>
   <td class="num muted">${o.list_ask_profit==null?"—":"€"+o.list_ask_profit.toFixed(2)}</td>
   <td class="num">${o.goat_offer!=null?"€"+o.goat_offer.toFixed(0):`<span class="muted">—</span>`}</td>
   <td class="num">${money(o.goat_profit)}</td>
   <td class="muted">${esc((o.last_alerted||"").slice(5,16).replace("T"," "))}</td></tr>`}
  h+=`</table></div>
  <div class="sub muted" style="margin-top:8px">⚡ = sell-now clears the €${s.min_profit_eur} floor
  on StockX or GOAT (what you get dumping into the live bid / GOAT offer; GOAT
  figures use Alias fees). "List @ ask" is shown for context only —
  it requires waiting for a buyer. Rows from before sell-now gating may show a
  healthy list-ask profit next to a negative sell-now figure; that is the honest picture.</div>`}
 if(d.scanner.recent_errors.length){
  h+=`<h2>Recent errors</h2><pre>${d.scanner.recent_errors.join("\\n")
      .replace(/[<>&]/g,x=>({"<":"&lt;",">":"&gt;","&":"&amp;"}[x]))}</pre>`}
 h+=`<h2>Live log</h2><pre>${d.scanner.log_tail.join("\\n")
     .replace(/[<>&]/g,x=>({"<":"&lt;",">":"&gt;","&":"&amp;"}[x]))}</pre>`;
 document.getElementById("app").innerHTML=h;
}
tick();setInterval(tick,10000);
</script></body></html>"""


def create_server(cfg: AppConfig, host: str = "127.0.0.1", port: int = 8787,
                  runtime=None) -> ThreadingHTTPServer:
    username = os.environ.get("DASHBOARD_USERNAME", "")
    password = os.environ.get("DASHBOARD_PASSWORD", "")
    if bool(username) != bool(password):
        raise ValueError("Set both DASHBOARD_USERNAME and DASHBOARD_PASSWORD")
    if host not in {"127.0.0.1", "localhost", "::1"} and not password:
        raise ValueError("Public dashboard requires authentication")

    class Handler(BaseHTTPRequestHandler):
        def _authorized(self):
            monitor_token = os.environ.get("ARB_MONITOR_TOKEN", "")
            if (self.command == "GET" and monitor_token
                    and urlsplit(self.path).path in {"/api/ops/health", "/api/stats"}
                    and self.headers.get("Authorization", "").startswith("Bearer ")):
                supplied = self.headers["Authorization"].removeprefix("Bearer ")
                if hmac.compare_digest(supplied.encode(), monitor_token.encode()):
                    return True
            if not password:
                return True
            try:
                scheme, token = self.headers.get("Authorization", "").split(" ", 1)
                decoded = base64.b64decode(token, validate=True).decode("utf-8")
                supplied_user, supplied_password = decoded.split(":", 1)
                valid = scheme.lower() == "basic" and hmac.compare_digest(
                    supplied_user.encode(), username.encode()) and hmac.compare_digest(
                    supplied_password.encode(), password.encode())
            except (ValueError, UnicodeError, binascii.Error):
                valid = False
            if not valid:
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="stockx-arb", charset="UTF-8"')
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
            return valid

        def do_GET(self):                      # noqa: N802
            if self.path == "/healthz":
                healthy = runtime is None or runtime.healthy()
                self._send(json.dumps({"status": "ok" if healthy else "unhealthy"}).encode(),
                           "application/json", 200 if healthy else 503)
                return
            if not self._authorized():
                return
            if runtime is not None and self.path == "/migration":
                from .railway_runtime import MIGRATION_PAGE
                self._send(MIGRATION_PAGE.encode(), "text/html; charset=utf-8")
                return
            if runtime is not None and self.path == "/api/ops/health":
                self._send(json.dumps(runtime.maintenance.health()).encode(), "application/json")
                return
            if runtime is not None and urlsplit(self.path).path == "/api/ops/status":
                try:
                    job_id = parse_qs(urlsplit(self.path).query).get("id", [""])[0]
                    result = runtime.maintenance.status(job_id)
                    self._send(json.dumps(result).encode(), "application/json")
                except ValueError:
                    self._send(b'{"error":"Unknown operation"}', "application/json", 400)
                return
            if runtime is not None and urlsplit(self.path).path == "/api/ops/backup":
                try:
                    job_id = parse_qs(urlsplit(self.path).query).get("id", [""])[0]
                    path = runtime.maintenance.backup_file(job_id)
                    size = path.stat().st_size
                    start, end = 0, size - 1
                    partial = self.headers.get("Range")
                    if partial:
                        import re
                        match = re.fullmatch(r"bytes=(\d+)-(\d*)", partial)
                        if not match:
                            raise ValueError("Invalid range")
                        start = int(match[1])
                        end = min(int(match[2]), size - 1) if match[2] else size - 1
                        if start > end or start >= size:
                            raise ValueError("Invalid range")
                    self.send_response(206 if partial else 200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(end - start + 1))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Content-Disposition", 'attachment; filename="stockx-recovery.zip"')
                    if partial:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.end_headers()
                    with path.open("rb") as stream:
                        stream.seek(start)
                        left = end - start + 1
                        while left:
                            block = stream.read(min(left, 1024 * 1024))
                            if not block:
                                break
                            self.wfile.write(block)
                            left -= len(block)
                except ValueError:
                    self._send(b'{"error":"Invalid backup or range"}', "application/json", 400)
                return
            if runtime is not None and self.path in ("/api/alias-repricing", "/alias-repricing.csv"):
                from .alias_repricing import report
                self._send(*report(runtime.directory, self.path.endswith(".csv")))
                return
            if runtime is not None and self.path == "/api/runtime":
                self._send(json.dumps(runtime.status()).encode(), "application/json")
                return
            if self.path == '/favicon.ico':
                self.send_response(204)
                self.end_headers()
            elif self.path == '/ghost':
                from .ghost_dashboard import PAGE as GHOST_PAGE
                self._send(GHOST_PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif self.path == '/api/ghost':
                from .ghost_inventory import load
                board = cfg.db_file.parent / "ghost-inventory" / "board.json"
                report = load(board, {})
                self._send(json.dumps({key: report.get(key) for key in ("at", "coverage", "shadow")}).encode(),
                           "application/json")
            elif self.path == '/sourcing':
                from .sourcing_dashboard import PAGE as SOURCING_PAGE
                self._send(SOURCING_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
            elif self.path == '/api/sourcing':
                from .sourcing_worker import board_path
                try:
                    body = board_path(cfg).read_bytes()
                except FileNotFoundError:
                    body = b'{}'
                self._send(body, 'application/json')
            elif urlsplit(self.path).path in ('/sportland','/api/sportland'):
                from .sportland_prices import prices, render
                with closing(_connect_ro(cfg.db_file)) as reader:
                    result = prices(reader, parse_qs(urlsplit(self.path).query))
                if urlsplit(self.path).path == '/sportland':
                    self._send(render(result), 'text/html; charset=utf-8')
                else:
                    self._send(json.dumps(result).encode(), 'application/json')
            elif self.path == '/sportland/leads':
                from .sportland_leads_page import PAGE as LEADS_PAGE
                self._send(LEADS_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
            elif urlsplit(self.path).path in ('/api/sportland/leads', '/api/sportland/sizes', '/api/sportland/check'):
                from . import sportland_leads
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                try:
                    with closing(_connect_ro(cfg.db_file)) as reader:
                        if url.path.endswith('/leads'):
                            saved = reader.execute('SELECT v FROM kv WHERE k=?', (sportland_leads.LEADS,)).fetchone()
                            result = json.loads(saved[0]) if saved else dict(leads=[])
                        elif url.path.endswith('/sizes'):
                            result = dict(products=sportland_leads.find(reader, query.get('code')))
                        else:
                            result = sportland_leads.check_result(reader, int(query.get('id', '')))
                    self._send(json.dumps(result).encode(), 'application/json')
                except (ValueError, sqlite3.Error) as error:
                    self._send(json.dumps({'error': str(error)}).encode(), 'application/json', 400)
            elif urlsplit(self.path).path == '/api/inventory':
                try:
                    body = json.dumps(collect_inventory(cfg, parse_qs(urlsplit(self.path).query))).encode()
                except (ValueError, sqlite3.Error) as error:
                    self.send_error(400, str(error))
                    return
                self._send(body, 'application/json')
            elif self.path.startswith("/api/stats"):
                try:
                    if self.headers.get("Authorization", "").startswith("Bearer ") and username:
                        body = json.dumps(monitor_stats(cfg)).encode()
                    else:
                        body = json.dumps(collect_stats(cfg), default=str).encode()
                except sqlite3.Error:
                    self.send_error(503, "Scanner database unavailable")
                    return
                except Exception as e:         # never take the page down
                    body = json.dumps({"error": str(e)}).encode()
                self._send(body, "application/json")
            elif self.path == '/inventory':
                from .inventory_dashboard import PAGE as INVENTORY_PAGE
                self._send(INVENTORY_PAGE.encode('utf-8'), 'text/html; charset=utf-8')
            elif self.path in ("/", "/index.html"):
                self._send(PAGE.encode("utf-8"), "text/html; charset=utf-8")
            else:
                self.send_error(404)

        def do_POST(self):                     # noqa: N802
            if not self._authorized():
                return
            if runtime is None or not password:
                self.send_error(404)
                return
            origin = self.headers.get("Origin")
            if (self.headers.get("Sec-Fetch-Site") == "cross-site"
                    or (origin and urlsplit(origin).netloc != self.headers.get("Host"))):
                self.send_error(403)
                return
            try:
                if self.path.startswith("/api/ops/"):
                    if self.headers.get("X-Arb-Operation") != "confirmed":
                        raise ValueError("Explicit operation header required")
                    action = self.path.removeprefix("/api/ops/")
                    job_id = self.headers.get("Idempotency-Key", "")
                    result = runtime.maintenance.start(action, job_id)
                elif self.path == "/api/sportland/check":
                    length = int(self.headers.get("Content-Length", "0"))
                    if self.headers.get("Content-Type") != "application/json" or not 1 <= length <= 2048:
                        raise ValueError("Invalid size check")
                    data = json.loads(self.rfile.read(length))
                    if not isinstance(data, dict):
                        raise ValueError("Invalid size check")
                    from . import sportland_leads
                    from .db import Database
                    writer = Database.open_worker(cfg.db_file)
                    try:
                        result = sportland_leads.request_check(writer, data)
                    finally:
                        writer.close()
                elif self.path == "/api/runtime/import":
                    if self.headers.get("Content-Type") != "application/octet-stream":
                        raise ValueError("Upload a SQLite backup as application/octet-stream")
                    result = runtime.import_database(self.rfile, int(self.headers.get("Content-Length", "0")))
                elif self.path == "/api/runtime/upload/start":
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 1 <= length <= 4096:
                        raise ValueError("Invalid upload manifest size")
                    manifest = json.loads(self.rfile.read(length))
                    if not isinstance(manifest, dict):
                        raise ValueError("Invalid upload manifest")
                    result = runtime.start_upload(manifest.get("size"), manifest.get("sha256"))
                elif self.path == "/api/runtime/upload/chunk":
                    result = runtime.upload_chunk(
                        self.headers.get("X-Upload-ID", ""),
                        int(self.headers.get("X-Upload-Offset", "-1")), self.rfile,
                        int(self.headers.get("Content-Length", "0")),
                        self.headers.get("X-Chunk-SHA256", ""))
                elif self.path == "/api/runtime/upload/finish":
                    result = runtime.finish_upload(self.headers.get("X-Upload-ID", ""))
                elif self.path == "/api/runtime/enable":
                    if self.headers.get("X-VPS-Scanner-Stopped") != "yes":
                        raise ValueError("Confirm the VPS scanner is stopped first")
                    result = runtime.enable()
                else:
                    self.send_error(404)
                    return
                self._send(json.dumps(result).encode(), "application/json")
            except (ValueError, OSError, sqlite3.Error, zipfile.BadZipFile) as error:
                log.warning("Migration request rejected: %s", type(error).__name__)
                self._send(json.dumps({"error": str(error)}).encode(), "application/json", 400)

        def _send(self, body: bytes, ctype: str, status: int = 200) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):          # quiet: no per-request noise
            pass

    return ThreadingHTTPServer((host, port), Handler)


def run_dashboard(cfg: AppConfig, host: str = "127.0.0.1", port: int = 8787) -> None:
    server = create_server(cfg, host, port)
    print(f"dashboard: http://{host}:{port}  (Ctrl+C to stop)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
