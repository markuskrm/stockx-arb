param(
    [switch]$PowerOff,
    [ValidateSet('debian@217.146.76.59')][string]$Vps = 'debian@217.146.76.59',
    [string]$IdentityFile = (Join-Path $env:USERPROFILE '.ssh\stockx_arb_vps_ed25519')
)
$ErrorActionPreference = 'Stop'
$ProjectDirectory = Split-Path -Parent $PSScriptRoot
$PrivateDirectory = Join-Path $ProjectDirectory 'backups\private'
$ApprovalPath = Join-Path $ProjectDirectory 'docs\vps-shutdown-approval.json'
if (-not (Test-Path -LiteralPath $ApprovalPath -PathType Leaf)) {
    throw 'Live verification is not complete: shutdown approval file is missing. Keep VPS available.'
}
$Approval = Get-Content -LiteralPath $ApprovalPath -Raw | ConvertFrom-Json
if (-not $Approval.vps_poweroff_ready -or $Approval.service_id -ne 'c0805d95-6bda-488b-8121-a246df5baffa') {
    throw 'Live verification has not approved this VPS shutdown. Keep VPS available.'
}
$VerifiedAt = [DateTimeOffset]::Parse($Approval.verified_at)
if (([DateTimeOffset]::UtcNow - $VerifiedAt).TotalMinutes -gt 30) {
    throw 'Live shutdown verification is more than 30 minutes old. Keep VPS available and repeat the Railway checks.'
}
$RailwayHealth = Invoke-RestMethod -Uri 'https://scanner-dashboard-production-717335a5.up.railway.app/healthz' -TimeoutSec 20
if ($RailwayHealth.status -ne 'ok') { throw 'Railway health check failed; keep VPS available.' }
$RecoveryPath = Join-Path $PrivateDirectory 'railway-cutover-final-20261127.zip'
$ExpectedHash = 'afdc5d184f782ec79acdc429d1ab04b18b06144babd3335949340fa29f9cc2fd'
if (-not (Test-Path -LiteralPath $RecoveryPath -PathType Leaf) -or
    (Get-FileHash -LiteralPath $RecoveryPath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $ExpectedHash) {
    throw 'Verified independent Railway recovery copy missing or changed. Keep VPS available.'
}
$ArchivePath = Join-Path $PrivateDirectory 'vps-history-20261127.zip'
if (-not (Test-Path -LiteralPath $ArchivePath -PathType Leaf)) {
    $ArchiveProgram = @'
import datetime,hashlib,io,json,os,pathlib,pwd,subprocess,zipfile
root=pathlib.Path('/opt/stockx-arb')
target=pathlib.Path('/home/debian/stockx-vps-history-20261127.zip')
metadata=pathlib.Path(str(target)+'.manifest.json')
owner=pwd.getpwnam('debian')
def state():
 return subprocess.check_output(['systemctl','show','stockx-arb-scanner.service','--property=ActiveState','--property=UnitFileState'],text=True)
before=state()
if 'ActiveState=inactive' not in before or 'UnitFileState=disabled' not in before:
 raise SystemExit('Old scanner must be inactive and disabled; no shutdown.')
if target.exists():
 if target.is_symlink() or metadata.is_symlink():
  raise SystemExit('Unexpected historical archive target; no shutdown.')
 saved=json.loads(metadata.read_text())
 if hashlib.sha256(target.read_bytes()).hexdigest()!=saved['sha256']:
  raise SystemExit('Existing server history archive checksum mismatch; no shutdown.')
 print('VPS_HISTORY_READY_JSON '+json.dumps(saved,separators=(',',':')))
else:
 paths=[p for p in root.iterdir() if p.is_file() and not p.is_symlink() and p.suffix.lower() in ('.json','.md')]
 for folder in ('docs','deploy'):
  directory=root/folder
  if directory.is_dir():
   paths.extend(p for p in directory.rglob('*') if p.is_file() and not p.is_symlink() and p.suffix.lower() in ('.json','.md','.service','.timer'))
 units=[pathlib.Path('/etc/systemd/system')/name for name in ('stockx-arb-scanner.service','stockx-arb-dashboard.service','zone-route-watchdog.service','zone-route-watchdog.timer')]
 paths.extend(p for p in units if p.is_file())
 sizes=[p.stat().st_size for p in paths]
 if any(n>10*1024**2 for n in sizes) or sum(sizes)>64*1024**2:
  raise SystemExit('Historical archive exceeds bounded limit; no shutdown.')
 manifest={'checked_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'scanner_state':before.strip(),'files':[]}
 buffer=io.BytesIO()
 with zipfile.ZipFile(buffer,'w',zipfile.ZIP_DEFLATED) as archive:
  for p in sorted(set(paths)):
   name='stockx-arb/'+p.relative_to(root).as_posix() if p.is_relative_to(root) else 'systemd/'+p.name
   data=p.read_bytes()
   archive.writestr(name,data)
   manifest['files'].append({'name':name,'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()})
  archive.writestr('archive-manifest.json',json.dumps(manifest,indent=2))
 after=state()
 if 'ActiveState=inactive' not in after or 'UnitFileState=disabled' not in after:
  raise SystemExit('Scanner state changed; no shutdown.')
 data=buffer.getvalue()
 saved={'sha256':hashlib.sha256(data).hexdigest(),'bytes':len(data),'files':len(manifest['files'])}
 for path,body in ((target,data),(metadata,json.dumps(saved).encode())):
  fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
  with os.fdopen(fd,'wb') as output: output.write(body)
  os.chown(path,owner.pw_uid,owner.pw_gid)
 print('VPS_HISTORY_READY_JSON '+json.dumps(saved,separators=(',',':')))
'@
    $ProgramBytes = ([Text.Encoding]::UTF8.GetBytes($ArchiveProgram) -join ',')
    $Remote = "sudo python3 -c 'exec(bytes([$ProgramBytes]))'"
    Write-Host 'Preserving historical VPS reports and service definitions. Existing SSH/sudo authentication may be requested.'
    & ssh -t -i $IdentityFile -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o LogLevel=ERROR $Vps $Remote
    if ($LASTEXITCODE -ne 0) { throw 'VPS history export failed; no shutdown requested.' }
    $IncomingDirectory = Join-Path $PrivateDirectory 'vps-history-incoming-20261127'
    New-Item -ItemType Directory -Path $IncomingDirectory -Force | Out-Null
    $RemoteArchive = $Vps + ':/home/debian/stockx-vps-history-20261127.zip'
    $RemoteManifest = $Vps + ':/home/debian/stockx-vps-history-20261127.zip.manifest.json'
    & scp -i $IdentityFile -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 $RemoteArchive $RemoteManifest $IncomingDirectory
    if ($LASTEXITCODE -ne 0) { throw 'VPS history download failed; no shutdown requested.' }
    $IncomingArchive = Join-Path $IncomingDirectory 'stockx-vps-history-20261127.zip'
    $IncomingManifest = $IncomingArchive + '.manifest.json'
    $Export = Get-Content -LiteralPath $IncomingManifest -Raw | ConvertFrom-Json
    $ActualHash = (Get-FileHash -LiteralPath $IncomingArchive -Algorithm SHA256).Hash.ToLowerInvariant()
    if ((Get-Item -LiteralPath $IncomingArchive).Length -ne $Export.bytes -or $ActualHash -ne $Export.sha256) {
        throw 'VPS historical archive checksum failed; no shutdown requested.'
    }
    Move-Item -LiteralPath $IncomingArchive -Destination $ArchivePath
    Move-Item -LiteralPath $IncomingManifest -Destination ($ArchivePath+'.manifest.json')
    Write-Output ('VPS_HISTORY_SAVED_JSON '+(@{sha256=$ActualHash;bytes=$Export.bytes;files=$Export.files}|ConvertTo-Json -Compress))
} else {
    $SavedManifest = Get-Content -LiteralPath ($ArchivePath+'.manifest.json') -Raw | ConvertFrom-Json
    if ((Get-FileHash -LiteralPath $ArchivePath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $SavedManifest.sha256) {
        throw 'Existing VPS history archive checksum mismatch; no shutdown requested.'
    }
    Write-Output 'VPS_HISTORY_ALREADY_VERIFIED'
}
if (-not $PowerOff) {
    Write-Host 'History preserved. VPS remains powered on; no shutdown requested.'
    return
}
if (([DateTimeOffset]::UtcNow - $VerifiedAt).TotalMinutes -gt 30) {
    throw 'Verification expired while preserving history; no shutdown requested.'
}
$RailwayHealth = Invoke-RestMethod -Uri 'https://scanner-dashboard-production-717335a5.up.railway.app/healthz' -TimeoutSec 20
if ($RailwayHealth.status -ne 'ok') { throw 'Railway is unhealthy; no shutdown requested.' }
$ShutdownProgram = @'
import datetime,json,subprocess
state=subprocess.check_output(['systemctl','show','stockx-arb-scanner.service','--property=ActiveState','--property=UnitFileState'],text=True)
if 'ActiveState=inactive' not in state or 'UnitFileState=disabled' not in state:
 raise SystemExit('Old scanner must remain inactive and disabled; no shutdown.')
subprocess.run(['shutdown','-h','+1'],check=True)
print('VPS_SHUTDOWN_JSON '+json.dumps({'requested_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'host':'217.146.76.59','shutdown_scheduled_in_minutes':1,'scanner_inactive':True,'scanner_boot_disabled':True,'billing_cancelled':False,'data_deleted':False},separators=(',',':')))
'@
$ProgramBytes = ([Text.Encoding]::UTF8.GetBytes($ShutdownProgram) -join ',')
$Remote = "sudo python3 -c 'exec(bytes([$ProgramBytes]))'"
& ssh -t -i $IdentityFile -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 -o LogLevel=ERROR $Vps $Remote
if ($LASTEXITCODE -ne 0) { throw 'Shutdown command not confirmed. Check VPS provider panel.' }
Write-Host 'VPS shutdown scheduled in one minute. This does not cancel VPS billing.'

