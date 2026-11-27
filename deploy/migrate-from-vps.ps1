param([string]$Vps = 'debian@217.146.76.59')
$ErrorActionPreference = 'Stop'
$OutputPath = Join-Path (Get-Location) 'stockx-railway-migration.zip'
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
Write-Host 'Upload this private ZIP on the Railway /migration page. It contains API credentials; do not commit or share it.'
Write-Host 'Keep the VPS powered on until the Railway scanner has been verified.'
