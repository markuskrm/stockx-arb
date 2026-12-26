"""Read the public Sportland pickup panel as a disposable, unprivileged browser."""
import asyncio
import json
import logging
import math
import os
import random
import re
import sys
import time
import urllib.robotparser
from urllib.parse import urlsplit

from .retailers.base import USER_AGENT
from .sportland_browser import HOST, URL, valid_row, confirmed_sku
from .sportland_catalog import PAGES, SITEMAP
from .stockx.client import _retry_after_seconds

log = logging.getLogger('pickup')
ROOT = 'https://' + HOST
ROBOTS = ROOT + '/robots.txt'
PANEL = '.StoreAvailabilityOverlay-Wrapper'

# Read only the rendered product grid, selected pickup size, price and store rows.
# Never consult browser storage, user accounts or private API responses.
READ_PANEL = r"""() => {
    const text = el => el?.innerText?.replace(/\s+/g,' ').trim();
    const single = (base,sel) => {
        const els=base.querySelectorAll(sel);
        if(els.length!==1) throw Error('Ambiguous pickup field');
        return els[0];
    };
    const money = el => {
        const label=el.getAttribute('aria-label')?.match(/^Product price:\s*(\d+(?:[.,]\d{1,2})?)\s*€$/);
        const current=el.querySelector('ins')||single(el,'data');
        const value=Number(text(current).replace(/\s|€/g,'').replace(',','.'));
        if(!label||value!==Number(label[1].replace(',','.'))||!(value>0))throw Error('Price mismatch');
        return value;
    };
    const panel=single(document,'.StoreAvailabilityOverlay-Wrapper');
    const product=single(document,'[aria-label="Põhilised toote detailid"]');
    const sku=text(single(panel,'.ProductDetails-ProductCode')).match(/^Tootekood:\s*#([A-Za-z0-9._-]+)$/)?.[1];
    const chosen=single(panel,'select[name="footwear_size"] option:checked');
    const size=chosen.textContent.trim();
    const price=money(single(panel,'.StoreAvailabilityOverlay-Price'));
    if(price!==money(single(product,'.ProductActions-Price')))throw Error('Price changed');
    const grid=[],unavailable=[];
    for (const a of product.querySelectorAll('a.ProductAttributeValue[href*="footwear_size="]')) {
        const url=new URL(a.href);
        if(url.origin!==location.origin||url.pathname!==location.pathname)throw Error('Wrong product');
        const label=text(single(a,'.ProductAttributeValue-StringText'));
        const disabled=a.classList.contains('ProductAttributeValue_isNotAvailable');
        if(!disabled && a.getAttribute('aria-hidden')==='true')throw Error('Unknown size');
        (disabled?unavailable:grid).push(label);
        if(label===size && (!a.querySelector('.ProductAttributeValue-String_isSelected')||
            url.searchParams.get('footwear_size')!==chosen.value))throw Error('Size changed');
    }
    const offered=Array.from(panel.querySelectorAll('select[name="footwear_size"] option'),
                             e=>e.textContent.trim());
    if(!grid.includes(size)||grid.length!==offered.length||!grid.every(s=>offered.includes(s)))
        throw Error('Inconsistent sizes');
    const shops=[];
    for(const row of panel.querySelectorAll('.Table-StoreData')){
        if(!row.querySelector('.Table-Availability_isAvailable')) continue;
        if(text(single(row,'.Table-Size_isBold')).replace(/,$/,'')!==size)throw Error('Pending branch');
        shops.push(text(single(row,'.Table-LocationName')));
    }
    const regular = sel => {
        const was=document.querySelector(sel+' del');
        return was ? Number(text(was).replace(/\s|€/g,'').replace(',','.')) : null;
    };
    const old=regular('.StoreAvailabilityOverlay-Price');
    const name=text(panel.querySelector('.ProductDetails-Name')) || text(product.querySelector('h1'));
    return {sku,size,price,grid,unavailable,shops,name,
            regular:old>price && old===regular('.ProductActions-Price') ? old : null};
}"""


async def panel(page, size=None):
    root = page.locator(PANEL)
    if size is not None:
        await root.locator('.Field-SelectWrapper').click(timeout=3000)
        await root.get_by_role('menuitem', name=size, exact=True).click(timeout=3000)
    await root.locator('.Table-Availability_isAvailable').first.wait_for(state='attached', timeout=4500)
    deadline = time.monotonic() + 4
    while True:
        try:
            data = await page.evaluate(READ_PANEL)
            if data['shops'] and (not size or data['size'] == size):
                return data
        except Exception:
            if page.is_closed():
                raise
        if time.monotonic() >= deadline:
            raise ValueError('Unverified pickup selection')
        await asyncio.sleep(.2)


