param(
    [Parameter(Mandatory)][Guid]$Project,
    [Parameter(Mandatory)][Guid]$EnvironmentId,
    [Parameter(Mandatory)][Guid]$Service,
    [Parameter(Mandatory)][string]$PythonWindowless
)
$ErrorActionPreference = 'Stop'
$directory = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$python = (Resolve-Path -LiteralPath $PythonWindowless).Path
if ((Split-Path -Leaf $python) -ne 'pythonw.exe') { throw 'Expected pythonw.exe' }
$name = 'StockX Arb - Sportland pickup'
$user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
    throw 'A task with this name already exists. No changes were made.'
}
$action = New-ScheduledTaskAction -Execute $python -WorkingDirectory $directory -Argument (
    "-E -s -m arb.pickup_worker --project $Project --environment $EnvironmentId --service $Service")
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Verify Sportland Estonia pickup prices and sizes in isolated Chrome and return observations to the StockX scanner via Railway SSH.' | Select-Object TaskName,State
Start-ScheduledTask -TaskName $name
