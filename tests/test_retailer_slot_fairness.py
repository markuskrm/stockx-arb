"""A host's polite delay must not monopolize the global HTTP slot."""
import asyncio
import time
import urllib.robotparser

import httpx

from arb.retailers import base


def test_waiting_host_releases_global_slot_for_ready_host(monkeypatch):
    async def run():
        monkeypatch.setattr(base, '_REQUEST_SLOT', asyncio.Semaphore(1))
        monkeypatch.setattr(base, '_HOST_STATE', {})
        arrivals = []
        def response(request):
            arrivals.append(request.url.host)
            return httpx.Response(200, text='ok')
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(['User-agent: *', 'Allow: /'])
        cold, ready = base.PoliteFetcher(.1), base.PoliteFetcher(0)
        for f in (cold, ready):
            await f._http.aclose()
            f._http = httpx.AsyncClient(transport=httpx.MockTransport(response))
        cold._robots['waiting.test'] = rp
        ready._robots['ready.test'] = rp
        base._HOST_STATE['waiting.test'] = {'last': time.time(), 'delay': .15}
        try:
            results = await asyncio.gather(cold.get('https://waiting.test/p'), ready.get('https://ready.test/p'))
            assert results == ['ok', 'ok']
            assert arrivals == ['ready.test', 'waiting.test']
        finally:
            await cold.close(); await ready.close()
    asyncio.run(run())


def test_independent_hosts_overlap_but_actual_http_stays_bounded(monkeypatch):
    async def run():
        monkeypatch.setattr(base, '_REQUEST_SLOT', asyncio.Semaphore(base.MAX_CONCURRENT_REQUESTS))
        monkeypatch.setattr(base, '_HOST_STATE', {})
        active, peak = 0, 0
        async def response(request):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(.02)
                return httpx.Response(200, text='ok')
            finally:
                active -= 1
        rp = urllib.robotparser.RobotFileParser()
        rp.parse(['User-agent: *', 'Allow: /'])
        fetchers = [base.PoliteFetcher(0) for _ in range(3)]
        try:
            for i, f in enumerate(fetchers):
                await f._http.aclose()
                f._http = httpx.AsyncClient(transport=httpx.MockTransport(response))
                f._robots[f'overlap{i}.test'] = rp
            assert await asyncio.gather(*(f.get(f'https://overlap{i}.test/p')
                                         for i, f in enumerate(fetchers))) == ['ok'] * 3
            assert peak == 2
        finally:
            for f in fetchers:
                await f.close()
    asyncio.run(run())
