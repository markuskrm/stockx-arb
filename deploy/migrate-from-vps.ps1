param(
    [string]$Vps = 'debian@217.146.76.59',
    [string]$DashboardUrl = 'https://scanner-dashboard-production-717335a5.up.railway.app'
)
$ErrorActionPreference = 'Stop'
$OutputPath = Join-Path (Get-Location) 'stockx-railway-migration.zip'
if (-not $DashboardUrl.StartsWith('https://')) { throw 'HTTPS dashboard URL required.' }
$Password = Read-Host 'Railway DASHBOARD_PASSWORD (service Variables tab)' -AsSecureString
$Credential = [pscredential]::new('markus', $Password)
$Encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('markus:' + $Credential.GetNetworkCredential().Password))
$Headers = @{Authorization = 'Basic ' + $Encoded}
$Before = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime') -Headers $Headers -TimeoutSec 30
if ($Before.database_imported -or $Before.scanner_running -or $Before.mode -ne 'awaiting_migration') {
    throw 'Railway already has imported state or an enabled scanner. Existing data will not be replaced.'
}
Write-Host 'Stopping the VPS scanner before creating the final migration backup...'
& ssh $Vps 'sudo -n systemctl stop stockx-arb-scanner'
if ($LASTEXITCODE -ne 0) { throw 'Could not stop the VPS scanner. Nothing was copied.' }
$Exporter = @'
from contextlib import closing
from pathlib import Path
import os, pwd, sqlite3, tempfile, zipfile
root = Path('/opt/stockx-arb')
output = Path('/home/debian/stockx-railway-migration.zip')
os.umask(0o077)
for name in ('state.db', '.env', 'config.yaml'):
    if not (root / name).is_file():
        raise SystemExit('Missing required migration file: ' + name)
with tempfile.TemporaryDirectory(prefix='railway-export-', dir=str(root)) as directory:
    backup = Path(directory) / 'state.db'
    with closing(sqlite3.connect(root / 'state.db')) as source:
        with closing(sqlite3.connect(backup)) as target:
            source.backup(target)
            if target.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise SystemExit('Database integrity check failed')
    with zipfile.ZipFile(output, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.write(backup, 'state.db')
        archive.write(root / '.env', '.env')
        archive.write(root / 'config.yaml', 'config.yaml')
owner = pwd.getpwnam('debian')
os.chown(output, owner.pw_uid, owner.pw_gid)
os.chmod(output, 0o600)
print('Private migration backup ready; VPS scanner is stopped.')
'@
$Exporter | & ssh $Vps 'sudo -n /opt/stockx-arb/.venv/bin/python -'
if ($LASTEXITCODE -ne 0) { throw 'Backup failed. Restart the VPS scanner with: ssh debian@217.146.76.59 sudo systemctl start stockx-arb-scanner' }
& scp ($Vps + ':/home/debian/stockx-railway-migration.zip') $OutputPath
if ($LASTEXITCODE -ne 0) { throw 'Backup exists on the VPS, but download failed. Retry scp before shutting down the VPS.' }
Write-Host ('Saved: ' + $OutputPath)
Write-Host 'Uploading the private migration backup to Railway...'
$Imported = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime/import') -Method Post -Headers $Headers -InFile $OutputPath -ContentType 'application/octet-stream' -TimeoutSec 600
if (-not $Imported.imported) { throw 'Railway did not confirm the database import. Keep the VPS powered on.' }
$Headers['X-VPS-Scanner-Stopped'] = 'yes'
$Enabled = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime/enable') -Method Post -Headers $Headers -TimeoutSec 30
if (-not $Enabled.enabled) { throw 'Railway did not confirm scanner enablement. Keep the VPS powered on.' }
Write-Host 'Database, credentials and configuration transferred. Railway scanner enabled.'
Write-Host ('Dashboard: ' + $DashboardUrl)
Write-Host 'Tell Codex the transfer completed so live retailer/API/alert checks can continue.'
Write-Host 'The backup ZIP contains API credentials; keep it private.'
Write-Host 'Keep the VPS powered on until the Railway scanner has been verified.'
