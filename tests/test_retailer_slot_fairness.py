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
