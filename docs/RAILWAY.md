# Railway deployment

The scanner and authenticated dashboard run in one Python 3.12 container. Railway mounts /data for SQLite, provider pacing files, rotating logs, imported configuration, credentials and the enable marker. One replica only; app sleep is disabled.

The container starts in awaiting_migration mode. /healthz only confirms container readiness; it does not claim that the scanner or upstream APIs have been audited. /api/runtime is authenticated and reports the actual scanner process state.

Required Railway variables: DASHBOARD_USERNAME, DASHBOARD_PASSWORD, ARB_DATA_DIR=/data, ARB_DB_PATH=/data/state.db, ARB_ENV_FILE=/data/.env, ARB_CONFIG_PATH=/data/config.yaml, PORT=8080. Retrieve the dashboard password from the service Variables tab.

## Cutover

1. Keep the VPS powered on. Run deploy/migrate-from-vps.ps1 from a local PowerShell terminal with working SSH access. Enter DASHBOARD_PASSWORD from the Railway service Variables tab when prompted. The script verifies the Railway target, stops the VPS scanner, creates a SQLite backup using the SQLite backup API, packages state.db, .env and config.yaml, downloads stockx-railway-migration.zip, uploads it over authenticated HTTPS and enables the Railway scanner. The ZIP contains secrets and must remain private.
2. Sign into the Railway /migration page and upload the ZIP. Import checks SQLite integrity, applies compatible schema migrations and preserves alert history and API accounting. Existing imported state cannot be overwritten through this endpoint.
3. Confirm that the VPS scanner is stopped and enable the Railway scanner. The enable marker persists across redeploys. Do not restart the VPS scanner while Railway is enabled.
4. Verify live retailer discovery and stock checks, StockX authentication and bids, Packet Alias region-2 bids, dashboard inventory and alert delivery. Inspect actual check timestamps and errors. A successful build and HTTP healthcheck alone do not establish live scanner health.
5. Shut down the VPS only after the live verification passes. Keep a private copy of the migration backup and enable Railway volume backups.

For rollback, stop the Railway deployment before restarting stockx-arb-scanner on the VPS. Changes made after cutover need a fresh state backup; do not silently replace the database with the old migration ZIP.

The Docker build runs the entire pytest suite. Local Windows sandbox networking can prevent asyncio socketpair initialization and loopback HTTP tests; those checks must execute in the Linux build environment.
