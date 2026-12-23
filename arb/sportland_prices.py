"""Read-only, authenticated Sportland discovery view. No external requests."""
from __future__ import annotations

import json
from datetime import datetime, timezone, timedelta
from html import escape
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from .sportland_kust import BASE, MAX_AGE, PATH, STATE

TALLINN = ZoneInfo("Europe/Tallinn")
VIEWS = {"all":"All listings","new":"New at Sportland","sale":"Discounts",
         "drops":"Observed drops","shoes":"Shoes","stock":"Listed in stock"}


def when(stamp):
    return datetime.fromisoformat(stamp).astimezone(TALLINN).strftime("%d %b, %H:%M") if stamp else "—"


def prices(conn, params):
    def get(key,default=''):
        return params.get(key,[default])[0].strip()[:90]
    view = get('view','all')
    if view not in VIEWS:
        view='all'
    q = get("q")
    try:
        page=max(1,min(10000,int(get('page','1'))))
    except ValueError:
        page=1
    blank=dict(view=view,q=q,page=1,total=0,pages=1,items=[],state={})
    rec=conn.execute('SELECT v FROM kv WHERE k=?',(STATE,)).fetchone()
    if not rec:
        return blank
    st=json.loads(rec[0])
    cutoff=(datetime.now(timezone.utc)-timedelta(seconds=MAX_AGE)).isoformat()
    recent=(datetime.now(timezone.utc)-timedelta(days=2)).isoformat()
    terms=["observed>=:cutoff"]
    args=dict(cutoff=cutoff,term=q,featured=recent,baseline=st.get("baseline"),
              good=st.get("last_good_round"))
    if args["good"]:
        # Dropping out of a comparison listing cannot prove the item sold out.
        terms.append("round_id>=:good")
    if q:
        terms.append("(instr(lower(name),lower(:term))>0 OR instr(path,lower(:term))>0)")
    filters={
        'new':"featured>=:featured OR (first_seen>=:baseline AND first_seen>=:featured)",
        'sale':"regular>price AND status!='stale'",
        'drops':"old_price>price AND status!='stale'",
        'stock':"status='in'",
        'shoes':"""category='246' OR lower(name) LIKE '%shoe%' OR lower(name) LIKE '%sneaker%'
            OR lower(name) LIKE '%boot%' OR lower(name) LIKE '%trainer%' OR lower(name) LIKE '%slide%'
            OR lower(name) LIKE '%sandal%'"""
    }
    if view in filters:
        terms.append('('+filters[view]+')')
    order={"sale":"1.0*price/regular,observed DESC","drops":"changed DESC",
           "new":"first_seen DESC,featured DESC"}.get(view,"first_seen DESC")
    where=" FROM sportland_kust WHERE "+" AND ".join(terms)
    count=conn.execute("SELECT count(*)"+where,args).fetchone()[0]
    pages=max(1,(count+49)//50)
    page=min(page,pages)
    args['start']=(page-1)*50
    rows=conn.execute("""SELECT path,name,price,regular,status,observed,
        old_price,changed,featured>=:featured AS is_new,first_seen,
        first_seen>=:baseline AND first_seen>=:featured AS added""" + where +
        " ORDER BY "+order+",path LIMIT 50 OFFSET :start",args).fetchall()
    # Do not publish any internal credentials or queue contents.
    state={k:st.get(k) for k in ("last","pages","complete","expected","last_error","skipped","round","example","baseline")}
    state["loaded"]=conn.execute("SELECT count(*) FROM sportland_kust WHERE round_id=?",
                                  (st["round"],)).fetchone()[0]
    return dict(view=view,q=q,page=page,total=count,pages=pages,
                items=[dict(r) for r in rows if PATH.fullmatch(r["path"])],state=state)


TOP = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sportland Estonia · Price tracker</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f6f8;color:#21374a;font:15px/1.5 "Segoe UI",sans-serif}
main{width:min(1150px,94%);margin:32px auto}a{color:#086866;text-underline-offset:3px}
h1{font-size:clamp(26px,4vw,36px);line-height:1.2;letter-spacing:-.03em;margin:24px 0 8px}
p{margin:8px 0;max-width:92ch}.muted,small{color:#566a77}small{display:block}
nav,form,footer,header{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
header,footer{justify-content:space-between}nav{margin:22px 0 12px}
nav a,button,input{font:inherit;border:1px solid #becdd5;border-radius:6px;padding:8px 13px;background:white;text-decoration:none}
[aria-current],button{color:white;background:#09605c;border-color:#09605c;cursor:pointer}
input{flex:1;min-width:120px}footer{margin:16px 0}
section{overflow:auto;background:white;border:1px solid #dce4ea;border-radius:9px}
table{width:100%;border-spacing:0;font-variant-numeric:tabular-nums}td,th{padding:12px 14px;text-align:right;border-bottom:1px solid #e4eaee;white-space:nowrap}
th{font-size:13px;background:#e8eff2}td:first-child,th:first-child{text-align:left;white-space:normal;min-width:205px}
tr:hover{background:#f7fbfa}strong{color:#076b51}em{font-style:normal;color:#85480f}
del{color:#647582}td small{font-size:12px;margin-top:3px}a:focus-visible,button:focus-visible,input:focus-visible{outline:3px solid #37a8af}
@media(max-width:650px){main{margin:18px auto}td,th{padding:8px}nav a{font-size:14px;padding:6px 9px}}
</style><main><header><a href="/inventory">← Pickup inventory</a> <a href="/sportland/leads">Leads and size check</a>
<a rel="noreferrer" href="https://kust.ee/en/shop/sportland">Source · Kust</a></header>
<h1>Sportland Estonia</h1>
<p>Product prices and availability reported by Kust. Shop updates can lag. Sizes and pickup locations still need confirmation from Sportland.</p>"""


def render(data):
    st=data["state"]
    q=escape(data["q"],quote=True)
    view=data["view"]
    def link(label,v,p=1):
        params=escape(urlencode(dict(q=data['q'],view=v,page=p)))
        flag=' aria-current="page"' if view==v and p==data["page"] else ''
        return f'<a href="?{params}"{flag}>{label}</a>'
    parts=[TOP]
    if st:
        state="Last pass finished" if st["complete"] else "Checking categories"
        if st["skipped"]:
            state+=f' · {int(st["skipped"])} pages skipped'
        if st["last_error"]:
            state="Temporarily paused"
        parts.append(f'<p><b>{state}</b> · {st["loaded"]:,} distinct listings seen this pass · '
                     f'{st["pages"]:,} pages · Last read {when(st["last"])} Tallinn time</p>')
    sample=st.get("example")
    if (sample and PATH.fullmatch(sample["path"]) and
            datetime.fromisoformat(sample["read"])>=datetime.now(timezone.utc)-timedelta(minutes=45)):
        parts.append(f'<p class="muted">One offer checked {when(sample["read"])} · '
                     f'<a rel="noreferrer" href="{BASE}{escape(sample["path"])}">{escape(sample["name"])}</a>'
                     f' · €{sample["price"]/100:.2f} · Kust showed “{escape(sample["note"])}” at that time.</p>')
    parts.append('<p class="muted">Only listings read in the last eight hours appear here. '
                 '“New” covers featured arrivals from the last 48 hours and products first seen in that period after the initial scan.</p>')
    parts.append('<nav>'+''.join(link(name,key) for key,name in VIEWS.items())+'</nav>')
    parts.append(f'<form method="get"><input type="hidden" name="view" value="{view}">'
                 f'<input aria-label="Search listings" name="q" value="{q}" placeholder="Search brand or product">'
                 '<button>Search</button><a href="/sportland">Reset</a></form>')
    pager=(f'<footer><span>{data["total"]:,} results · Page {data["page"]:,} of {data["pages"]:,}</span><div>'
           + (link("Previous",view,data["page"]-1)+' &nbsp; ' if data["page"]>1 else '')
           + (link("Next",view,data["page"]+1) if data["page"]<data["pages"] else '')+'</div></footer>')
    parts.append(pager+'<section><table><thead><tr><th>Product</th><th>Listed price</th>'
                 '<th>Discount</th><th>Reported stock</th><th>Read in Tallinn</th></tr></thead><tbody>')
    for item in data["items"]:
        p,r,old=item["price"],item["regular"],item["old_price"]
        label={"in":"In stock","out":"Out of stock","stale":"Outdated"}.get(item["status"],"Unknown")
        link_url=escape(BASE+item["path"])
        info='Featured arrival' if item["is_new"] else ('First seen '+when(item["first_seen"]) if item["added"] else '')
        if old and old>p and item['status']!='stale':
            info+=(' · ' if info else '')+f'Down from €{old/100:.2f} on {when(item["changed"])}'
        sale=r and r>p and item['status']!='stale'
        price=(f'<del>€{r/100:.2f}</del> ' if sale else '')+f'€{p/100:.2f}'
        off=f'<strong>−{100*(r-p)/r:.0f}%</strong>' if sale else '—'
        parts.append(f'<tr><td><a rel="noreferrer" href="{link_url}">{escape(item["name"])}</a>'
                     f'<small>{info}</small></td><td>{price}</td><td>{off}</td><td>{label}</td>'
                     f'<td>{when(item["observed"])}</td></tr>')
    if not data["items"]:
        empty="Waiting for the first catalog read." if not st else "No recent listings match this filter."
        parts.append(f'<tr><td colspan="5">{empty}</td></tr>')
    parts.append('</tbody></table></section>'+pager+'</main></html>')
    return ''.join(parts).encode()
