import test from "node:test";
import assert from "node:assert/strict";
import {evaluateHealth, checkOnce} from "../deploy/railway-monitor.mjs";
const now = Date.parse("2026-11-27T20:00:00Z");
const healthy = {runtime:{database_imported:true,scanner_running:true},
  automatic_backups:true,independent_storage:true,volume_free_bytes:1e9,
  last_backup:{storage_verified:true,finished_at:"2026-11-27T19:00:00Z"},
  verified_stock:[{retailer:"ballzy",last_success_at:"2026-11-27T19:50:00Z"}]};
const stats = {retailers:[{name:"ballzy",enabled:true,last_status:"success",last_scan_age_s:100},
  {name:"reede",enabled:false,last_status:"blocked"}]};
test("paused retailer is excluded and successful stock is used", () => {
  assert.deepEqual(evaluateHealth(healthy, stats, now), []);
  assert.ok(evaluateHealth({...healthy, verified_stock:[]}, stats, now).includes("retailer:ballzy:stock_stale"));
});
test("first baseline and unchanged failures never spam", async () => {
  let state=null;const sent=[];
  const deps={now:()=>now,loadState:async()=>state,saveState:async s=>{state=s;},
    read:async()=>{throw new Error("private-error");},notify:async s=>{sent.push(s);}};
  await checkOnce(deps);await checkOnce(deps);
  assert.equal(sent.length,0);
  assert.equal(JSON.stringify(state).includes("private-error"),false);
  deps.read=async p=>p.endsWith("health")?healthy:stats;
  await checkOnce(deps);await checkOnce(deps);
  assert.equal(sent.length,1);
});
test("real loss of scanner raises one new alert", async () => {
  let state={signature:"[]"};const sent=[];
  const deps={now:()=>now,loadState:async()=>state,saveState:async s=>{state=s;},
    read:async p=>p.endsWith("health")?{...healthy,runtime:{}}:stats,
    notify:async s=>{sent.push(s);}};
  await checkOnce(deps);await checkOnce(deps);
  assert.equal(sent.length,1);
  assert.ok(sent[0].includes("scanner_not_running"));
});


test("new backup failure and stuck catalog are visible before stale deadlines", () => {
  const failed={...healthy,last_backup_failure:"2026-11-27T19:30:00Z"};
  const stuck={...stats,retailers:[{...stats.retailers[0],scanning:true,scanning_for_s:8000}]};
  assert.deepEqual(evaluateHealth(failed,stuck,now),["recovery_backup_failed","retailer:ballzy:catalog_stuck"]);
});
test("provider staleness respects budget and explicit Alias provider pause", () => {
  const stale={...stats,market:{fresh:0},api:{budget:100,used_24h:50},
    goat:{enabled:true,last_success_at:"2026-11-27T10:00:00Z",usage:{}}};
  assert.deepEqual(evaluateHealth(healthy,stale,now),["packet_alias_live_checks_stale","stockx_market_quotes_stale"]);
  stale.api.used_24h=99;
  stale.goat.usage.provider_pause_until="2026-11-27T21:00:00Z";
  assert.deepEqual(evaluateHealth(healthy,stale,now),[]);
});
