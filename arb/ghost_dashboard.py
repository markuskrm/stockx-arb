"""Read-only view of the atomic ghost worker report."""
PAGE = r"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Ghost inventory · KRM</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#f5f7f6;color:#192f30;font:14px/1.5 system-ui}
main{max-width:1540px;margin:auto;padding:26px 4vw}a{color:#056357;text-decoration:none}
a:hover{text-decoration:underline}header,nav,.tools{display:flex;align-items:center;gap:14px;flex-wrap:wrap}
header{justify-content:space-between}h1{font-size:30px;letter-spacing:-1px;margin:18px 0 2px}
h2{font-size:17px;margin:24px 0 10px}p,small,summary{color:#526a6a}p{margin:6px 0 16px}
strong{font-variant-numeric:tabular-nums}small{display:block;font-size:12px}
#numbers{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
article,.scroll{background:white;border:1px solid #d6e0de;border-radius:10px}
article{padding:14px 18px}article strong{display:block;font-size:26px}nav{margin:24px 0 12px;gap:5px}
button,input,select{font:inherit;border:1px solid #cad7d4;background:white;padding:8px 13px;border-radius:6px;color:inherit}
button,summary{cursor:pointer}button[aria-pressed=true]{background:#104941;color:white;border-color:#104941}
input{width:min(310px,100%)}.scroll{overflow:auto;max-height:65vh;margin:12px 0}
table{width:100%;text-align:left;border-collapse:collapse;font-variant-numeric:tabular-nums}
td,th{padding:10px 13px;vertical-align:top;min-width:94px;border-bottom:1px solid #e6eceb}
th{position:sticky;top:0;background:#e8efec;font-weight:600;white-space:nowrap;z-index:1}
td:first-child{min-width:150px}tr:hover{background:#f8fbfa}td:nth-child(2){min-width:155px}
.ok,.warn{font-weight:600;color:#057565}.warn{color:#aa430d}code{overflow-wrap:anywhere}
details{margin:14px 0}#fresh{font-size:13px}#error{background:#fff0d6;padding:10px}
</style><main><header><a href="/">← Scanner dashboard</a><span id="fresh"></span></header>
<h1>Ghost inventory</h1><p>Paper trading only · No purchases or marketplace changes · Rolling 14 days</p>
<div id="error" hidden></div><div id="numbers"></div><p id="assumptions"></p>
<nav id="tabs"></nav><div class="tools"><input type="search" id="search" placeholder="Search SKU, branch, venue or status" aria-label="Search">
<select id="shop" aria-label="Retailer"></select><span id="count"></span></div>
<div id="grid"></div><p id="note"></p>
<details open><summary>Pickup checks after a simulated match</summary><div id="checks"></div></details>
<details><summary>Coverage by retailer</summary><div id="coverage"></div></details>
<details><summary>How to read the estimates</summary>
<p>The score gives up to 30 points for freshness, 15 for price, 15 for backup locations, 20 for quantity and 20 for repeated stock and stable pricing. It is not a probability. A branch observation is never a reservation.</p>
<p>A new bid at or above the prior paper ask or a dated sale after the queue clears can trigger a match. Sales with unknown queue position are tracked separately. Repeated observations of the same sale count once. Missing sales or queue data stays unknown. Days are a rough estimate using the last 72 hours of observed trades at or above the ask.</p>
<p>Estimates use the retail price observed at each checkpoint. Only a profitable check at an original branch contributes to the total for that time. Never add checkpoints together. No amount on this page is realized profit.</p></details>
</main><script>
const $=id=>document.getElementById(id),esc=v=>String(v??'—').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';'),
money=v=>v==null?'—':'€'+Number(v).toFixed(2),price=(v,n)=>n==null?'—':(v=='Alias'?'$':'€')+n,
date=t=>t?new Date(t).toLocaleString('en-GB',{timeZone:'Europe/Tallinn',dateStyle:'short',timeStyle:'short'}):'—',
small=x=>'<small>'+esc(x)+'</small>',tag=(x,y)=>'<span class="'+(y?'ok':'warn')+'">'+esc(x)+'</span>',
table=(headers,rows)=>'<div class="scroll"><table><thead><tr>'+headers.map(h=>'<th>'+esc(h)+'</th>').join('')+
'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map(c=>'<td>'+c+'</td>').join('')+'</tr>').join('')+
'</tbody></table>'+(rows.length?'':'<p style="padding:0 16px">No observations in this view yet.</p>')+'</div>';
let tab='Paper asks',data;
for(const t of ['Paper asks','All candidates','Matches','Listing risk','Activity']){
 const b=document.createElement('button');b.textContent=t;b.onclick=()=>{tab=t;render()};$('tabs').appendChild(b)}
function pair(r){return '<strong>'+esc(r.sku||r.key)+'</strong>'+small([r.system,r.size].join(' '))+small(r.name||r.shop||'')}
function render(){
 if(!data)return;
 const s=data.shadow,filter=$('search').value.toLowerCase(),shop=$('shop').value;
 for(const b of $('tabs').children)b.setAttribute('aria-pressed',String(b.textContent===tab));
 let rows=[],head=[],note='';
 const pick=r=>(!shop||r.shop===shop||r.key?.startsWith(shop+':'))&&JSON.stringify(r).toLowerCase().includes(filter);
 if(tab==='Matches'){
 head=['Pair','Evidence','Paper ask','Matched · Tallinn','At check','30 min','60 min','180 min'];
 rows=s.hits.filter(pick).map(r=>[pair(r),esc(r.kind),esc(r.venue)+' '+price(r.venue,r.ask),date(r.at),
 ...[0,30,60,180].map(k=>{const c=r.checks[k];return c?esc(c.status)+small(money(c.net))+small(date(c.at)):'Pending'})]);
 note='Possible only means unknown queue position. These observations are excluded from simulated totals.';
 }else if(tab==='Listing risk'){
 head=['Pair','Venue','Actual ask','Net','Minimum','Review','Source'];
 rows=s.controls.filter(pick).map(r=>[pair(r),esc(r.venue),price(r.venue,r.ask),money(r.net),price(r.venue,r.minimum),
 tag(r.status,r.status==='Monitor'),esc(Object.keys(r.shops||{}).join(', '))]);
 note='Manual tracker entries and matched StockX variants. Verify the source before acting. No automatic delisting.';
 }else if(tab==='Activity'){
 head=['Tallinn time','Pair ID','Action','Venue','Ask','Reason'];
 rows=s.recent.filter(pick).map(r=>[date(r.at),esc(r.key),esc(r.action),esc(r.venue),esc(r.ask),esc(r.reason)]);
 note='Last 100 paper events. A pause removes the simulated ask.';
 }else{
 head=['Pair','Source','Status','Venue','Ask / min','Net','Score','Sales · 72h','Queue ahead','Checked · Tallinn'];
 rows=s.rows.filter(r=>(tab!=='Paper asks'||r.reason==='Paper ask')&&pick(r)).map(r=>{
 const q=r.quote,url=/^https:\/\//.test(r.url)?'<a href="'+esc(r.url)+'" target="_blank" rel="noopener noreferrer">'+esc(r.shop)+' ↗</a>':esc(r.shop);
 return [pair(r)+small(r.key),url+' · '+money(r.retail)+small(Object.entries(r.shops).map(([k,n])=>k+(n?' ×'+n:'')).join(', ')||r.stock),
 tag(r.reason,r.reason==='Paper ask'),esc(q.venue)+small(q.id),price(q.venue,q.ask)+small('Min '+price(q.venue,q.minimum)),
 money(q.net),'<span title="'+esc(r.factors.join(', '))+'">'+r.score+'/100</span>',
 (q.lower_bound?'≥':'')+esc(q.sales_72h)+small(q.daily==null?'Unknown':(q.lower_bound?'≥':'')+q.daily+' / day'),
 esc(q.ahead)+small(q.days==null?'Timing unknown':'~'+q.days+' days'),date(r.checked)+small('Market '+date(q.at))]});
 note='One paper ask per size across shops and venues. The score uses quantity, freshness, backup stores and repeated observations. Hover over the score for details.';
 }
 $('grid').innerHTML=table(head,rows);$('count').textContent=rows.length+(rows.length===1?' row':' rows');$('note').textContent=note;
}
async function refresh(){
 try{const response=await fetch('/api/ghost',{cache:'no-store'});if(!response.ok)throw Error('Refresh failed');
 const d=await response.json();if(!d.shadow?.summary)throw Error('Waiting for the first simulation pass.');
 data=d;const s=d.shadow,n=s.summary,c=s.config,old=Date.now()-Date.parse(d.at)>600000;
 $('error').hidden=!old;$('error').textContent='Historical snapshot. The last update is over 10 minutes old.';
 $('fresh').textContent='Updated '+date(d.at)+' Tallinn · StockX account '+s.account.status+' ('+s.account.records+')';
 $('numbers').innerHTML=[['Paper asks',n.open],['Simulated matches',n.matches],['Possible only',n.possible],['Net at 30 min',money(n.checkpoints['30'].net)]].map(([k,v])=>'<article>'+k+'<strong>'+esc(v)+'</strong></article>').join('');
 $('assumptions').textContent='Started '+date(s.start)+' · '+money(c.collection_eur)+' collection + '+money(c.risk_eur)+' risk per pair · Minimum score '+c.min_score+' · Net floor '+money(c.min_net_eur)+' (positive only)';
 const last=$('shop').value;$('shop').replaceChildren(new Option('All retailers',''));
 for(const k of Object.keys(d.coverage))$('shop').add(new Option(k,k));$('shop').value=last;
 $('checks').innerHTML=table(['Delay','Available','Backup only','Lost','Below floor','Unknown','Missed','Pending','Est. net'],Object.entries(n.checkpoints).map(([k,v])=>[k+' min',...['Available','Backup only','Lost','Below floor','Unknown','Missed','Pending'].map(t=>v.status[t]||0),money(v.net)]));
 $('coverage').innerHTML=table(['Retailer','Catalog','Market data','Sizes screened','At branch','Web only','Out','Unknown'],Object.entries(d.coverage).map(([k,v])=>[esc(k),v.catalog_products||0,v.products_with_market_data||0,v.exact_sizes_screened||0,...['available','web only','out','unknown'].map(t=>s.counts[k]?.[t]||0)]));
 render()}catch(e){$('error').hidden=false;$('error').textContent=e.message+' Previous data may be stale.'}}
$('search').oninput=render;$('shop').onchange=render;refresh();setInterval(refresh,60000);
</script></html>"""
