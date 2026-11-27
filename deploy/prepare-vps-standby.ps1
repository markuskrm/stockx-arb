param(
 [string]$Vps='debian@217.146.76.59',
 [string]$IdentityFile=(Join-Path $env:USERPROFILE '.ssh\stockx_arb_vps_ed25519')
)
$ErrorActionPreference='Stop'
$LocalAudit=@{process_audit='unknown';scheduled_task_audit='unknown'}
try {
 $LocalAudit.scanner_processes=@(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%'" -ErrorAction Stop | Where-Object { $_.CommandLine -match '(?i)-m\s+arb\s+(scan|watch)|stockx-arb.*run_scan' } | Select-Object ProcessId,Name)
 $LocalAudit.process_audit='read'
} catch { $LocalAudit.process_error=$_.Exception.GetType().Name }
try {
 $LocalAudit.scanner_tasks=@(Get-ScheduledTask -ErrorAction Stop | Where-Object { ($_.Actions.Execute -join ' ') -match '(?i)stockx-arb|run_scan' -or ($_.Actions.Arguments -join ' ') -match '(?i)stockx-arb|-m\s+arb\s+(scan|watch)' } | Select-Object TaskName,TaskPath,State)
 $LocalAudit.scheduled_task_audit='read'
} catch { $LocalAudit.task_error=$_.Exception.GetType().Name }
Write-Output ('LOCAL_SCANNER_AUDIT_JSON '+($LocalAudit|ConvertTo-Json -Depth 4 -Compress))
$Program=@'
import subprocess,json,datetime
unit='stockx-arb-scanner.service'
def state():
 return subprocess.check_output(['systemctl','show',unit,'--property=ActiveState','--property=SubState','--property=UnitFileState'],text=True).strip()
before=state()
if 'ActiveState=inactive' not in before:
 raise SystemExit('Scanner is not inactive; no changes made. Keep VPS available.')
subprocess.run(['systemctl','disable',unit],check=True)
after=state()
report={'checked_at':datetime.datetime.now(datetime.timezone.utc).isoformat(),'unit':unit,'before':before,'after':after,'scanner_inactive':'ActiveState=inactive' in after,'boot_start_disabled':'UnitFileState=disabled' in after,'server_shut_down':False,'data_deleted':False}
print('VPS_STANDBY_JSON '+json.dumps(report,separators=(',',':')))
if not report['scanner_inactive'] or not report['boot_start_disabled']:
 raise SystemExit('Standby verification failed; keep VPS available.')
'@
$ProgramBytes=([Text.Encoding]::UTF8.GetBytes($Program) -join ',')
$Remote="sudo python3 -c 'exec(bytes([$ProgramBytes]))'"
Write-Host 'Disable boot startup of the already-stopped VPS scanner. Other services and data stay available.'
& ssh -t -i $IdentityFile -o StrictHostKeyChecking=accept-new -o ConnectTimeout=15 $Vps $Remote
if ($LASTEXITCODE -ne 0) { throw 'VPS standby verification failed.' }
