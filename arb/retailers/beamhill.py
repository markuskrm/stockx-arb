"""Finnish Shopify source: explicit model number, declared sizes and stock."""
import html
import json
import math
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

from .base import RetailerScraper
from ..models import Product, RetailSize
from ..matching import normalize_style_code


class Evidence(HTMLParser):
    def __init__(self):
        super().__init__(); self.currencies=set(); self.models=[]; self.text=[]; self.model=None; self.hidden=0

    def handle_starttag(self, tag, attrs):
        a=dict(attrs)
        if tag in ('script', 'style'): self.hidden+=1
        if tag=='meta' and a.get('property')=='og:price:currency': self.currencies.add(a.get('content'))
        if tag=='p' and 'mechanic-model-number' in a.get('class','').split(): self.model=[]

    def handle_endtag(self, tag):
        if tag in ('script','style'): self.hidden=max(0,self.hidden-1)
        if tag=='p' and self.model is not None:
            self.models.append(''.join(self.model).strip()); self.model=None

    def handle_data(self, text):
        if self.model is not None: self.model.append(text)
        if not self.hidden: self.text.append(text)


class BeamhillScraper(RetailerScraper):
    name='beamhill_fi'
    base='https://beamhill.fi'

    async def scan(self):
        return [p async for p in self.iter_catalog()]

    async def iter_catalog(self):
        fresh=[]
        for category in self.cfg.categories:
            for page in range(1,self.cfg.max_pages+1):
                body=await self.fetcher.get(self.base+category+(f'?page={page}' if page>1 else ''))
                if not body: break
                handles=re.findall(r'/products/([a-z0-9-]{3,180})',body)
                new=[h for h in dict.fromkeys(handles) if h not in fresh]
                if not new: break
                fresh.extend(new)
        index=await self.fetcher.get(self.base+'/sitemap.xml') or ''
        maps=[html.unescape(u) for u in re.findall(r'<loc>([^<]*sitemap_products[^<]*)</loc>',index)]
        backlog=await self.cached_sitemap_slugs(maps,r'https://beamhill\.fi/products/([a-z0-9-]{3,180})$')
        rotation=self.rotation_slice([h for h in backlog if self.slug_wanted(h)],self.cfg.sitemap_slice_per_scan)
        for handle in dict.fromkeys(fresh+rotation):
            product=await self._fetch(handle)
            if product is not None: yield product

    async def enrich(self, product):
        parsed=urlsplit(product.url)
        if parsed.hostname!='beamhill.fi' or not re.fullmatch(r'/products/[a-z0-9-]{3,180}',parsed.path): return None
        return await self._fetch(parsed.path.rsplit('/',1)[-1])

    async def _fetch(self, handle):
        if not re.fullmatch(r'[a-z0-9-]{3,180}',handle): return None
        url=self.base+'/products/'+handle
        page=await self.fetcher.get(url)
        if not page:
            self.note_missing_page(url); return None
        body=await self.fetcher.get(url+'.js')
        try: return self.parse(handle,page,json.loads(body)) if body else None
        except (ValueError,TypeError,KeyError): return None

    def parse(self, handle, page, data):
        e=Evidence(); e.feed(page)
        if not isinstance(data,dict) or data.get('handle')!=handle or e.currencies!={'EUR'}: return None
        models=set(e.models)
        if len(models)!=1: return None
        tokens=next(iter(models)).split()
        if not tokens: return None
        code=tokens[0]
        if len(tokens)>1 and re.fullmatch(r'\d{3}',tokens[1]) and '-' not in code: code+='-'+tokens[1]
        code=code.upper().replace('_','-')
        canonical=normalize_style_code(code)
        if not canonical or not re.search('[A-Z]',canonical) or not re.search(r'\d',canonical): return None
        options=data.get('options')
        if not isinstance(options,list) or any(not isinstance(o,dict) for o in options): return None
        size_options=[o for o in options if isinstance(o,dict) and re.search(r'size|koko',o.get('name',''),re.I)]
        if len(size_options)!=1: return None
        option=size_options[0]; position=option.get('position')
        if not isinstance(position,int) or position<1: return None
        if any(len(o.get('values',[]))>1 for o in options if o is not option): return None  # separate colourways are different SKUs
        systems=set(re.findall(r'size chart is in\s+(?:(Men.s|Women.s)\s+)?(US|UK|EU) sizes', ' '.join(e.text),re.I))
        system=None
        if len(systems)==1:
            gender,system=next(iter(systems)); system=system.upper()
            if system=='US' and gender: system='USW' if gender.lower().startswith('women') else 'USM'
        sizes=[]; seen=set()
        for v in data.get('variants',[]):
            if not isinstance(v,dict): continue
            values=v.get('options',[])
            label=v.get('option'+str(position)) or (values[position-1] if len(values)>=position else None)
            if not isinstance(label,str): continue
            label=label.strip().replace(',','.')
            native='letter' if re.fullmatch(r'XXS|XS|S|M|L|XL|XXL|XXXL|OS|ONE SIZE',label,re.I) else system
            if native is None or label in seen: return None
            amount=v.get('price')
            if isinstance(amount,bool) or not isinstance(amount,(int,float)) or not math.isfinite(amount) or amount<=0: return None
            stock=v.get('available'); stock=stock if isinstance(stock,bool) else None
            us=('W' if native=='USW' else 'M' if native=='USM' else '')+label if native in ('US','USM','USW') else None
            barcode=str(v.get('barcode') or '')
            sizes.append(RetailSize(label=label,system=native,us_size=us,ean=barcode if re.fullmatch(r'\d{8,14}',barcode) else None,in_stock=stock,price=amount/100,currency='EUR'));seen.add(label)
        if not sizes or not any(s.in_stock is not None for s in sizes): return None
        if not any(s.in_stock is True for s in sizes) and any(s.in_stock is None for s in sizes): return None
        stocked=[s for s in sizes if s.in_stock is True] or sizes
        price=min(s.price for s in stocked)
        compare=data.get('compare_at_price'); regular=compare/100 if isinstance(compare,(int,float)) and not isinstance(compare,bool) and math.isfinite(compare) and compare>0 else None
        return Product(retailer=self.name,country_code='FI',name=data.get('title') or code,brand=data.get('vendor'),style_code=code,
            category='apparel' if all(s.system=='letter' for s in sizes) else 'sneakers',url=self.base+'/products/'+handle,
            price=price,currency='EUR',sizes=sizes,in_stock=any(s.in_stock is True for s in sizes),price_verified=True,
            size_stock_unverified=any(s.in_stock is None for s in sizes),on_sale=bool(regular and regular>price),list_price=regular)
