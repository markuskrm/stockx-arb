"""Leads from Kust prices, and a form for a size the owner has seen in person."""
from .sportland_prices import TOP

PAGE = TOP.partition('<title>')[0] + r'''<title>Sportland leads</title>''' + \
    TOP.partition('</title>')[2].partition('</style>')[0] + r'''
select{font:inherit;border:1px solid #becdd5;border-radius:6px;padding:8px 13px;background:white}
.panel{background:white;border:1px solid #dce4ea;border-radius:9px;padding:16px 20px;margin:20px 0}
label{display:grid;gap:4px}form{align-items:end}form input{flex:none;width:170px}button:disabled{opacity:.5;cursor:default}
h2{font-size:20px;margin:0 0 4px}#check{margin-top:12px}#check[hidden]{display:none}#result{margin-top:14px}.loss{color:#a32929}.error{color:#a32929}
td.wrap{white-space:normal;min-width:220px;text-align:left}
</style><main><header><div><a href="/inventory">← Pickup inventory</a> · <a href="/sportland">Sportland prices</a></div>
<a rel="noreferrer" href="https://kust.ee/en/shop/sportland">Source · Kust</a></header>
<h1>Sportland leads</h1>
<p><b>Size not checked.</b> These products would pay at the price Kust reports, if Sportland still has the size.
Look it up on the product page or in the shop, then check it below before you buy.</p>
<div class="panel"><h2>Check a size you have seen</h2>
<p class="muted">Gives the current profit on StockX and GOAT. A GOAT check uses about one credit.</p>
<form id="find"><label>Style code<input id="code" required maxlength="40" placeholder="IM0634-105" autocomplete="off"></label>
<button>Find sizes</button></form>
<form id="check" hidden><label>Product<select id="product"></select></label><label>Size<select id="size"></select></label>
<label>Price you saw, €<input id="price" required type="number" min="1" max="5000" step="0.01" inputmode="decimal"></label>
<button id="go">Check profit</button></form><div id="result" role="status" aria-live="polite"></div></div>
<p id="note" class="muted">Loading leads…</p>
<section><table><thead><tr><th>Product</th><th>Kust price</th><th>Size</th><th>Last seen at Sportland</th><th>Bid</th>
<th>Profit</th><th>Pay at most</th><th></th></tr></thead><tbody id="rows"></tbody></table></section></main><script>
const $=id=>document.getElementById(id);
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const eur=v=>(v<0?'−€':'€')+Math.abs(Number(v)).toFixed(2);
const day=v=>new Date(v).toLocaleString(undefined,{day:'numeric',month:'short',hour:'2-digit',minute:'2-digit'});
const seen=s=>s.in_stock===null?'Unknown, '+day(s.observed_at):(s.in_stock?'In stock ':'Sold out ')+day(s.observed_at);
const money=(v,c)=>(c==='USD'?'$':'€')+Number(v).toFixed(2);
async function api(path,options){const r=await fetch(path,options);const d=await r.json().catch(()=>({}));
 if(!r.ok||d.error)throw new Error(d.error||'Request failed. Try again.');return d}
let products=[];
function sizes(){const p=products[$('product').value];$('size').innerHTML=p.sizes.map((s,i)=>
 `<option value="${i}">${esc(s.system)} ${esc(s.label)} · ${esc(seen(s))}</option>`).join('')}
async function find(price){$('result').textContent='';$('check').hidden=true;
 try{products=(await api('/api/sportland/sizes?code='+encodeURIComponent($('code').value))).products;
 if(!products.length)throw new Error('Sportland has not listed sizes for this code.');
 $('product').innerHTML=products.map((p,i)=>`<option value="${i}">${esc(p.name)}</option>`).join('');
 $('price').value=price??'';sizes();$('check').hidden=false}
 catch(e){$('result').innerHTML=`<span class="error">${esc(e.message)}</span>`}}
$('find').addEventListener('submit',e=>{e.preventDefault();find()});
$('product').addEventListener('change',sizes);
$('check').addEventListener('submit',async e=>{e.preventDefault();$('go').disabled=true;$('result').textContent='Checking both venues…';
 try{const p=products[$('product').value],s=p.sizes[$('size').value];
 const {id}=await api('/api/sportland/check',{method:'POST',headers:{'Content-Type':'application/json'},
  body:JSON.stringify({url:p.url,system:s.system,label:s.label,price:Number($('price').value)})});
 let d;for(let i=0;i<45;i++){await new Promise(r=>setTimeout(r,1500));d=await api('/api/sportland/check?id='+id);if(d.done)break}
 if(!d.done)throw new Error('No answer yet. The scanner may be restarting. Try again in a minute.');
 $('result').innerHTML=`<b>${esc(d.name)} · ${esc(d.size)} at ${eur(d.price)}</b><br>`+d.venues.map(v=>v.note?
  `${esc(v.venue)}: ${esc(v.note)}`:`${esc(v.venue)}: bid ${money(v.bid,v.currency)}, <strong class="${v.profit<0?'loss':''}">${eur(v.profit)} ${v.profit<0?'loss':'profit'}</strong>, pay at most ${eur(v.max_price)}`).join('<br>')}
 catch(err){$('result').innerHTML=`<span class="error">${esc(err.message)}</span>`}finally{$('go').disabled=false}});
$('rows').addEventListener('click',e=>{const b=e.target.closest('button');if(!b)return;$('code').value=b.dataset.code;
 find(b.dataset.price);$('code').scrollIntoView({block:'center'})});
async function load(){try{const d=await api('/api/sportland/leads');
 $('note').textContent=d.at?`Updated ${day(d.at)} · ${Number(d.linked||0).toLocaleString()} products with one clear title match · ${Number(d.matched||0).toLocaleString()} matched on StockX · ${Number(d.waiting||0).toLocaleString()} waiting for fresh bids`:'The first pass has not finished yet.';
 $('rows').innerHTML=d.leads.map(p=>p.sizes.map((s,i)=>`<tr><td>${i?'':`<a rel="noreferrer" target="_blank" href="${esc(p.url)}">${esc(p.name)}</a><small>${esc(p.code)} · ${esc(p.label)} · <a rel="noreferrer" target="_blank" href="${esc(p.kust)}">Kust</a></small>`}</td>
 <td>${i?'':eur(p.price)}</td><td>${esc(s.system)} ${esc(s.label)}</td><td>${esc(seen(s))}</td><td>${esc(s.venue)} ${money(s.bid,s.currency)}</td><td><strong>${eur(s.profit)}</strong></td>
 <td>${eur(s.max_price)}</td><td>${i?'':`<button type="button" data-code="${esc(p.code)}" data-price="${p.price}">Check</button>`}</td></tr>`).join('')).join('')
 ||'<tr><td colspan="8">No product pays at its Kust price right now.</td></tr>'}
 catch(e){$('note').innerHTML=`<span class="error">${esc(e.message)}</span>`}}
load();setInterval(load,60000);
</script></html>'''
