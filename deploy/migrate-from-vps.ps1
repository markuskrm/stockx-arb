param(
    [switch]$ResumeUpload,
    [string]$Vps = 'debian@217.146.76.59',
    [string]$IdentityFile = (Join-Path $env:USERPROFILE '.ssh\stockx_arb_vps_ed25519'),
    [string]$DashboardUrl = 'https://scanner-dashboard-production-717335a5.up.railway.app'
)
$ErrorActionPreference = 'Stop'
$OutputPath = Join-Path (Get-Location) 'stockx-railway-migration.zip'
if (-not $DashboardUrl.StartsWith('https://')) { throw 'HTTPS dashboard URL required.' }
if ($ResumeUpload -and -not (Test-Path -LiteralPath $OutputPath -PathType Leaf)) {
    throw 'No local migration ZIP found. Run the full migration to create a backup first.'
}
[void](Get-Command curl.exe -ErrorAction Stop)
if (-not (Test-Path -LiteralPath $IdentityFile -PathType Leaf)) {
    throw 'VPS SSH key not found. Pass -IdentityFile with the path to your VPS private key. Nothing was stopped or copied.'
}
$IdentityFile = (Resolve-Path -LiteralPath $IdentityFile).Path
$SshOptions = @('-i', $IdentityFile, '-o', 'IdentitiesOnly=yes', '-o', 'ConnectTimeout=15')
Write-Host 'Checking VPS SSH access with the selected key...'
& ssh @SshOptions $Vps 'true'
if ($LASTEXITCODE -ne 0) {
    throw 'VPS SSH authentication failed. Check the username and -IdentityFile. Nothing was stopped, copied or enabled on Railway.'
}
$Password = Read-Host 'Railway DASHBOARD_PASSWORD (service Variables tab)' -AsSecureString
$Credential = [pscredential]::new('markus', $Password)
$Encoded = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes('markus:' + $Credential.GetNetworkCredential().Password))
$Headers = @{Authorization = 'Basic ' + $Encoded}
$Before = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime') -Headers $Headers -TimeoutSec 30
if ($Before.scanner_running -or $Before.mode -ne 'awaiting_migration' -or ($Before.database_imported -and -not $ResumeUpload)) {
    throw 'Railway already has imported state or an enabled scanner. Existing data will not be replaced.'
}
if (-not $ResumeUpload) {
Write-Host 'Stopping the VPS scanner before creating the final migration backup...'
# Allocate a terminal so SSH and sudo can prompt securely when necessary.
# sudo -n used to fail immediately on hosts that require a sudo password.
$StopCommand = 'sudo systemctl stop stockx-arb-scanner && systemctl show --property=ActiveState --value stockx-arb-scanner | grep -qx inactive'
& ssh @SshOptions -t $Vps $StopCommand
if ($LASTEXITCODE -ne 0) {
    throw 'VPS stop or stopped-state verification failed. See the SSH/sudo error above. Nothing was copied or enabled on Railway. Keep the VPS available.'
}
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
# Keep stdin attached to the terminal for sudo, rather than piping Python into it.
# Windows PowerShell 5.1 strips embedded double quotes for native commands.
# Decimal UTF-8 bytes avoid nested quotes through Windows argv and the remote shell.
$ExporterBytes = [Text.Encoding]::UTF8.GetBytes($Exporter) -join ','
$ExportCommand = "sudo /opt/stockx-arb/.venv/bin/python -c 'exec(bytes([$ExporterBytes]))'"
& ssh @SshOptions -t $Vps $ExportCommand
if ($LASTEXITCODE -ne 0) { throw ('Backup failed. Railway was not enabled. To resume the VPS scanner, use: ssh -i "{0}" -t {1} sudo systemctl start stockx-arb-scanner' -f $IdentityFile, $Vps) }
& scp @SshOptions ($Vps + ':/home/debian/stockx-railway-migration.zip') $OutputPath
if ($LASTEXITCODE -ne 0) { throw 'Backup exists on the VPS, but download failed. Retry scp before shutting down the VPS.' }
Write-Host ('Saved: ' + $OutputPath)
} else {
    Write-Host 'Resuming from the existing local ZIP; verifying the VPS scanner is still stopped...'
    & ssh @SshOptions $Vps 'systemctl show --property=ActiveState --value stockx-arb-scanner | grep -qx inactive'
    if ($LASTEXITCODE -ne 0) { throw 'VPS scanner is not confirmed stopped. Nothing was uploaded or enabled.' }
}
if (-not $Before.database_imported) {
    Write-Host 'Streaming the private migration backup to Railway (up to 60 minutes)...'
    # Keep credentials out of the process command line; curl reads this config from stdin.
    $CurlConfig = 'header = "Authorization: {0}"' -f $Headers.Authorization
    $PreviousErrorAction = $ErrorActionPreference
    $ErrorActionPreference = 'Continue' # Native stderr must not bypass state reconciliation on PS 5.1.
    try {
        $Response = $CurlConfig | & curl.exe --config - --proto '=https' --http1.1 --silent --show-error --fail-with-body --connect-timeout 30 --max-time 3600 --header 'Expect:' --header 'Content-Type: application/octet-stream' --data-binary ('@' + $OutputPath) ($DashboardUrl + '/api/runtime/import')
        $UploadExit = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $PreviousErrorAction
    }
    $ImportConfirmed = $false
    if ($UploadExit -eq 0) {
        try { $ImportConfirmed = (($Response -join "`n") | ConvertFrom-Json).imported -eq $true } catch { }
    }
    if (-not $ImportConfirmed) {
        # A lost HTTP response is ambiguous: read state before any repeat or enable.
        $After = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime') -Headers $Headers -TimeoutSec 60
        if (-not $After.database_imported) {
            throw 'Upload was not confirmed. Keep the ZIP and VPS. Use -ResumeUpload after checking Railway runtime status; do not rerun the full migration.'
        }
        if ($After.scanner_running -or $After.mode -ne 'awaiting_migration') {
            throw 'Railway state changed during upload. Inspect runtime status before continuing.'
        }
    }
} else {
    Write-Host 'Railway already confirms import; preserving it and skipping the upload.'
}
$Headers['X-VPS-Scanner-Stopped'] = 'yes'
$Enabled = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime/enable') -Method Post -Headers $Headers -TimeoutSec 30
if (-not $Enabled.enabled) { throw 'Railway did not confirm scanner enablement. Keep the VPS powered on.' }
Write-Host 'Database, credentials and configuration transferred. Railway scanner enabled.'
Write-Host ('Dashboard: ' + $DashboardUrl)
Write-Host 'Tell Codex the transfer completed so live retailer/API/alert checks can continue.'
Write-Host 'The backup ZIP contains API credentials; keep it private.'
Write-Host 'Keep the VPS powered on until the Railway scanner has been verified.'

