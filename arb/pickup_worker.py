"""Windows companion for the Sportland Estonia pickup panel.

Run with python -m arb.pickup_worker --project ... --environment ... --service ...
Use a private, sandboxed browser. No saved profile, proxy or webhook access.
"""
import argparse
import asyncio
import base64
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import random
import re
import subprocess
import time
import urllib.robotparser
from urllib.parse import urlsplit
from uuid import UUID
import zlib

from .retailers.base import USER_AGENT
from .sportland_browser import HOST, URL, valid_row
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
    return {sku,size,price,grid,unavailable,shops};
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
    if first['sku'] != target['sku'] or not 1 <= len(grid) <= 40:
        raise ValueError('Listing changed')
    prices, branches = {}, {}
    for size in grid:
        choice = first if size == first['size'] else await panel(page, size)
        if (choice['sku'] != first['sku'] or choice['grid'] != grid
                or choice['unavailable'] != first['unavailable']
                or page.url.split('?')[0] != target['url']):
            raise ValueError('Pickup grid changed')
        prices[size], branches[size] = choice['price'], choice['shops']
    row = dict(target, at=at, prices=prices, grid=grid, unavailable=first['unavailable'],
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
            if resp.status in (404,410) or await page.get_by_text('Lehekülge ei leitud', exact=True).count():
                result['missing'].append(url)
                continue
            if 'challenge' in resp.headers.get('cf-mitigated',''):
                result.update(pause=3600)
                break
            row = await asyncio.wait_for(capture(page,target,at),
                                         timeout=min(42,max(1,job['expires']-time.time()-16)))
            result['rows'].append(row)
            log.info('%s confirmed %d pickup sizes', target['sku'], len(row['grid']))
        except Exception as exc:
            if result.get('pause'):
                break
            reason = str(exc) if isinstance(exc,ValueError) else type(exc).__name__
            log.warning('%s unverified (%s)',target['sku'],reason[:80])
            result['missing'].append(url)
    return result


async def open_browser(driver):
    # Retain Chrome's real version and automation identity, adding our contact.
    browser = await driver.chromium.launch(channel='chrome',headless=True,chromium_sandbox=True)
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
            return await check_page(page, job)
        finally:
            await browser.close()


def exchange(args, data=None):
    executable = Path(os.environ['APPDATA'])/'npm/node_modules/@railway/cli/bin/railway.exe'
    command = 'python -m arb.sportland_browser '
    if data is None:
        command += 'lease'
    else:
        payload = zlib.compress(json.dumps(data, ensure_ascii=False).encode())
        command += 'submit '+base64.urlsafe_b64encode(payload).decode()
    proc = subprocess.run([str(executable), 'ssh', '--project', str(args.project),
             '--environment', str(args.environment), '--service', str(args.service),command],
             stdin=subprocess.DEVNULL, capture_output=True, timeout=40,
             creationflags=subprocess.CREATE_NO_WINDOW)
    if proc.returncode or b'PICKUP_RESULT ' not in proc.stdout:
        raise RuntimeError('Scanner connection unavailable')
    return json.loads(proc.stdout.split(b'PICKUP_RESULT ')[-1].splitlines()[0])


def run(args, directory):
    pending = directory/'latest.json'
    deadline = directory/'pause.txt'
    if pending.exists():
        data = json.loads(pending.read_text(encoding='utf-8'))
        if data:
            log.info('Resuming delivery: %s',exchange(args,data))
            pending.write_text('{}', encoding='utf-8')
    if deadline.exists():
        remaining = math.ceil(float(deadline.read_text()) - time.time())
        if remaining > 600:
            return remaining-300
    job = exchange(args)
    if 'wait' in job:
        log.info('Scanner requested a pause of %ds',job['wait'])
        return job['wait']-300 if job['wait']>600 else job['wait']
    if deadline.exists() and float(deadline.read_text()) > time.time():
        return 180
    log.info('Starting %d pickup checks',len(job['items']))
    data = asyncio.run(run_job(job))
    if data.get('pause'):
        deadline.write_text(str(time.time()+data['pause']), encoding='ascii')
    temp = pending.with_suffix('.tmp')
    temp.write_text(json.dumps(data),encoding='utf-8')
    temp.replace(pending)
    reply = exchange(args,data)
    log.info('Scanner receipt: %s',reply)
    pending.write_text('{}',encoding='utf-8')
    return 90 if not data.get('pause') else max(60,data['pause']-300)


def main():
    parser = argparse.ArgumentParser()
    for field in ('project','environment','service'):
        parser.add_argument('--'+field,type=UUID,required=True)
    parser.add_argument('--once',action='store_true')
    args = parser.parse_args()
    directory = Path(os.environ['LOCALAPPDATA'])/'stockx-arb'/'sportland'
    directory.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',
                        handlers=[RotatingFileHandler(directory/'worker.log',maxBytes=500000,
                                  backupCount=2,encoding='utf-8')])
    while True:
        try:
            seconds = run(args,directory)
        except Exception as exc:
            log.error('Pickup cycle stopped (%s). No stock inferred.',type(exc).__name__)
            if args.once:
                raise
            seconds = 180
        if args.once:
            break
        time.sleep(max(5,seconds))


if __name__ == '__main__':
    main()