async def capture(page, target, at):
    path = urlsplit(page.url)
    if path.scheme != 'https' or path.netloc != HOST or ROOT+path.path != target['url']:
        raise ValueError('Unexpected listing')
    primary = page.locator('[aria-label="Põhilised toote detailid"]')
    await primary.get_by_text('Vaata saadavust', exact=True).click(timeout=10000)
    first = await panel(page)
    grid = first['grid']
    if not confirmed_sku(first['sku'],target) or not 1 <= len(grid) <= 40:
        raise ValueError('Listing changed')
    prices, branches, regular = {}, {}, first.get('regular')
    for size in grid:
        choice = first if size == first['size'] else await panel(page, size)
        if (choice['sku'] != first['sku'] or choice['grid'] != grid
                or choice['unavailable'] != first['unavailable']
                or page.url.split('?')[0] != target['url']):
            raise ValueError('Pickup grid changed')
        prices[size], branches[size] = choice['price'], choice['shops']
        if choice.get('regular') != regular:
            regular = None
    row = dict(target, sku=first['sku'], name=first.get('name'),regular=regular,
               at=at, prices=prices, grid=grid, unavailable=first['unavailable'],
               branches=branches)
    if not valid_row(row, target):
        raise ValueError('Incomplete pickup data')
    return row


def allowed(rules, url):
    # RobotFileParser does not implement Magento's wildcard query exclusions.
    u = urlsplit(url)
    return (u.scheme == 'https' and u.netloc == HOST and rules.can_fetch(USER_AGENT, url)
            and not (u.path.startswith('/product/') and u.query))


async def pace(delay):
    await asyncio.sleep(delay + random.uniform(.2, 1.8))


def parse_map(xml):
    return [dict(url=url) for url in dict.fromkeys(re.findall(
        r'<loc>\s*(https://sportland\.ee/product/[a-z0-9_-]{3,160})\s*</loc>',xml))][:50000]


async def discover(page,url):
    """Only public links and prices. A category tile can never trigger an alert."""
    resp=await page.goto(url,wait_until='domcontentloaded',timeout=20000)
    if not resp or resp.status!=200 or page.url!=url:
        return []
    if url==SITEMAP:
        return parse_map((await resp.body()).decode('utf-8','replace'))
    await page.locator('a[href*="/product/"]').first.wait_for(state='attached',timeout=9000)
    return await page.evaluate(r"""() => {
        const urls = new Map();
        for (const a of document.querySelectorAll('a[href*="/product/"]')) {
            const u=new URL(a.href);
            if(u.origin!==location.origin||!/^\/product\/[a-z0-9_-]{3,160}$/.test(u.pathname))continue;
            const url=u.origin+u.pathname;
            const card=a.closest('li,article,.ProductCard')||a;
            const label=card.querySelector('[aria-label^="Product price:"]')?.getAttribute('aria-label');
            const amount=label?.match(/^Product price:\s*(\d+(?:[.,]\d{1,2})?)\s*€$/);
            const price=amount?Number(amount[1].replace(',','.')):null;
            if(!urls.has(url)||price)urls.set(url,{url,price,footwear:/jalats|jalanõu|tossud|saapad/i.test(card.innerText)});
        }
        return Array.from(urls.values()).slice(0,250);
    }""")


