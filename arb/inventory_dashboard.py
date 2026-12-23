"""A stock-first view with shop, size and observation provenance."""

PAGE = r'''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Pickup stock list</title><style>
:root{color-scheme:light;--ink:#24364b;--muted:#617182;--line:#dce4ea;--accent:#0c6a6b}
*{box-sizing:border-box}body{margin:0;background:#f3f6f8;color:var(--ink);font:15px/1.5 "Segoe UI",Arial,sans-serif}
main{max-width:1500px;margin:auto;padding:32px}h1{font-size:30px;letter-spacing:-.7px;margin:8px 0}
a{color:var(--accent)}header{display:flex;justify-content:space-between;align-items:center;gap:20px}
.muted,small{color:var(--muted)}.summary{display:flex;gap:16px;flex-wrap:wrap;margin:24px 0}
.shop{background:white;border:1px solid var(--line);padding:14px 20px;flex:1;min-width:220px}
.shop strong{display:block;font-size:24px}.controls{display:flex;gap:16px;align-items:end;flex-wrap:wrap;margin:24px 0 16px}
label{display:grid;gap:5px}input,select,button{font:inherit;border:1px solid #a8b8c5;background:white;border-radius:4px;padding:9px 12px}
input{min-width:290px}button{cursor:pointer}button:disabled{opacity:.45;cursor:default}
:focus-visible{outline:3px solid #2e8dba;outline-offset:3px}.scroll{overflow:auto;background:white;border:1px solid var(--line)}
table{width:100%;border-collapse:collapse}th{text-align:left;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.4px;background:#edf2f5}
td:nth-child(4){min-width:130px}td:nth-child(6),td:nth-child(7){min-width:160px}
td,th{padding:12px 15px;border-bottom:1px solid var(--line);vertical-align:top}td:first-child{min-width:260px}td.sizes{min-width:240px}
code{font:13px Consolas,monospace}.available{color:#187649}.unknown{color:#9a5d13}.out{color:#64717c}
.pager{display:flex;justify-content:space-between;gap:15px;margin:18px 0}.code-link{border:0;padding:3px 8px;margin:3px;background:#e3eeee;color:var(--accent)}
#error{color:#a32929;white-space:pre-wrap}#shared{margin:12px 0}#updated{font-size:13px}
@media(max-width:700px){main{padding:16px}header{display:block}.shop{min-width:140px}input{min-width:0;width:100%}.controls label:first-child{width:100%}}
</style><main><header><div><a href="/">← Monitor</a> · <a href="/sourcing">Sourcing board</a> · <a href="/sportland">Sportland prices</a> · <a href="/sportland/leads">Sportland leads</a><h1>Pickup stock list</h1>
<div class="muted">Sportland · Ballzy · Teamsport · Reede</div></div><div id="updated">Loading observations…</div></header>
<p class="muted">New products, stock changes and bids are checked separately. Check times show the age of each observation.</p>
<div id="summary" class="summary"></div>
<div id="packet" class="shop" role="status" aria-live="polite"></div>
<details id="funnel" class="shop" hidden><summary>Why listings do not become alerts</summary><p id="funnel-note" class="muted"></p>
<div class="scroll"><table><thead id="funnel-head"></thead><tbody id="funnel-rows"></tbody></table></div><ul id="funnel-items"></ul></details>
<form id="filters" class="controls"><label>Product or code<input id="search" type="search" placeholder="Name or product code"></label>
<label>Country<select id="country"><option value="EE">Estonia</option><option value="LV">Latvia</option><option value="LT">Lithuania</option><option value="FI">Finland</option><option value="">All pilot countries</option></select></label>
<label>Shop<select id="shop"><option value="">All shops</option><option value="sportland">Sportland</option><option value="ballzy">Ballzy</option>
<option value="teamsport">Teamsport</option><option value="reede">Reede</option></select></label><button type="submit">Search</button></form>
<div id="shared" class="muted"></div><div id="error" role="alert"></div>
<div class="scroll"><table><thead><tr><th>Product / code</th><th>Shop</th><th>Price</th><th>Stock</th><th>Sizes</th><th>Stock checked</th><th>Bids checked</th></tr></thead>
<tbody id="rows"></tbody></table></div>
<div class="pager"><button id="previous">Previous</button><span id="position"></span><button id="next">Next</button></div>
<p class="muted">A missing page or failed request does not prove a sellout. Stock and bids are confirmed again before a purchase alert.</p></main>
<script>
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const link=v=>{try{const u=new URL(v);return ['http:','https:'].includes(u.protocol)?esc(u.href):null}catch{return null}};
const stamp=v=>v?new Date(v).toLocaleString():'Not checked yet';
const shopName=v=>({sportland:'Sportland',ballzy:'Ballzy',teamsport:'Teamsport',reede:'Reede',rademar:'Rademar',overkill:'Overkill',sportland_lv:'Sportland Latvia',sportland_lt:'Sportland Lithuania',sportland_fi:'Sportland Finland',beamhill_fi:'Beamhill Finland',ballzy_lv:'Ballzy Latvia',ballzy_lt:'Ballzy Lithuania',ballzy_fi:'Ballzy Finland'}[v]||v);
function showFunnel(f){const box=document.getElementById('funnel');box.hidden=!f;if(!f)return;const names=Object.keys(f.shops);
 const rows=[['listed','Listed'],['retired','Retired'],['missing','Page missing'],['page_present','Page present'],['stock_fresh',`Stock confirmed in ${f.stock_minutes} min`],['in_stock','In stock'],
  ['matched','Matched to a market'],['stockx_bid','StockX bid on a stocked size'],['goat_bid','GOAT bid on a stocked size'],['near',`Within €${f.near_eur} of profit`],['profitable','Profitable (cached bid)'],['alerted','Alerted'],
  ['bid_checks_1h','Bid checks, last hour'],['missing_bid_checks_1h','Bid checks on missing pages']];
 document.getElementById('funnel-note').textContent='Updated '+stamp(f.at)+'. Cached bids up to 24 hours old. This is not a purchase signal.'+(f.goat_paused?' GOAT prices are unavailable. Check the Packet balance.':'');
 document.getElementById('funnel-head').innerHTML='<tr><th>Step</th>'+names.map(n=>`<th>${esc(shopName(n))}</th>`).join('')+'</tr>';
 document.getElementById('funnel-rows').innerHTML=rows.map(([k,l])=>`<tr><td>${esc(l)}</td>`+names.map(n=>`<td>${Number(f.shops[n][k]).toLocaleString()}</td>`).join('')+'</tr>').join('');
 document.getElementById('funnel-items').innerHTML=f.profitable.map(p=>{const href=link(p.url),name=esc(p.name)+' '+esc(p.code);
  return `<li>${href?`<a href="${href}" target="_blank" rel="noopener noreferrer">${name}</a>`:name} · ${esc(p.size||'one size')} · €${Number(p.price).toFixed(2)} · ${esc(p.venue)} €${Number(p.profit).toFixed(2)} profit · ${esc(p.reason)}</li>`}).join('')}
let offset=0,nextOffset=null,request=0;
async function refresh(){const current=++request;const query=new URLSearchParams({q:document.getElementById('search').value,
 retailer:document.getElementById('shop').value,country:document.getElementById('country').value,offset:String(offset),limit:'50'});
 try{const response=await fetch('/api/inventory?'+query);if(!response.ok)throw new Error('Stock list unavailable. Check the monitor and retry.');
 const d=await response.json();if(current!==request)return;document.getElementById('error').textContent='';
 showFunnel(d.funnel);
 const selectedShop=document.getElementById('shop').value;
 document.getElementById('shop').innerHTML='<option value="">All shops</option>'+(d.retailers||[]).map(s=>`<option value="${esc(s.id)}">${esc(s.label)}</option>`).join('');
 document.getElementById('shop').value=selectedShop;
 const u=d.packet||{},pilot=u.pilot||{},balance=u.remaining;
 const paused=u.provider_pause_until&&new Date(u.provider_pause_until)>new Date();
 document.getElementById('packet').textContent=(d.market_checks_enabled===false?'Inventory pilot · paid market checks disabled':d.goat_enabled===false?'GOAT paused':paused?'GOAT provider unavailable':pilot.phase==='pilot'?'GOAT pilot': 'GOAT monitoring')
 +` · ${Number(u.credits_24h||0).toLocaleString()} credits used in 24h`
 +(balance?` · ${Number(balance.credits).toLocaleString()} remaining (observed ${stamp(balance.observed_at)})`:' · balance not observed yet')
 +(pilot.phase==='pilot'?` · ${pilot.credits_used||0} / ${pilot.credit_limit} pilot credits · ${pilot.cohort_size} product codes`:'')
 +(u.operating?.mode==='daily_operating'?` · daily budget ${Number(u.operating.credits_used).toLocaleString()} / ${Number(u.operating.credits_per_24h).toLocaleString()} (rolling 24h, renews automatically) · catalog ${Number(u.operating.catalog_credits_used).toLocaleString()} / ${Number(u.operating.catalog_credits_per_24h).toLocaleString()}`:'')
 +(u.last_price_success_at?` · last ${d.execution_country||'EE'} market response ${stamp(u.last_price_success_at)}`:' · no live bid response recorded yet');
 const run=u.runway||{};if(run.out_of_credits)document.getElementById('packet').textContent+=' · OUT OF CREDITS, GOAT prices are not updating';
 else if(run.runs_out_at)document.getElementById('packet').textContent+=` · runs out about ${new Date(run.runs_out_at).toLocaleDateString()} at ${Number(run.per_day).toLocaleString()} credits a day`;
 document.getElementById('summary').innerHTML=d.summary.map(s=>`<div class="shop">${esc(shopName(s.retailer))}<strong>${s.in_stock.toLocaleString()} listed in stock</strong>
 <small>${s.products.toLocaleString()} product codes · ${s.stock_checked.toLocaleString()} with a stock-page check<br>
 ${s.initial_bid_checks_left.toLocaleString()} initial bid checks pending</small></div>`).join('');
 document.getElementById('rows').innerHTML=d.items.map(p=>{const href=link(p.url);return `<tr><td>${href?`<a href="${href}" target="_blank" rel="noopener noreferrer">${esc(p.name)}</a>`:esc(p.name)}<br><code>${esc(p.style_code||'No product code')}</code></td>
 <td>${esc(shopName(p.retailer))}</td><td>€${Number(p.price).toFixed(2)}</td><td class="${p.stock_error?'unknown':p.in_stock?'available':'out'}">${p.stock_error?'Check unavailable':p.in_stock?'Listed in stock':'Out of stock'}</td>
 <td class="sizes">${p.sizes.length?p.sizes.map(s=>`<span class="${s.in_stock===null?'unknown':s.in_stock?'available':'out'}">${esc(s.system)} ${esc(s.label)} ${s.in_stock===null?'?':s.in_stock?'✓':'×'}</span>`).join(' · '):'<span class="muted">Sizes not checked yet</span>'}</td>
 <td>${esc(stamp(p.stock_checked_at))}${p.stock_error?`<br><small>${esc(p.stock_error)}</small>`:''}</td>
 <td>${esc(stamp(p.bid_checked_at))}<br><small>${esc(p.goat_status.replaceAll('_',' '))}</small></td></tr>`}).join('')||'<tr><td colspan="7">No matching products. Try another shop or product code.</td></tr>';
 document.getElementById('shared').innerHTML='Codes found in multiple shops: '+d.overlaps.slice(0,10).map(p=>`<button class="code-link" data-code="${esc(p.product_key)}">${esc(p.product_key)} · ${p.shops} shops</button>`).join('');
 nextOffset=d.next_offset;document.getElementById('previous').disabled=offset===0;document.getElementById('next').disabled=nextOffset===null;
 document.getElementById('position').textContent=d.items.length?`${offset+1}–${offset+d.items.length}`:'0 products';
 document.getElementById('updated').textContent='View refreshed '+new Date().toLocaleTimeString();
 }catch(e){if(current===request)document.getElementById('error').textContent=e.message}}
document.getElementById('filters').addEventListener('submit',e=>{e.preventDefault();offset=0;refresh()});
document.getElementById('shop').addEventListener('change',()=>{offset=0;refresh()});
document.getElementById('country').addEventListener('change',()=>{offset=0;document.getElementById('shop').value='';refresh()});
document.getElementById('previous').addEventListener('click',()=>{offset=Math.max(0,offset-50);refresh()});
document.getElementById('next').addEventListener('click',()=>{if(nextOffset!==null){offset=nextOffset;refresh()}});
document.getElementById('shared').addEventListener('click',e=>{if(e.target.dataset.code){document.getElementById('search').value=e.target.dataset.code;offset=0;refresh()}});
refresh();setInterval(refresh,15000);
</script></html>'''
