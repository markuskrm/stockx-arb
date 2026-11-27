param(
    [string]$Vps = 'debian@217.146.76.59',
    [string]$IdentityFile = (Join-Path $env:USERPROFILE '.ssh\stockx_arb_vps_ed25519')
)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $IdentityFile -PathType Leaf)) {
    throw 'VPS SSH key missing. Pass -IdentityFile with the existing VPS key.'
}
$LocalAudit = @{ process_audit='unknown'; scheduled_task_audit='unknown' }
try {
    $LocalAudit.scanner_processes = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction Stop |
        Where-Object { $_.CommandLine -match '(?i)-m\s+arb\s+(scan|watch)|stockx-arb.*run_scan' } |
        Select-Object ProcessId,Name)
    $LocalAudit.process_audit = 'read'
} catch { $LocalAudit.process_error = $_.Exception.GetType().Name }
try {
    $LocalAudit.scanner_tasks = @(Get-ScheduledTask -ErrorAction Stop |
        Where-Object { ($_.Actions.Execute -join ' ') -match '(?i)stockx-arb|run_scan' -or
                        ($_.Actions.Arguments -join ' ') -match '(?i)stockx-arb|-m\s+arb\s+(scan|watch)' } |
        Select-Object TaskName,TaskPath,State)
    $LocalAudit.scheduled_task_audit = 'read'
} catch { $LocalAudit.task_error = $_.Exception.GetType().Name }
Write-Output ('LOCAL_SCANNER_AUDIT_JSON '+($LocalAudit|ConvertTo-Json -Depth 4 -Compress))

$Program = @'
import datetime,hashlib,json,pathlib,subprocess
def run(args):
    p=subprocess.run(args,stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,timeout=25)
    return p.stdout.strip()
root=pathlib.Path('/opt/stockx-arb')
units={}
for unit in ('stockx-arb-scanner.service','stockx-arb-dashboard.service','zone-route-watchdog.timer'):
    units[unit]=run(['systemctl','show',unit,'--property=ActiveState','--property=SubState','--property=UnitFileState'])
cron=[]
for folder in ('/etc/cron.d','/var/spool/cron/crontabs'):
    d=pathlib.Path(folder)
    if d.exists():
        for p in d.iterdir():
            if p.is_file():
                data=p.read_bytes()
                cron.append({'path':str(p),'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest(),
                             'active_lines':sum(bool(l.strip()) and not l.lstrip().startswith(b'#') for l in data.splitlines())})
report={'checked_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),
 'host':'217.146.76.59','units':units,
 'running_services':run(['systemctl','list-units','--type=service','--state=running','--no-legend','--no-pager']),
 'timers':run(['systemctl','list-timers','--all','--no-pager']),
 'listening_ports':run(['ss','-lntup']),
 'cron_file_inventory':cron,
 'root_files':[{'name':p.name,'bytes':p.stat().st_size} for p in root.iterdir() if p.is_file()] if root.exists() else [],
 'containers':run(['docker','ps','--format','{{.Names}} {{.Image}} {{.Status}}']) if pathlib.Path('/usr/bin/docker').exists() else 'Docker not installed'}
print('VPS_AUDIT_JSON '+json.dumps(report,separators=(',',':')))
'@
$ProgramBytes = ([Text.Encoding]::UTF8.GetBytes($Program) -join ',')
$Remote = "sudo python3 -c 'exec(bytes([$ProgramBytes]))'"
Write-Host 'Read-only VPS inventory. SSH/sudo may ask for your existing password.'
& ssh -i $IdentityFile -o IdentitiesOnly=yes -o ConnectTimeout=15 -t $Vps $Remote
if ($LASTEXITCODE -ne 0) { throw 'VPS audit failed. Nothing was stopped, disabled or deleted.' }
Write-Host 'Audit completed. This helper did not stop or change any service.'