async def check_page(page, job):
    result = dict(id=job['id'], rows=[], missing=[])
    rules = urllib.robotparser.RobotFileParser()
    permitted = {ROBOTS}
    def observe(resp):
        if (urlsplit(resp.url).hostname == HOST and resp.status in (401, 403, 429)
                and resp.request.resource_type in ('document','xhr','fetch')):
            retry = _retry_after_seconds(resp.headers.get('retry-after')) or 0
            result.update(status=resp.status, pause=max(result.get('pause', 3600),
                          math.ceil(retry) if math.isfinite(retry) else 3600))
            log.warning('Sportland HTTP %d on %s. Paused for %ds.',resp.status,
                        'robots.txt' if resp.url == ROBOTS else resp.request.resource_type,
                        result['pause'])
    async def route(req_route):
        req = req_route.request
        if (result.get('pause') or (req.is_navigation_request() and req.url not in permitted)
                or (req.url != ROBOTS and not allowed(rules, req.url))):
            return await req_route.abort()
        await req_route.fallback()
    page.on('response', observe)
    await page.route('**/*', route)
    try:
        response = await page.goto(ROBOTS, wait_until='domcontentloaded', timeout=18000)
    except Exception:
        result.setdefault('pause', 180)
        return result
    if result.get('pause'):
        return result
    if (not response or response.status != 200 or page.url != ROBOTS
            or 'text/plain' not in response.headers.get('content-type','')):
        log.warning('Browser did not receive a valid plain-text robots policy')
        return dict(result, pause=3600)
    body = await page.locator('body').inner_text(timeout=3000)
    if not re.search(r'(?im)^\s*user-agent:\s*\*', body):
        log.warning('Missing public robots policy')
        return dict(result, pause=3600)
    rules.parse(body.splitlines())
    delay = max(job['delay'], rules.crawl_delay(USER_AGENT) or 0, 15)
    listing = job.get('page')
    if listing in PAGES and not allowed(rules,listing):
        result['hints'] = []
    elif listing in PAGES and time.time()+delay+35<job['expires']:
        await pace(delay)
        if not result.get('pause'):
            permitted = {listing}
            try:
                result['hints'] = await discover(page,listing)
                if not job['items'] and result['hints'] and listing != SITEMAP:
                    result['answered'] = True
            except Exception:
                result['hints'] = []
            log.info('Catalog %s: %d public links',urlsplit(listing).path,len(result['hints']))
    for target in job['items']:
        url = target['url']
        if not URL.fullmatch(url) or not allowed(rules,url):
            return dict(result, pause=3600)
        if time.time()+delay+35 > job['expires'] or result.get('pause'):
            break
        await pace(delay)
        if result.get('pause') or time.time()+25 > job['expires']:
            break
        permitted = {url}
        try:
            at = time.time()
            resp = await page.goto(url, wait_until='domcontentloaded', timeout=20000)
            if result.get('pause'):
                break
            if not resp or resp.status not in (200, 404, 410):
                result.update(pause=180)
                break
            # A normal page, even one without this product, means we are welcome.
            result['answered'] = 'challenge' not in resp.headers.get('cf-mitigated','')
            if resp.status in (404,410) or await page.get_by_text('Lehekülge ei leitud', exact=True).count():
                result['missing'].append(url)
                continue
            if 'challenge' in resp.headers.get('cf-mitigated',''):
                result.update(pause=3600)
                break
            row = await asyncio.wait_for(capture(page,target,at),
                                         timeout=min(42,max(1,job['expires']-time.time()-16)))
            result['rows'].append(row)
            log.info('%s confirmed %d pickup sizes', row['sku'], len(row['grid']))
        except Exception as exc:
            if result.get('pause'):
                break
            reason = str(exc) if isinstance(exc,ValueError) else type(exc).__name__
            log.warning('%s unverified (%s)',target['sku'],reason[:80])
            result['missing'].append(url)
    return result


async def open_browser(driver):
    # The local regression suite can use the installed Chrome. Production
    # always runs Firefox as a separate user with a temporary home.
    if sys.platform == 'win32':
        browser = await driver.chromium.launch(channel='chrome',headless=True,chromium_sandbox=True)
    else:
        browser = await driver.firefox.launch(headless=True)
    tab = await browser.new_page()
    ua = await tab.evaluate('navigator.userAgent')
    await tab.close()
    ctx = await browser.new_context(user_agent=ua+' '+USER_AGENT, service_workers='block',
                                    accept_downloads=False, viewport={'width':1280,'height':900})
    return browser, await ctx.new_page()


async def run_job(job):
    from playwright.async_api import async_playwright
    async with async_playwright() as driver:
        browser, page = await open_browser(driver)
        try:
            if job == {'probe': True}:
                await page.context.set_offline(True)
                await page.set_content('<article>Pickup</article>')
                return dict(ready=await page.locator('article').inner_text() == 'Pickup',
                            version=browser.version)
            return await check_page(page, job)
        finally:
            await browser.close()


if __name__ == '__main__':
    if sys.platform != 'linux' or os.getuid() == 0:
        raise SystemExit('Hosted browser requires a dedicated non-root account')
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    payload = json.loads(sys.stdin.buffer.read(32768))
    print(json.dumps(asyncio.run(run_job(payload))))
