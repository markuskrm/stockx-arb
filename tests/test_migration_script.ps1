$ErrorActionPreference = 'Stop'
$MigrationScript = Join-Path $PSScriptRoot '..\deploy\migrate-from-vps.ps1'
$Tokens = $null
$ParseErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile($MigrationScript, [ref]$Tokens, [ref]$ParseErrors)
if ($ParseErrors.Count) { throw ($ParseErrors | Out-String) }

function Assert-True($Condition, $Message) {
    if (-not $Condition) { throw $Message }
}
function Read-Host { ConvertTo-SecureString 'test-only-placeholder' -AsPlainText -Force }
function Invoke-RestMethod {
    param($Uri, $Headers, $TimeoutSec, $Method, $InFile, $ContentType)
    $global:MigrationTestRequests.Add($Uri)
    if ($Uri.EndsWith('/api/runtime')) {
        return @{ database_imported = $global:MigrationTestAlreadyImported; scanner_running = $false; mode = 'awaiting_migration' }
    }
    if ($Uri.EndsWith('/import')) { return @{ imported = $true } }
    if ($Uri.EndsWith('/enable')) { return @{ enabled = $true } }
    throw 'Unexpected endpoint'
}
function ssh {
    $global:MigrationTestSshCalls.Add(@($args))
    if ($global:MigrationTestSshCalls.Count -eq 3) {
        # Cross a real native process boundary, then parse the POSIX shell command.
        # This catches quote loss that a PowerShell function mock cannot see.
        & python (Join-Path $PSScriptRoot 'migration_ssh_probe.py') @args | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Native SSH argument/Python syntax regression' }
    }
    $global:LASTEXITCODE = switch ($global:MigrationTestSshCalls.Count) { 1 { $global:MigrationTestAuthExit } 2 { $global:MigrationTestStopExit } default { $global:MigrationTestExportExit } }
}
function scp {
    $global:MigrationTestScpArgs = @($args)
    $global:MigrationTestCopies++
    $global:LASTEXITCODE = 0
}
function curl.exe {
    $Configuration = @($input)
    $Configuration | & python (Join-Path $PSScriptRoot 'migration_ssh_probe.py') @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Native curl arguments/configuration regression' }
    $global:MigrationTestUploadCalls++
    $global:MigrationTestCurlArgs = @($args)
    $global:LASTEXITCODE = $global:MigrationTestUploadExit
    '{"imported":true}'
}
function Test-Path {
    param($LiteralPath, $PathType)
    if ($LiteralPath -like '*stockx-railway-migration.zip') { return $true }
    Microsoft.PowerShell.Management\Test-Path -LiteralPath $LiteralPath -PathType $PathType
}
function Reset-Mocks {
    $global:MigrationTestRequests = [Collections.Generic.List[string]]::new()
    $global:MigrationTestSshCalls = [Collections.Generic.List[object]]::new()
    $global:MigrationTestCopies = 0
    $global:MigrationTestUploadCalls = 0
    $global:MigrationTestUploadExit = 0
    $global:MigrationTestResume = $false
    $global:MigrationTestAlreadyImported = $false
    $global:MigrationTestAuthExit = 0
    $global:MigrationTestStopExit = 0
    $global:MigrationTestExportExit = 0
}
function Run-Migration { & $MigrationScript -ResumeUpload:$global:MigrationTestResume -IdentityFile $MigrationScript -Vps 'test@invalid.example' -DashboardUrl 'https://invalid.example' | Out-Null }
function Expect-Failure {
    param([string]$Pattern)
    $Failure = $null
    try { Run-Migration } catch { $Failure = $_.Exception.Message }
    Assert-True ($Failure -like $Pattern) ('Unexpected failure: ' + $Failure)
}

Reset-Mocks
$global:MigrationTestAuthExit = 255
Expect-Failure 'VPS SSH authentication failed*'
Assert-True ($global:MigrationTestRequests.Count -eq 0 -and $global:MigrationTestSshCalls.Count -eq 1 -and $global:MigrationTestCopies -eq 0) 'Authentication failure must prevent all migration operations'

Reset-Mocks
$global:MigrationTestStopExit = 1
Expect-Failure '*stop or stopped-state verification failed*'
Assert-True ($global:MigrationTestCopies -eq 0 -and $global:MigrationTestRequests.Count -eq 1 -and $global:MigrationTestSshCalls.Count -eq 2) 'Stop failure must prevent export, copy, import and enable'

