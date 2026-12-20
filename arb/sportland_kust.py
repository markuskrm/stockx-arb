"""Independent product-level Sportland Estonia observations from Kust.

Only the public shop, its category pages, and its own product cards are read.
Never mix comparison-site observations with verified retail or size records.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from contextlib import closing
from datetime import datetime, timezone, timedelta
from html.parser import HTMLParser

from . import sportland_catalog as catalog
from .db import Database
from .inventory_store import now
from .retailers.base import PoliteFetcher

log = logging.getLogger(__name__)
HOST = "kust.ee"
BASE = "https://" + HOST
SHOP = "/en/shop/sportland"
STATE = "sportland:kust:v1"
HOME_INTERVAL = 15 * 60
ROUND_INTERVAL = 4 * 3600
MAX_AGE = 8 * 3600
PATH = re.compile(r"/en/p/[a-z0-9][a-z0-9_-]{0,255}")
LINK = re.compile(SHOP + r"\?category=(\d{1,8})(?:&page=([1-9]\d{0,3}))?")
MONEY = re.compile(r"€((?:\d{1,3},)?\d{1,4})\.(\d{2})")
VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())


def norm(s):
    return " ".join((s or "").replace("’", "'").casefold().split())


def money(value):
    m = MONEY.fullmatch(value)
    if m:
        v = int(m[1].replace(",", "")) * 100 + int(m[2])
        if 0 < v < 1000000:
            return v


class ShopPage(HTMLParser):
    """Parse only the merchant's labeled prices, never Kust's cross-shop minimum."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []
        self.rows, self.categories, self.pages = {}, {}, {}
        self.head, self.section = "", ""
        self.card = None
        self.link = None
        self.bad = set()
        self.count = 0

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        a = dict(attrs)
        test = a.get("data-testid")
        if tag == "section":
            self.section = ""
        if tag == "a":
            href = a.get("href") or ""
            ref = LINK.fullmatch(href)
            if ref:
                if ref[2]:
                    self.pages.setdefault(ref[1],set()).add(int(ref[2]))
                else:
                    self.link = (ref[1], [])
            if PATH.fullmatch(href):
                self.card = dict(path=href, title=[], prices=[], seller=[], stock=None,
                                 fresh=self.section=="New at this shop", stale=False,
                                 grid=any(key=="product-grid" for _,key in self.stack))
        if self.card is not None and test=="product-card-availability":
            self.card["stock"] = {"inStock":"in","outOfStock":"out"}.get(a.get("data-availability"))
        self.stack.append((tag,test))

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        while self.stack:
            t,_ = self.stack.pop()
            if t==tag:
                break
        if tag=="a":
            if self.link:
                cat, chunks = self.link
                number = re.search(r"(\d[\d,]*)$", "".join(chunks).strip())
                if number:
                    self.categories[cat] = int(number[1].replace(",",""))
                self.link = None
            if self.card is not None:
                self.finish_card()
                self.card = None

    def handle_data(self, data):
        data = data.strip()
        if not data or not self.stack or self.stack[-1][0] in ("script","style"):
            return
        if self.link:
            self.link[1].append(data)
        if self.stack[-1][0]=="h1":
            self.head += data
        if self.stack[-1][0]=="h2":
            self.section = data
        c = self.card
        if c is None:
            return
        keys = {k for _,k in self.stack[-6:]}
        if "product-card-title" in keys:
            c["title"].append(data)
        elif "product-card-shop-name" in keys:
            c["seller"].append(data)
        elif "product-card-shop-price" in keys:
            c["prices"].append(money(data))
        if "price may have changed" in data.lower() or "outdated" in data.lower():
            c["stale"] = True

    def finish_card(self):
        c = self.card
        values = c["prices"]
        name = " ".join(" ".join(c["title"]).split())
        if (" ".join(c["seller"])!="at Sportland" or not 1<=len(values)<=2
                or not all(values) or not 2<=len(name)<=250):
            return
        price = values[-1]
        if len(values)==2 and values[0]<price:
            return
        before = values[0] if values[0]>price else None
        key = c["path"]
        if c["grid"]:
            self.count += 1
        status = "stale" if c["stale"] else c["stock"] or "unknown"
        item = dict(path=key,name=name,price=price,regular=before,status=status,
                    featured=c["fresh"],grid=c["grid"])
        prev = self.rows.get(key)
        if prev:
            if any(prev[k]!=item[k] for k in ("name","price","regular","status")):
                self.bad.add(key)
            item["featured"] |= prev["featured"]
            item["grid"] |= prev["grid"]
        self.rows[key] = item


