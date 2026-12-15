"""Read-only sourcing dashboard. No remote scripts or third-party requests."""
PAGE = r'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Sourcing board</title>
<style>
:root{--ink:#21354d;--teal:#096a67;--mist:#edf3f7;--line:#d7e3e9;--rust:#92420d;--paper:#fff}
*{box-sizing:border-box}body{margin:0;background:var(--mist);color:var(--ink);font:15px/1.5 "Segoe UI",sans-serif;font-variant-numeric:tabular-nums}
main{max-width:1520px;margin:auto;padding:26px 32px}a{color:var(--teal);text-underline-offset:3px}
nav,header,footer,.line{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
nav,small{font-size:13px}nav a{margin-right:18px}h1,h2,h3,p{margin:0}
h1,h2{font-family:"Bahnschrift","Arial Narrow",sans-serif;line-height:1.15;letter-spacing:-.7px}
h1{font-size:34px;margin:22px 0 6px}h2{font-size:22px;margin:12px 0}
h3,th,label{font-size:12px;font-weight:650;letter-spacing:.4px}h3,th{text-transform:uppercase}
code,.money{font:14px Consolas,monospace}#ledger{border-inline-start:4px solid var(--teal);padding-left:15px;margin-top:14px}
#note{margin:12px 0;color:var(--rust)}#error{color:var(--rust);font-weight:600}
form{display:flex;gap:12px;flex-wrap:wrap;align-items:end;margin:16px 0}
label{display:grid;gap:4px;flex:1}label:first-child{flex:2}
input,select,button{font:15px "Segoe UI",sans-serif;color:inherit;min-width:0;border:1px solid var(--line);border-radius:5px;padding:9px 11px;background:var(--paper)}
button{cursor:pointer}button:disabled{opacity:.55;cursor:default}
:focus-visible{outline:3px solid var(--teal);outline-offset:3px}
.layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(330px,32%);gap:20px;align-items:start}
.scroll{overflow:auto;background:var(--paper);border:1px solid var(--line);border-radius:8px}
table{width:100%;border-collapse:collapse;text-align:left}th,td{border-bottom:1px solid var(--line);padding:11px 12px}
th{white-space:nowrap}td:first-child{width:45%;min-width:175px}
td:nth-last-child(-n+2),th:nth-last-child(-n+2){text-align:right}
tr[data-row]{cursor:pointer}tr[data-row]:hover{background:var(--mist)}
tr.chosen{box-shadow:inset 4px 0 var(--teal);background:var(--mist)}
td button{border:0;background:none;padding:0;text-align:left;color:var(--teal);font-weight:650}
td small,aside small{display:block;overflow-wrap:anywhere}footer{margin:12px 0}
aside{background:white;border-radius:8px;overflow-wrap:anywhere;position:sticky;top:14px;max-height:calc(100vh - 28px);overflow:auto;border:1px solid var(--line)}
.ticket{background:var(--ink);color:var(--paper);padding:20px;position:relative}
.ticket:after{content:"";position:absolute;bottom:-1px;left:0;right:0;height:6px;background:radial-gradient(circle at 5px 6px,white 4px,transparent 4.5px) 0 0/12px 7px}
.ticket .money{font-size:26px}.ticket .line:last-child{padding-top:10px;border-top:1px dashed var(--line)}
section{padding:16px 20px;border-bottom:1px solid var(--line)}
section p{margin:7px 0}.profit{color:var(--teal);font-weight:650}.warn{color:var(--rust)}
#empty{padding:30px 12px;text-align:center}#filters[hidden],.layout[hidden],aside:empty{display:none}
@media(max-width:1090px){td,th{padding:10px 8px}main{padding:20px}.layout{grid-template-columns:minmax(0,1fr) 315px;gap:12px}}
@media(max-width:950px){.layout{grid-template-columns:1fr}aside{position:static;max-height:none;grid-row:1}section{padding:12px 16px}
aside:not(.opened){display:none}}
@media(max-width:680px){main{padding:16px}label{flex:1 1 43%}label:first-child{flex:1 1 100%}
h1{font-size:29px}td,th{padding:9px 8px}td:first-child{min-width:155px}
td:nth-child(3),th:nth-child(3){display:none}td:last-child,th:last-child{display:none}
td button{font-size:14px}.ticket{padding:15px}#ledger{margin:0}}
</style>
<main>
<nav><div><a href="/">← Monitor</a><a href="/inventory">Pickup stock</a></div><span id="time">Loading snapshot…</span></nav>
<header><div><h1>Sourcing board</h1><p id="estimate"></p></div><div id="ledger"></div></header>
<p id="note">Check the exact size, final cost and current bid before buying. Shelf signals do not reserve stock.</p>
<p id="bulk"></p><small id="fresh"></small>
<details id="reverse" hidden><summary>Reverse sourcing · last 24 hours</summary>
<div id="checks"></div></details>
<details id="review" hidden><summary>Wholesale and private listings for review</summary>
<p>Seller prices only. These offers are excluded from profit and pair counts until verified.</p>
<div id="leads"></div></details>
<div id="error" role="status"></div>
<form id="filters" hidden>
<label>Find a pair<input type="search" id="query" placeholder="Name, SKU, size or branch"></label>
<label>Stage<select id="stage"></select></label>
<label>Category<select id="tag"></select></label>
<label>Source<select id="shop"></select></label>
<label>Market<select id="venue"><option value="">All markets</option><option>StockX</option><option>Alias</option></select></label>
<button type="reset">Reset</button></form>
<div class="layout" hidden id="layout"><div>
<div class="scroll"><table><thead><tr><th>Pair / SKU</th><th>Size</th><th>Source</th><th>Max cost</th><th>Bid profit</th></tr></thead>
<tbody id="list"></tbody></table><p id="empty" hidden>No sizes match these filters. Try another stage or reset.</p></div>
<footer><button id="back">Previous</button><small id="range"></small><button id="next">Next</button></footer>
<small id="coverage"></small></div><aside id="detail" aria-label="Selected size" tabindex="-1"></aside></div>
</main><script>
const $=id=>document.getElementById(id);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const pairs=(count,description)=>count+' '+description+' '+(count===1?'pair':'pairs');
const money=(n,c='EUR')=>n==null?'—':(c==='USD'?'$':'€')+Number(n).toFixed(2);
const stamp=t=>t?new Date(t).toLocaleString('en-GB',{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'}):'Unknown time';
function link(url,title){try{let u=new URL(url);if(['https:','http:'].includes(u.protocol))
 return '<a rel="noopener noreferrer" target="_blank" href="'+esc(u.href)+'">'+esc(title)+' ↗</a>'}catch{}return esc(title)}
const stages={bid:'Bid matches',promotion:'Discount scenarios',ask:'Ask only',watch:'Over ceiling',target:'Find stock'};
let report,rows=[],page=0,key='',N=18;
const size=r=>[r.eu?'EU '+r.eu:'',r.us?'US '+r.us:''].filter(Boolean).map(esc).join(' · ');
function inspect(r){
 if(!r){$('detail').innerHTML='';return}
 let h='<div class="ticket"><div class="line"><code>'+esc(r.sku)+'</code><strong>'+size(r)+'</strong></div><h2>'+esc(r.name)+'</h2>'+
 '<div class="line"><span>Max landed for '+money(report.floor)+' net</span><strong class="money">'+money(r.max_cost)+'</strong></div></div>';
 h+='<section><h3>Market evidence</h3>';
 for(const m of r.markets)h+='<p>'+link(m.url,m.venue)+' · Bid '+money(m.bid,m.currency)+' · Max '+money(m.max_cost)+
 '<small>'+stamp(m.at)+' · '+esc(m.key)+'</small>'+
 (m.depth?'<small>Bid levels at '+stamp(m.depth_at)+' · '+m.depth.map(([price,n])=>money(price,m.currency)+' × '+n).join(' · ')+'</small>':'')+'</p>';
 h+='</section>';
 if(r.bulk)h+='<section><h3>Shared label scenario</h3><p>'+esc(r.bulk.shop)+' · Cost '+money(r.bulk.cost)+' · Net '+money(r.bulk.profit)+'</p><small>Requires all '+report.bulk.items.length+' eligible StockX sales in the same parcel.</small></section>';
 for(const o of r.offers){
 h+='<section><div class="line"><strong>'+link(o.url,o.shop)+'</strong><b>'+money(o.cost)+'</b></div><p>'+
 esc(o.location||'Online')+' · '+(o.quantity==null?'Count unknown':o.quantity+' reported')+(o.minimum>1?' · Minimum '+o.minimum:'')+'</p>';
 if(o.channel==='branch')h+='<small class="warn">Shelf signal only. Check availability and store price.</small>';
 if(o.live_bid_at)h+='<small>The live scanner verifies this bid. No separate sourcing alert.</small>';
 if(o.channel==='lot')h+='<small class="warn">Supplied lot. Verify authenticity, condition and all costs.</small>';
 if(o.promotion)h+='<small class="warn">Conditional · '+esc(o.promotion)+'</small>';
 if(o.expires)h+='<small class="warn">'+(Date.parse(o.expires)<=Date.now()?'Expired ':'Expires ')+stamp(o.expires)+'</small>';
 if(o.units.length){
 h+='<p class="profit">'+o.units.length+' × '+money(o.cost)+' → '+money(o.total)+' estimated profit</p>';
 o.units.forEach((unit,i)=>h+='<small>'+(i+1)+'. '+esc(unit.venue)+' '+money(unit.price,unit.currency)+' · Net '+money(unit.profit)+(unit.depth_at?' · Depth '+stamp(unit.depth_at):' · Top bid')+'</small>');
 }else if(o.cost>r.max_cost)h+='<p class="warn">'+money(o.cost-r.max_cost)+' above the buy ceiling</p>';
 for(const a of o.asks)h+='<p>Possible '+esc(a.venue)+' ask '+money(a.price,a.currency)+' · Net '+money(a.profit)+
 '<small>Alternative only · '+(a.sales_72h==null?'Sales unknown':a.sales_72h+' sales in 72h')+' · '+(a.days==null?'Timing unknown':'~'+a.days+' days')+'</small></p>';
 h+='<small>Observed '+stamp(o.observed_at)+'</small></section>';
 }
 if(r.references.length){
 h+='<section><h3>Other stock checks</h3>';
 for(const o of r.references)h+='<p>'+link(o.url,o.shop)+' · '+esc(o.status)+' · '+money(o.cost)+
 '<small>'+esc((o.locations||[]).join(', '))+' '+stamp(o.at)+'</small></p>';
 h+='</section>'}
 $('detail').innerHTML=h+'<section><small>'+esc(r.tags.join(' · '))+'</small></section>';
 $('detail').scrollTop=0;
}
function draw(){
 const view=rows.slice(page*N,(page+1)*N);
 if(!view.some(r=>r.key===key))key=view[0]?.key;
 $('list').innerHTML=view.map((r,i)=>{
 const o=r.offers[0],ref=r.references[0],active=r.key===key;
 return '<tr data-row="'+i+'" class="'+(active?'chosen':'')+'"><td><button aria-pressed="'+active+'">'+esc(r.name)+'</button><small><code>'+esc(r.sku)+'</code> · '+esc(r.change||stages[r.kind])+'</small></td>'+
 '<td>'+size(r).replace(' · ','<br>')+'</td><td>'+esc(o?.shop||ref?.shop||'—')+'<small>'+money(o?.cost??ref?.cost)+(o?'':ref?' · '+esc(ref.status):'')+'</small></td><td class="money">'+money(r.max_cost)+'</td>'+
 '<td class="money '+(o?.units.length?'profit':'')+'">'+money(o?.total||null)+'</td></tr>'}).join('');
 $('empty').hidden=!!rows.length;
 $('range').textContent=(rows.length?page*N+1:0)+'–'+(page*N+view.length)+' of '+rows.length+' sizes';
 $('back').disabled=page===0;$('next').disabled=(page+1)*N>=rows.length;
 inspect(view.find(r=>r.key===key));
}
function filter(){
 $('detail').classList.remove('opened');
 const q=$('query').value.toLowerCase().trim(),tag=$('tag').value,shop=$('shop').value,venue=$('venue').value,stage=$('stage').value;
 rows=report.rows.filter(r=>(!stage||stage===r.kind)&&(!tag||r.tags.includes(tag))&&(!venue||r.markets.some(m=>m.venue===venue))&&
 (!shop||[...r.offers,...r.references].some(o=>o.shop===shop))&&
 (!q||[r.name,r.sku,r.eu,r.us,...r.offers.map(o=>o.location)].join(' ').toLowerCase().includes(q)));
 page=0;draw();
}
function select(id,title,items){
 const old=$(id).value;$(id).replaceChildren(new Option(title,''));
 for(const [k,v] of items)$(id).add(new Option(v,k));
 $(id).value=old;if($(id).selectedIndex<0)$(id).selectedIndex=0;
}
const unique=items=>Array.from(new Set(items)).sort().map(x=>[x,x]);
async function load(){
 try{
 const res=await fetch('/api/sourcing',{cache:'no-store'});if(!res.ok)throw Error('Snapshot unavailable. Retry from the monitor.');
 const d=await res.json();
 if(!d.at)throw Error('Waiting for the first sourcing pass. Run the full scanner or use the sourcing command with --publish.');
 const stale=Date.now()-Date.parse(d.at)>Math.max(10,d.interval*2)*60000;
 $('error').textContent=stale?'Historical snapshot. The scanner has missed a refresh.':'';
 if(d.at===report?.at)return;
 report=d;$('time').textContent='Snapshot · '+stamp(d.at);
 $('reverse').hidden=!d.reverse?.length;
 $('checks').innerHTML=(d.reverse||[]).map(r=>'<section><strong>'+esc(r.sku)+'</strong> · '+stamp(r.at)+
 ' · '+(r.active?'Watching':'Closed')+'<p>'+r.sizes.map(s=>esc(s.label)+' · '+
 (s.ceiling != null?'Max landed '+money(s.ceiling):s.pending?'Awaiting fresh bid':'No live bid')+
 ' · '+s.reserved+' reserved · '+s.extra+' extra').join('<br>')+'</p><small>'+
 Object.entries(r.checked).map(([k,v])=>esc(k)+' '+esc(v)).join(' · ')+'</small></section>').join('');
 $('review').hidden=!d.leads?.length;
 $('leads').innerHTML=(d.leads||[]).map(r=>'<section><strong>'+link(r.url,r.source+' · '+(r.name||'')+' '+(r.sku||''))+
 '</strong>'+(r.price?' · '+esc(r.currency)+' '+Number(r.price).toFixed(2)+' per pair · Minimum '+Number(r.minimum):'')+
 '<p>'+Object.entries(r.sizes||{}).map(([s,n])=>esc(s)+' × '+Number(n)).join(' · ')+'</p><small>'+
 esc(r.verify)+' · '+stamp(r.at)+'</small></section>').join('');
 $('estimate').textContent=pairs(d.estimate.units,'potential')+' · '+money(d.estimate.profit)+' estimated profit on '+money(d.estimate.capital)+' cost';
 $('fresh').textContent=pairs(d.fresh_web.units,'web')+' had stock and bids checked within 5 minutes of this snapshot · '+money(d.fresh_web.profit)+' estimated profit';
 $('bulk').textContent=d.bulk?'If eligible, combine '+d.bulk.items.length+' StockX sales under one '+money(d.bulk.label)+' label. Potential savings '+money(d.bulk.savings)+' · '+pairs(d.bulk.additional,'extra')+' above the floor. Filter by Bulk scenario.':'';
 $('ledger').innerHTML='<strong>Tallinn · '+esc(d.today.date)+'</strong><br>'+d.today.sold+' sold · '+money(d.today.profit)+' realised on '+money(d.today.paid)+' spent';
 $('coverage').textContent=(d.counts.dual||0)+' dual-market sizes · '+(d.counts.StockX||0)+' StockX only · '+(d.counts.Alias||0)+' Alias only · '+(d.counts.pickup_checked||0)+' pickup products checked · '+(d.promotions.length?'Scenarios: '+d.promotions.join(', '):'No temporary discounts');
 for(const [name,status] of Object.entries(d.discovery||{})){
  $('coverage').textContent+=' · '+name+' '+(status?status.products+' products at '+stamp(status.at)+(status.partial?' (partial)':''):'pending')
 }
 $('filters').hidden=$('layout').hidden=false;
 select('stage','All stages',Object.entries(stages).map(([k,v])=>[k,v+' ('+(d.counts[k]||0)+')']));
 select('tag','All categories',unique(d.rows.flatMap(r=>r.tags)));
 select('shop','All sources',unique(d.rows.flatMap(r=>[...r.offers,...r.references].map(o=>o.shop))));
 filter()
 }catch(e){$('error').textContent=e.message;$('time').textContent='No current snapshot'}
}
$('filters').oninput=filter;$('filters').onsubmit=e=>e.preventDefault();
$('filters').onreset=()=>setTimeout(filter,0);
$('list').onclick=e=>{const tr=e.target.closest('tr');if(!tr)return;key=rows[page*N+Number(tr.dataset.row)].key;draw();
 if(matchMedia('(max-width:950px)').matches){$('detail').classList.add('opened');$('detail').focus()}else document.querySelector('.chosen button').focus({preventScroll:true})};
$('back').onclick=()=>{page--;draw()};$('next').onclick=()=>{page++;draw()};
load();setInterval(load,60000);
</script></html>'''