Reset-Mocks
$global:MigrationTestExportExit = 1
Expect-Failure 'Backup failed.*'
Assert-True ($global:MigrationTestCopies -eq 0 -and $global:MigrationTestRequests.Count -eq 1) 'Export failure must prevent copy, import and enable'

Reset-Mocks
$global:MigrationTestAlreadyImported = $true
Expect-Failure 'Railway already has imported state*'
Assert-True ($global:MigrationTestSshCalls.Count -eq 1) 'Existing Railway state must prevent VPS stop'

Reset-Mocks
Run-Migration
Assert-True ($global:MigrationTestCopies -eq 1 -and $global:MigrationTestRequests.Count -eq 2 -and $global:MigrationTestUploadCalls -eq 1) 'Success must copy, import and enable exactly once'
Assert-True ($global:MigrationTestSshCalls.Count -eq 3) 'Expected authentication, stop and export SSH calls'
foreach ($Call in $global:MigrationTestSshCalls) {
    Assert-True ($Call[0] -eq '-i' -and $Call[1] -eq (Resolve-Path $MigrationScript).Path -and $Call[3] -eq 'IdentitiesOnly=yes') 'Every SSH call must select the specified key'
    Assert-True ($Call[-1] -notmatch 'sudo -n') 'sudo must allow interactive authentication'
}
Assert-True ($global:MigrationTestSshCalls[1][-1] -match 'ActiveState' -and $global:MigrationTestSshCalls[1][-1] -match 'inactive') 'Stop must verify inactive state'
Assert-True ($global:MigrationTestSshCalls[1] -contains '-t' -and $global:MigrationTestSshCalls[2] -contains '-t') 'Stop and export must allocate terminals for sudo'
Assert-True ($global:MigrationTestScpArgs[0] -eq '-i' -and $global:MigrationTestScpArgs[1] -eq (Resolve-Path $MigrationScript).Path) 'SCP must use the same identity'
$ExportCommand = $global:MigrationTestSshCalls[2][-1]
Assert-True ($ExportCommand -match '^sudo .+python -c ''exec\(bytes\(\[([0-9,]+)\]\)\)''$') 'Exporter must avoid embedded double quotes'
$DecodedExporter = [Text.Encoding]::UTF8.GetString([byte[]]($Matches[1].Split(',') | ForEach-Object { [byte]$_ }))
Assert-True ($DecodedExporter -match 'source.backup\(target\)' -and $DecodedExporter -match 'PRAGMA quick_check') 'Exporter must preserve SQLite backup and integrity checks'
Assert-True ($global:MigrationTestCurlArgs -contains '--data-binary' -and $global:MigrationTestCurlArgs -contains '3600') 'Upload must stream with a bounded longer timeout'
Assert-True (($global:MigrationTestCurlArgs -join ' ') -notmatch 'Authorization|test-only-placeholder') 'Credentials must stay out of native arguments'

Reset-Mocks
$global:MigrationTestResume = $true
Run-Migration
Assert-True ($global:MigrationTestSshCalls.Count -eq 2 -and $global:MigrationTestCopies -eq 0 -and $global:MigrationTestUploadCalls -eq 1) 'Resume must verify stop without exporting or copying'
Assert-True ($global:MigrationTestSshCalls[1][-1] -notmatch 'sudo|systemctl stop') 'Resume must only read VPS state'

Reset-Mocks
$global:MigrationTestResume = $true
$global:MigrationTestAlreadyImported = $true
Run-Migration
Assert-True ($global:MigrationTestUploadCalls -eq 0 -and $global:MigrationTestRequests.Count -eq 2) 'Confirmed import must skip replacement and proceed to enable after stop verification'

Reset-Mocks
$global:MigrationTestUploadExit = 28
Expect-Failure 'Upload was not confirmed*'
Assert-True ($global:MigrationTestRequests.Count -eq 2 -and $global:MigrationTestRequests[-1].EndsWith('/api/runtime')) 'Lost upload response must read status and must not enable unconfirmed state'
Write-Output 'PASS: migration guards, native argv, streaming upload, safe resume, existing import and upload-timeout reconciliation (all network/service operations mocked).'