def parse(body):
    if not body or len(body)>8_000_000:
        raise ValueError("Invalid shop page size")
    parser = ShopPage()
    # Do not parse application scripts or styles as catalog content.
    parser.feed(re.sub(r"<(script|style|svg)\b[^>]*>.*?</\1\s*>", "", body, flags=re.I|re.S))
    parser.close()
    for key in parser.bad:
        parser.rows.pop(key,None)
    if parser.head.strip()!="Sportland" or not parser.rows:
        raise ValueError("Expected Sportland shop cards")
    return parser


def prepare(db):
    catalog.prepare(db)
    with db.conn:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS sportland_kust(
            path TEXT PRIMARY KEY, name TEXT NOT NULL, price INTEGER NOT NULL,
            regular INTEGER, status TEXT NOT NULL, first_seen TEXT NOT NULL,
            observed TEXT NOT NULL, featured TEXT, old_price INTEGER, changed TEXT,
            category TEXT, round_id TEXT, hint_url TEXT, stock_changed TEXT)""")


def name_index(db):
    """A unique whole-title match can prioritize a URL. Never use it to price a size."""
    by_name = {}
    for url,name,price in db.conn.execute(
            "SELECT url,name,price FROM retail_products WHERE retailer='sportland'"):
        if not name or not url or not catalog.URL.fullmatch(url):
            continue
        key = norm(name)
        by_name[key] = None if key in by_name else (url,round(price*100))
    return by_name


def save(db, page, index, state, category=None):
    seen = now()
    added = lower = queued = 0
    with db.conn:
        for path,r in page.rows.items():
            if category is not None and not r["grid"]:
                continue
            prev = db.conn.execute(
                "SELECT price,status,observed FROM sportland_kust WHERE path=?", (path,)).fetchone()
            match = index.get(norm(r["name"]))
            newly_listed = prev is None and bool(state.get("baseline"))
            delta = prev and r["price"] < prev["price"] and prev["status"]!="stale"
            restock = prev and prev["status"]=="out" and r["status"]=="in"
            added += int(prev is None)
            lower += int(bool(delta and r["status"]!="stale"))
            url = match[0] if match else None
            db.conn.execute("""INSERT INTO sportland_kust
                (path,name,price,regular,status,first_seen,observed,featured,category,round_id,hint_url)
                VALUES (?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(path) DO UPDATE SET
                name=excluded.name,price=excluded.price,regular=excluded.regular,status=excluded.status,
                featured=coalesce(excluded.featured,featured),observed=excluded.observed,
                old_price=CASE WHEN excluded.price<>price THEN price ELSE old_price END,
                changed=CASE WHEN excluded.price<>price THEN excluded.observed ELSE changed END,
                stock_changed=CASE WHEN excluded.status<>status THEN excluded.observed ELSE stock_changed END,
                category=coalesce(excluded.category,category),round_id=excluded.round_id,
                hint_url=excluded.hint_url""",
                (path,r["name"],r["price"],r["regular"],r["status"],seen,seen,
                 seen if r["featured"] else None,category,state["round"],url))
            if not (match and r["status"]=="in" and (
                    r["price"]<match[1] or delta or restock or r["featured"] or newly_listed)):
                continue
            # Rechecks only. Never change stock errors, refusal timers, price or alert history.
            rank = 112 if catalog.FOOTWEAR.search(r["name"]+" "+url) else 70
            cur = db.conn.execute("""INSERT INTO sportland_sweep(url,priority,reason,queued,hint)
              VALUES(?,?,'kust_recheck',?,?) ON CONFLICT(url) DO UPDATE SET
              priority=max(priority,excluded.priority),reason=excluded.reason,queued=excluded.queued,
              checked=NULL,hint=excluded.hint WHERE
              (checked IS NULL AND (priority<excluded.priority OR
                   (reason='kust_recheck' AND excluded.hint<coalesce(hint,10000))))
              OR (checked IS NOT NULL AND (? OR checked<?))""",
              (url,rank,seen,r["price"]/100,bool(delta or restock),
               (datetime.now(timezone.utc)-timedelta(days=1)).isoformat()))
            queued += cur.rowcount
    return added,lower,queued


def url_for(job):
    if job is None:
        return BASE+SHOP
    cat,n = job
    if not re.fullmatch(r"\d{1,8}",cat) or type(n)!=int or not 1<=n<=416:
        raise ValueError("Invalid Kust page")
    return BASE+SHOP+"?category="+cat+("&page="+str(n) if n>1 else "")


def batch(state, page, job, stamp):
    """Use only advertised categories and next page links. Sort/search routes stay unused."""
    if job is None:
        if not page.categories or len(page.categories)>60:
            raise ValueError("No merchant categories")
        if stamp>=state.get("next_round",0) and not state.get("todo"):
            cats = sorted(page.categories, key=lambda x: (x!="246",x!="0",x!="257",x))
            state.update(round=now(),todo=[[c,1] for c in cats],pages=0,skipped=0,
                         complete=None,expected=sum(page.categories.values()),
                         next_round=stamp+ROUND_INTERVAL,errors=0)
        state["home"] = stamp+HOME_INTERVAL
    else:
        cat,n=job
        if not page.count:
            raise ValueError("Empty shop category")
        state["todo"].pop(0)
        state["pages"] += 1
        if n<416 and n+1 in page.pages.get(cat,()):
            # Give the first screen of each group a turn and then prioritize footwear.
            next_job = [cat,n+1]
            if cat=="246" and n>=2 and n%5:
                state["todo"].insert(0,next_job)
            else:
                state["todo"].append(next_job)
    return state


def finish_page(state):
    """Call only after the final page's observations have committed."""
    if not state["todo"] and not state.get("complete"):
        state["complete"] = now()
        if not state["skipped"]:
            state.setdefault("baseline",state["complete"])
            state["baseline_version"] = 2
            state["last_good_round"] = state["round"]


def load_progress(db):
    state = json.loads(db.kv_get(STATE) or "{}")
    if state.get("baseline") and not state.get("baseline_version"):
        # The original boundary was captured immediately before the final
        # INSERT batch. Its rows share a single timestamp. Only exclude that
        # exact batch if recorded within a second of the original boundary.
        cutoff = datetime.fromisoformat(state["baseline"])
        row = db.conn.execute("""SELECT first_seen,count(*) FROM sportland_kust
                WHERE first_seen>=? AND first_seen<? GROUP BY first_seen
                ORDER BY first_seen LIMIT 1""",
                (state["baseline"],(cutoff+timedelta(seconds=1)).isoformat())).fetchone()
        if row:
            state["baseline"]=(datetime.fromisoformat(row[0])+timedelta(microseconds=1)).isoformat()
        state["baseline_version"]=2
        db.kv_set(STATE,json.dumps(state))
        arrivals = db.conn.execute("""SELECT name,price,path FROM sportland_kust
                  WHERE first_seen>=? ORDER BY first_seen DESC""",(state["baseline"],)).fetchall()
        log.info("Sportland Kust initial pass correction excluded=%d arrivals=%d",
                 row[1] if row else 0,len(arrivals))
        for name,price,path in arrivals[:6]:
            log.info("Sportland Kust addition %s",json.dumps(
                dict(title=name[:80],eur=price/100,path=path),ensure_ascii=False))
    return state


def summary(db,state):
    return dict(db.conn.execute("""SELECT count(*) AS products,
        coalesce(sum(regular>price),0) AS discounted,coalesce(sum(status='in'),0) AS listed_in_stock,
        coalesce(sum(hint_url IS NOT NULL),0) AS name_matches,
        coalesce(sum(old_price>price),0) AS down,coalesce(sum(featured>=?),0) AS featured,
        coalesce(sum(category='246'),0) AS shoes,
        coalesce(sum(first_seen>=?),0) AS since_baseline
        FROM sportland_kust WHERE round_id=?""",(state["round"],state.get("baseline"),state["round"])).fetchone())



def price_note(body, card):
    """Match one merchant, amount and explicit public update label in a product offer."""
    if not body or len(body)>8_000_000:
        return None
    content = re.sub(r"<(script|style|svg)\b[^>]*>.*?</\1\s*>", "", body, flags=re.I|re.S)
    matches = []
    for row in content.split('data-testid="offer-row"')[1:]:
        row = row.partition("</li>")[0]
        if 'href="/en/shop/sportland"' not in row:
            continue
        prices = re.findall(r">(\s*€[\d,.]+\s*)<",row)
        if len(prices)!=1 or money(prices[0].strip())!=card["price"]:
            continue
        stamp = re.search(r'data-testid="offer-checked"[^>]*>\s*'
                          r'Price updated (today|yesterday) at ([01]\d|2[0-3]):([0-5]\d)\s*<',row)
        if stamp:
            matches.append(f"Price updated {stamp[1]} at {stamp[2]}:{stamp[3]}")
    if len(matches)==1:
        return dict(path=card["path"],name=card["name"],price=card["price"],
                    note=matches[0],read=now())


async def sample_offer(db, state, fetcher, card):
    """One public detail for context per shop refresh. Never project its age onto other items."""
    url = BASE + card["path"]
    response = await fetcher.get_response(url)
    if response is None or str(response.url)!=url:
        return
    example = await asyncio.to_thread(price_note,response.text,card)
    if example:
        state["example"]=example
        db.kv_set(STATE,json.dumps(state))
        log.info("Sportland Kust update sample %s",json.dumps(example,ensure_ascii=False))


async def cycle(db, state, fetcher, index):
    stamp = time.time()
    cool = max(db.retailer_host_cooldown(HOST),state.get("defer",0))
    if cool>stamp:
        return min(3600,cool-stamp+1)
    if state.get("home",0)<=stamp or (not state.get("todo") and stamp>=state.get("next_round",0)):
        job = None
    elif state.get("todo"):
        job = state["todo"][0]
    else:
        return min(state["home"],state["next_round"])-stamp
    url = url_for(job)
    try:
        # Never follow merchant redirects or count click-outs.
        response = await fetcher.get_response(url)
        if (response is None or str(response.url)!=url
                or "text/html" not in response.headers.get("content-type","").lower()):
            raise ValueError("No shop page")
        page = await asyncio.to_thread(parse, response.text)
        updated = dict(state,todo=list(state.get("todo",[])))
        batch(updated,page,job,time.time())
        if job is None or not index:
            index.clear()
            index.update(name_index(db))
        added,drops,queued=save(db,page,index,updated,job[0] if job else None)
        finish_page(updated)
        updated.update(last=now(),errors=0,defer=0,last_error=None,error_job=None)
        updated["queued"] = state.get("queued",0)+queued if state.get("round")==updated["round"] else queued
        if job is None or updated["pages"]<=8 or updated["pages"]%25==0 or not updated["todo"]:
            report = dict(pages=updated["pages"],skipped=updated["skipped"],queued=updated["queued"],
                          expected=updated["expected"],complete=bool(updated["complete"]),
                          **summary(db,updated))
            log.info("Sportland Kust report %s",json.dumps(report))
            if job is None or updated["pages"]==1:
                examples = [dict(title=x["name"][:65],eur=x["price"]/100,
                    was=x["regular"]/100 if x["regular"] else None,
                    status=x["status"],path=x["path"]) for x in page.rows.values()
                    if (x["featured"] if job is None else x["regular"] and x["grid"])]
                log.info("Sportland Kust %s %s","featured" if job is None else "discounts",
                         json.dumps(examples[:4],ensure_ascii=False))
        if drops or queued:
            log.info("Sportland Kust page %s added=%d drops=%d queued=%d",job,added,drops,queued)
        state.clear()
        state.update(updated)
        db.kv_set(STATE,json.dumps(state))
        if job is None:
            example = next((x for x in page.rows.values() if x["status"]=="in"
                            and x["regular"] and x["grid"] and catalog.FOOTWEAR.search(x["name"])),None)
            if example:
                await sample_offer(db,state,fetcher,example)
        return 2
    except (ValueError,TypeError,KeyError) as err:
        state["errors"] = (state.get("errors",0)+1 if job==state.get("error_job") else 1)
        state["error_job"] = job
        status = fetcher.last_status.get(url)
        cooldown = db.retailer_host_cooldown(HOST)
        # A refusal stops the worker. A category that disappeared or no longer
        # has any usable cards must not permanently block every other category.
        if (job and state["errors"]>=2 and status in (200,404,410) and cooldown<=time.time()):
            state["todo"].pop(0)
            state["skipped"]+=1
            state["errors"]=0
            if not state["todo"]:
                state["complete"]=now()
        delay=max(3600 if status in (401,403,429) else 300, cooldown-time.time())
        state.update(defer=time.time()+delay,last_error=now())
        db.kv_set(STATE,json.dumps(state))
        log.warning("Sportland Kust paused page=%s status=%s error=%s wait=%ds",
                    job,status,type(err).__name__,int(delay))
        return delay


async def run(cfg):
    """An independent, restartable reader running only in the hosted inventory process."""
    check = datetime.now(timezone.utc) < datetime(2026,12,20,12,34,tzinfo=timezone.utc)
    while True:
        try:
            with closing(Database.open_worker(cfg.db_file)) as db:
                prepare(db)
                state = load_progress(db)
                index = {}
                fetcher = PoliteFetcher(8,db)
                fetcher._http.follow_redirects=False
                try:
                    if check and db.retailer_host_cooldown(HOST)<=time.time() and state.get('defer',0)<=time.time():
                        check=False
                        try:
                            await _check_independent_offers(db,fetcher)
                        except Exception as exc:
                            log.warning("Sportland offer mapping unavailable (%s)",type(exc).__name__)
                    deadline = time.monotonic()+900
                    while True:
                        delay = await cycle(db,state,fetcher,index)
                        await asyncio.sleep(max(2,delay))
                        if delay>60 or time.monotonic()>deadline:
                            break
                finally:
                    await fetcher.close()
        except Exception as exc:
            log.warning("Sportland Kust reader deferred (%s)",type(exc).__name__)
            await asyncio.sleep(300)


async def _check_independent_offers(db, fetcher):
    """One bounded check of the public offers already listed in our price dashboard.
    Never follow merchant or affiliate links. No inventory or notification writes.
    """
    import html
    from urllib.parse import urlsplit, parse_qsl
    def emit(**kw):
        log.info("Sportland offer mapping %s", json.dumps(kw,ensure_ascii=False))
    cutoff=(datetime.now(timezone.utc)-timedelta(seconds=MAX_AGE)).isoformat()
    raw=db.conn.execute("""SELECT name,price,path,regular,category,hint_url FROM sportland_kust
        WHERE observed>=? AND status='in' ORDER BY first_seen DESC, observed DESC""",(cutoff,)).fetchall()
    # Broad discovery only. Product version numbers are not sizes.
    number=r'(?:[2-4]\d|5[0-5])(?:[.,]5|[ -]?[12]/[23]|[½⅓⅔])?'
    specific=re.compile(r'(?<!\w)(?:eu|eur|size|suurus|nr\.?)\s*[:=-]?\s*'+number+r'(?!\d)|(?<!\d)'+number+r'\s*(?:eu|eur)\b|[\[(]\s*'+number+r'\s*[\])]|(?<!\d)(?:[2-4]\d|5[0-5])(?:[.,]5|[ -]?[12]/[23]|[½⅓⅔])(?!\d)',re.I)
    shoe=[r for r in raw if r['category']=='246' or catalog.FOOTWEAR.search(r["name"])]
    signal=[r for r in raw if specific.search(r["name"])]
    signals=[r for r in shoe if specific.search(r["name"])]
    numbers=[r for r in shoe if re.search(r'(?<!\w)'+number+r'(?!\w)',r['name'])]
    ids=[r for r in raw if re.search(r'(?<!\d)\d{12,14}(?!\d)',r['name'])]
    emit(total=len(raw),footwear=len(shoe),size_patterns=len(signal),shoe_patterns=len(signals),
         possible_code=len(ids),numbers=len(numbers),examples=[r['name'][:72] for r in (signals+signal+numbers)[:8]])
    targets={}
    for group,limit in [(signals,4),(signal,2),(ids,1),
                         ([r for r in shoe if re.search(r'adidas.*predator league|nike.*(air max|dunk low)',r['name'],re.I)],2),
                         ([r for r in shoe if r['regular'] and r['hint_url']],2),
                         ([r for r in shoe if r['regular']],2), (numbers,2)]:
        for r in group[:limit]:
            targets[r['path']]=r
    for path,card in list(targets.items())[:9]:
        if not PATH.fullmatch(path) or db.retailer_host_cooldown(HOST)>time.time():
            break
        res=await fetcher.get_response(BASE+path)
        if res is None or str(res.url)!=BASE+path or len(res.content)>8_000_000:
            emit(stopped=path)
            break
        body=res.text
        clean=re.sub(r"<(script|style|svg)\b[^>]*>.*?</\1\s*>", "", body, flags=re.I|re.S)
        rows=[part.partition('</li>')[0] for part in clean.split('data-testid="offer-row"')[1:]
              if 'href="/en/shop/sportland"' in part.partition('</li>')[0]]
        def key_tags(data):
            return sorted(set(k for k in re.findall(r'[\s"]((?:data-|aria-|itemprop)[a-zA-Z0-9_-]{0,40})=',data)
                              if k not in ('data-testid','aria-hidden','aria-label','aria-describedby')))[:18]
        def schema_keys(data):
            return sorted(set(re.findall(r'"([A-Za-z0-9_-]{0,22}(?:size|sku|mpn|gtin|ean|variant|availabilit|stockStatus|stockQuantity)[A-Za-z0-9_-]{0,20})"\s*:',data,re.I)))[:26]
        attrs=[]
        for row in rows[:2]:
            urls=[]
            for link in re.findall(r'href="([^"]+)"',row):
                url=urlsplit(html.unescape(link))
                if url.path=='/en/shop/sportland':
                    continue
                urls.append(dict(host=url.hostname or 'local',route=url.path.strip('/').split('/')[0][:20] if url.path.startswith(('/out/','/go/','/product/','/en/')) else 'other',
                                 params=sorted({k for k,_ in parse_qsl(url.query) if re.fullmatch(r'[\w-]{1,30}',k)})[:10]))
            label=html.unescape(re.sub(r'\s+',' ',re.sub(r'<[^>]+>',' ',row.partition('>')[2]))).strip()
            attrs.append(dict(markup=key_tags(row),has_size=bool(specific.search(label)),
                              offer_code=bool(re.search(r'\b(?:SKU|GTIN|EAN|MPN|product code|product ID|footwear_size)\b',label,re.I)),
                              links=urls[:2],price_stamp=re.findall(r'Price updated (?:yesterday|today) at \d\d:\d\d',label)[:1]))
        annotations=html.unescape(body).replace('\\"','"')
        ld=re.findall(r'<script[^>]+type="application/ld\+json"[^>]*>(.*?)</script>',body,re.S|re.I)
        emit(item=path,eur=card['price']/100,merchant=attrs,
             embedded=schema_keys(annotations),public_schema=schema_keys(" ".join(ld)),
             variant_specifiers=sorted(set(re.findall(r'data-testid="([^"]*(?:size|gtin|sku|attribute|variation|variant|barcode)[^"]*)"',clean,re.I)))[:10])
    emit(complete=True)
