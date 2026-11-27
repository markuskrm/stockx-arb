$ErrorActionPreference = 'Stop'
$MigrationScript = (Resolve-Path (Join-Path $PSScriptRoot '..\deploy\migrate-from-vps.ps1')).Path
foreach ($Script in @($MigrationScript, (Join-Path $PSScriptRoot '..\deploy\upload-railway-backup.ps1'))) {
    $Tokens = $null; $Errors = $null
    [void][Management.Automation.Language.Parser]::ParseFile($Script, [ref]$Tokens, [ref]$Errors)
    if ($Errors.Count) { throw ($Errors | Out-String) }
}
function Assert-True($Condition, $Message) { if (-not $Condition) { throw $Message } }
function Read-Host { ConvertTo-SecureString 'test-only-placeholder' -AsPlainText -Force }
function Invoke-RestMethod {
    param($Uri, $Headers, $TimeoutSec, $Method, $InFile, $ContentType, $Body)
    $global:MigrationTestRequests.Add($Uri)
    if ($Uri.EndsWith('/api/runtime')) {
        return @{database_imported=($global:MigrationTestImported -or $global:MigrationTestCompleted);scanner_running=$false;mode='awaiting_migration'}
    }
    if ($Uri.EndsWith('/upload/start')) {
        $Manifest = $Body | ConvertFrom-Json
        return @{upload_id=$Manifest.sha256;offset=$global:MigrationTestOffset;chunk_bytes=64}
    }
    if ($Uri.EndsWith('/upload/finish')) { $global:MigrationTestCompleted=$true; return @{processing=$true} }
    if ($Uri.EndsWith('/enable')) { return @{enabled=$true} }
    throw 'Unexpected endpoint'
}
function ssh {
    $global:MigrationTestSshCalls.Add(@($args))
    if ($args[-1] -match 'exec\(bytes') {
        & python (Join-Path $PSScriptRoot 'migration_ssh_probe.py') @args | Out-Null
        if ($LASTEXITCODE -ne 0) { throw 'Native SSH argv regression' }
    }
    $global:LASTEXITCODE = switch ($global:MigrationTestSshCalls.Count) { 1 {$global:MigrationTestAuthExit} 2 {$global:MigrationTestStopExit} default {$global:MigrationTestExportExit} }
}
function scp { $global:MigrationTestCopies++; $global:LASTEXITCODE=0 }
function curl.exe {
    $Configuration = @($input)
    $Configuration | & python (Join-Path $PSScriptRoot 'migration_ssh_probe.py') @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Native curl argv/config regression' }
    $global:MigrationTestChunks++
    $global:MigrationTestCurlArgs=@($args)
    $GivenOffset=[long][regex]::Match(($Configuration -join "`n"), 'X-Upload-Offset: (\d+)').Groups[1].Value
    $FileArgument=$args[[array]::IndexOf($args,'--data-binary')+1]
    $Bytes=(Get-Item -LiteralPath $FileArgument.Substring(1)).Length
    if (-not $global:MigrationTestDropChunks) { $global:MigrationTestOffset=$GivenOffset+$Bytes }
    $global:LASTEXITCODE = if ($global:MigrationTestDropChunks -or ($global:MigrationTestLoseAck -and $global:MigrationTestChunks -eq 1)) {28} else {0}
    @{offset=$global:MigrationTestOffset} | ConvertTo-Json -Compress
}
function Reset-Mocks {
    $global:MigrationTestRequests=[Collections.Generic.List[string]]::new()
    $global:MigrationTestSshCalls=[Collections.Generic.List[object]]::new()
    $global:MigrationTestCopies=0; $global:MigrationTestChunks=0; $global:MigrationTestOffset=0
    $global:MigrationTestImported=$false; $global:MigrationTestCompleted=$false
    $global:MigrationTestAuthExit=0; $global:MigrationTestStopExit=0; $global:MigrationTestExportExit=0
    $global:MigrationTestResume=$false; $global:MigrationTestDropChunks=$false; $global:MigrationTestLoseAck=$false
}
function Run-Migration { & $MigrationScript -ResumeUpload:$global:MigrationTestResume -IdentityFile $MigrationScript -Vps 'test@invalid.example' -DashboardUrl 'https://invalid.example' | Out-Null }
function Expect-Failure($Pattern) {
    $Failure=$null
    try {Run-Migration} catch {$Failure=$_.Exception.Message}
    Assert-True ($Failure -like $Pattern) ('Unexpected failure: '+$Failure)
}
$TestDirectory=Join-Path (Split-Path $PSScriptRoot -Parent) ('.pytest-tmp-ps-chunks-'+[guid]::NewGuid().ToString('N'))
[void](New-Item -ItemType Directory -Path $TestDirectory)
Push-Location $TestDirectory
try {
    [IO.File]::WriteAllBytes((Join-Path $TestDirectory 'stockx-railway-migration.zip'), [byte[]](0..129))
    Reset-Mocks
    $global:MigrationTestAuthExit=255
    Expect-Failure 'VPS SSH authentication failed*'
    Assert-True ($global:MigrationTestRequests.Count -eq 0) 'Auth failure must prevent migration'
    Reset-Mocks
    $global:MigrationTestStopExit=1
    Expect-Failure '*stop or stopped-state verification failed*'
    Assert-True ($global:MigrationTestChunks -eq 0 -and $global:MigrationTestCopies -eq 0) 'Stop failure must prevent export/upload'
    Reset-Mocks
    $global:MigrationTestExportExit=1
    Expect-Failure 'Backup failed*'
    Assert-True ($global:MigrationTestChunks -eq 0) 'Export failure must prevent upload'
    Reset-Mocks
    $global:MigrationTestImported=$true
    Expect-Failure 'Railway already has imported state*'
    Assert-True ($global:MigrationTestSshCalls.Count -eq 1) 'Imported state must prevent VPS stop'
    Reset-Mocks
    Run-Migration
    Assert-True ($global:MigrationTestChunks -eq 3 -and $global:MigrationTestCopies -eq 1) 'Full flow must upload bounded chunks'
    Assert-True ($global:MigrationTestCompleted -and $global:MigrationTestRequests[-1].EndsWith('/enable')) 'Enable only after background import confirmation'
    Assert-True ($global:MigrationTestCurlArgs -contains '240') 'Each chunk must finish below the 300-second proxy cutoff'
    Reset-Mocks
    $global:MigrationTestResume=$true; $global:MigrationTestOffset=64
    Run-Migration
    Assert-True ($global:MigrationTestChunks -eq 2 -and $global:MigrationTestCopies -eq 0) 'Resume must retain confirmed chunks and skip export/copy'
    Assert-True ($global:MigrationTestSshCalls[1][-1] -notmatch 'sudo|systemctl stop') 'Resume only checks stopped state'
    Reset-Mocks
    $global:MigrationTestResume=$true; $global:MigrationTestImported=$true
    Run-Migration
    Assert-True ($global:MigrationTestChunks -eq 0 -and $global:MigrationTestCopies -eq 0) 'Existing import must be preserved'
    Reset-Mocks
    $global:MigrationTestResume=$true; $global:MigrationTestLoseAck=$true
    Run-Migration
    Assert-True ($global:MigrationTestChunks -eq 3 -and $global:MigrationTestCompleted) 'Lost acknowledgement must reconcile server offset'
    Reset-Mocks
    $global:MigrationTestResume=$true; $global:MigrationTestDropChunks=$true
    Expect-Failure 'Chunk upload interrupted*'
    Assert-True (-not $global:MigrationTestCompleted -and $global:MigrationTestRequests[-1] -notlike '*/enable') 'Repeated upload failure must never enable scanner'
    Write-Output 'PASS: native Windows argv, bounded chunks, resume, lost acknowledgement, import confirmation and failure guards (all network/service operations mocked).'
} finally { Pop-Location }
