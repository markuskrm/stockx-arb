// Independent read-only scanner/backup monitor. No trading or admin operations.
export function evaluateHealth(health, stats, now = Date.now()) {
  const issues = [];
  const age = value => value ? (now - Date.parse(value)) / 1000 : Infinity;
  if (!health.runtime?.database_imported || !health.runtime?.scanner_running) issues.push("scanner_not_running");
  if (!health.automatic_backups || !health.independent_storage) issues.push("backup_not_configured");
  if (!health.last_backup?.storage_verified || age(health.last_backup?.finished_at) > 30 * 3600)
    issues.push("recovery_backup_missing_or_stale");
  if (health.volume_free_bytes < 500 * 1024 * 1024) issues.push("volume_space_critical");
  if (health.last_backup_failure && (!health.last_backup?.finished_at ||
      Date.parse(health.last_backup_failure) > Date.parse(health.last_backup.finished_at)))
    issues.push("recovery_backup_failed");
  const apiHasHeadroom = !stats.api?.budget || stats.api.used_24h < stats.api.budget * 0.95;
  if (stats.market && stats.market.fresh === 0 && apiHasHeadroom)
    issues.push("stockx_market_quotes_stale");
  const aliasPaused = stats.goat?.usage?.provider_pause_until &&
    Date.parse(stats.goat.usage.provider_pause_until) > now;
  if (stats.goat?.enabled && !aliasPaused && age(stats.goat.last_success_at) > 6 * 3600)
    issues.push("packet_alias_live_checks_stale");
  for (const retailer of (stats.retailers || []).filter(r => r.enabled)) {
    const prefix = "retailer:" + retailer.name;
    if (["blocked", "failed", "partial", "empty"].includes(retailer.last_status))
      issues.push(prefix + ":" + retailer.last_status);
    const latest = (health.verified_stock || []).find(r => r.retailer === retailer.name);
    if (age(latest?.last_success_at) > 2 * 3600) issues.push(prefix + ":stock_stale");
    if (retailer.scanning && retailer.scanning_for_s > 2 * 3600)
      issues.push(prefix + ":catalog_stuck");
    if (!retailer.scanning && retailer.last_scan_age_s > 2 * 3600) issues.push(prefix + ":catalog_stale");
  }
  return issues.sort();
}

export async function checkOnce(deps) {
  const previous = await deps.loadState();
  const now = deps.now();
  let issues;
  try {
    const [health, stats] = await Promise.all([deps.read("/api/ops/health"), deps.read("/api/stats")]);
    issues = evaluateHealth(health, stats, now);
  } catch (_) {
    issues = ["dashboard_unreachable_or_unauthorized"];
  }
  const signature = JSON.stringify(issues);
  const changed = previous && previous.signature !== signature;
  // Persist intent before sending, avoiding duplicate webhook delivery on replay.
  const state = {signature, issues, checked_at: new Date(now).toISOString(),
                 last_notification_at: previous?.last_notification_at || null,
                 test_sent_at: previous?.test_sent_at || null};
  if (changed) state.last_notification_at = state.checked_at;
  await deps.saveState(state);
  if (changed) {
    const content = issues.length
      ? "stockx-arb Railway kontroll: " + issues.join(", ") + ". Kontrolli dashboard'i."
      : "stockx-arb Railway kontroll: varasemad monitooringu probleemid on lahenenud.";
    await deps.notify(content);
  }
  // First observation establishes the baseline; known unchanged failures are not resent.
  return state;
}

async function main() {
  const env = Bun.env;
  const required = ["MONITOR_TOKEN", "MONITOR_BASE_URL", "DISCORD_WEBHOOK_URL",
                    "S3_ENDPOINT", "S3_BUCKET", "S3_REGION", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"];
  if (required.some(key => !env[key])) {
    console.log("MONITOR_NOT_CONFIGURED");
    return;
  }
  const {S3Client} = await import("bun");
  const baseEndpoint = new URL(env.S3_ENDPOINT);
  baseEndpoint.hostname = env.S3_BUCKET + "." + baseEndpoint.hostname;
  const s3 = new S3Client({endpoint: baseEndpoint.toString(), region: env.S3_REGION,
    accessKeyId: env.S3_ACCESS_KEY_ID, secretAccessKey: env.S3_SECRET_ACCESS_KEY,
    virtualHostedStyle: true});
  const file = s3.file("monitor-state.json");
  const result = await checkOnce({
    now: () => Date.now(),
    loadState: async () => await file.exists() ? await file.json() : null,
    saveState: async state => { await file.write(JSON.stringify(state), {type:"application/json"}); },
    read: async path => {
      const response = await fetch(env.MONITOR_BASE_URL + path, {
        headers:{Authorization:"Bearer " + env.MONITOR_TOKEN},
        signal:AbortSignal.timeout(45000)});
      if (!response.ok) throw new Error("Dashboard request failed");
      return await response.json();
    },
    notify: async content => {
      const response = await fetch(env.DISCORD_WEBHOOK_URL, {method:"POST",
        headers:{"Content-Type":"application/json"},
        body:JSON.stringify({content,allowed_mentions:{parse:[]}}),
        signal:AbortSignal.timeout(30000)});
      if (!response.ok) throw new Error("Monitor notification failed");
    }
  });
  if (env.MONITOR_SEND_TEST === "1" && !result.test_sent_at) {
    result.test_sent_at = new Date().toISOString();
    await file.write(JSON.stringify(result), {type:"application/json"});
    const testResponse = await fetch(env.DISCORD_WEBHOOK_URL, {method:"POST",
      headers:{"Content-Type":"application/json"},
      body:JSON.stringify({content:"TEST: stockx-arb soltumatu Railway monitori teavituse kontroll.",allowed_mentions:{parse:[]}}),
      signal:AbortSignal.timeout(30000)});
    if (!testResponse.ok) throw new Error("Monitor test notification failed");
    console.log("MONITOR_TEST_ACCEPTED");
  }
  console.log("SCANNER_MONITOR " + JSON.stringify(result));
}
if (typeof Bun !== "undefined") {
  try { await main(); }
  catch (_) { console.error("MONITOR_EXECUTION_FAILED"); process.exitCode = 1; }
}

