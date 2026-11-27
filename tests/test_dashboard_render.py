"""Execute the shipped dashboard JS against data/error responses without a browser."""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from arb import fixtures
from arb.config import AppConfig
from arb.dashboard import PAGE, collect_stats
from arb.db import Database


def test_dashboard_escapes_data_and_recovers_from_errors(tmp_path):
    node = os.environ.get("NODE_BINARY") or shutil.which("node")
    if not node:
        pytest.skip("Node is required for the dashboard JS regression")
    cfg = AppConfig(db_path=str(tmp_path / "dashboard.db"))
    db = Database(cfg.db_file)
    fixtures.seed_catalog(db)
    p = fixtures.retail_products()[0]
    db.upsert_retail_product(p)
    db.close()
    stats = collect_stats(cfg)
    stats["opportunities"] = [{"title": '<img src=x onerror="alert(1)">',
        "key": "test", "url": "javascript:alert(1)", "size": "<script>",
        "retailer": "<script>", "last_alerted": "<img>"}]
    script = re.search(r"<script>(.*?)</script>", PAGE, re.S).group(1)
    script = script.replace("tick();setInterval(tick,10000);", "")
    harness = r'''
const vm = require('vm');
const assert = require('node:assert/strict');
const elements = {};
const ctx = {URL, document: {getElementById: id => elements[id] ??= {}},
  fetch: async () => ({ok:true, json:async()=>DATA})};
vm.createContext(ctx);
vm.runInContext(SCRIPT, ctx);
(async () => {
  await ctx.tick();
  assert(elements.app.innerHTML.includes('&lt;img'));
  assert(!elements.app.innerHTML.includes('<img'));
  assert(!elements.app.innerHTML.includes('<script>'));
  assert(!elements.app.innerHTML.includes('href="javascript:'));
  ctx.fetch=async()=>({ok:true,json:async()=>({error:'Missing DB <script>'})});
  await ctx.tick();
  assert(elements.app.innerHTML.includes('role="alert"'));
  assert(elements.app.innerHTML.includes('Missing DB &lt;script&gt;'));
  assert.equal(typeof elements.retry.onclick, 'function');
  ctx.fetch=async()=>({ok:true,json:async()=>DATA});
  await elements.retry.onclick();
  assert(elements.app.innerHTML.includes('Top opportunities'));
  ctx.fetch=async()=>{throw new Error('Network disconnected');};
  await ctx.tick();
  assert(elements.app.innerHTML.includes('Network disconnected'));
  ctx.fetch=async()=>({ok:false,status:503});
  await ctx.tick();
  assert(elements.app.innerHTML.includes('Server returned 503'));
})().catch(e=>{console.error(e);process.exitCode=1;});
'''
    js = tmp_path / "render.cjs"
    js.write_text("const DATA=" + json.dumps(stats) + ";\nconst SCRIPT="
                  + json.dumps(script) + ";\n" + harness, encoding="utf-8")
    result = subprocess.run([node, str(js)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
