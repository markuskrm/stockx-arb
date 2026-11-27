param(
    [Parameter(Mandatory=$true)][string]$BackupPath,
    [Parameter(Mandatory=$true)][string]$DashboardUrl,
    [Parameter(Mandatory=$true)][hashtable]$Headers
)
$ErrorActionPreference = 'Stop'
$Size = (Get-Item -LiteralPath $BackupPath).Length
$Hash = (Get-FileHash -LiteralPath $BackupPath -Algorithm SHA256).Hash.ToLowerInvariant()
$Manifest = @{size=$Size;sha256=$Hash} | ConvertTo-Json -Compress
function Read-UploadState {
    Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime/upload/start') -Method Post -Headers $Headers -Body $Manifest -ContentType 'application/json' -TimeoutSec 30
}
$State = Read-UploadState
$Offset = [long]$State.offset
$ChunkSize = [int]$State.chunk_bytes
if ($State.upload_id -ne $Hash -or $Offset -lt 0 -or $Offset -gt $Size -or $ChunkSize -lt 1 -or $ChunkSize -gt 4MB) {
    throw 'Invalid upload state returned by Railway.'
}
$ChunkPath = Join-Path ([IO.Path]::GetTempPath()) ('stockx-migration-chunk-' + [guid]::NewGuid().ToString('N') + '.tmp')
$Source = [IO.File]::OpenRead($BackupPath)
$Hasher = [Security.Cryptography.SHA256]::Create()
try {
    $Failures = 0
    while ($Offset -lt $Size) {
        [void]$Source.Seek($Offset, [IO.SeekOrigin]::Begin)
        $Count = [int][Math]::Min($ChunkSize, $Size - $Offset)
        $Buffer = New-Object byte[] $Count
        $Read = 0
        while ($Read -lt $Count) {
            $Got = $Source.Read($Buffer, $Read, $Count - $Read)
            if ($Got -eq 0) { throw 'Local backup ended unexpectedly.' }
            $Read += $Got
        }
        [IO.File]::WriteAllBytes($ChunkPath, $Buffer)
        $ChunkHash = [BitConverter]::ToString($Hasher.ComputeHash($Buffer)).Replace('-', '').ToLowerInvariant()
        $CurlConfig = @(
            ('header = "Authorization: {0}"' -f $Headers.Authorization),
            ('header = "X-Upload-ID: {0}"' -f $Hash),
            ('header = "X-Upload-Offset: {0}"' -f $Offset),
            ('header = "X-Chunk-SHA256: {0}"' -f $ChunkHash)
        )
        $PreviousErrorAction = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            $Response = $CurlConfig | & curl.exe --config - --proto '=https' --http1.1 --silent --show-error --fail-with-body --connect-timeout 30 --max-time 240 --header 'Expect:' --header 'Content-Type: application/octet-stream' --data-binary ('@' + $ChunkPath) ($DashboardUrl + '/api/runtime/upload/chunk')
            $UploadExit = $LASTEXITCODE
        } finally { $ErrorActionPreference = $PreviousErrorAction }
        $Confirmed = $false
        if ($UploadExit -eq 0) {
            try {
                $Next = (($Response -join "`n") | ConvertFrom-Json).offset
                if ($null -ne $Next -and [long]$Next -eq $Offset + $Count) { $Offset = [long]$Next; $Confirmed = $true }
            } catch { }
        }
        if ($Confirmed) {
            $Failures = 0
            Write-Host ('Uploaded {0:N1} / {1:N1} MB ({2:N0}%)' -f ($Offset/1MB), ($Size/1MB), (100*$Offset/$Size))
        } else {
            $Failures++
            if ($Failures -gt 3) { throw 'Chunk upload interrupted. Keep the ZIP and retry with -ResumeUpload; confirmed chunks are preserved.' }
            $State = Read-UploadState
            if ($State.upload_id -ne $Hash -or [long]$State.offset -lt 0 -or [long]$State.offset -gt $Size) { throw 'Invalid resume state.' }
            $Offset = [long]$State.offset
            Write-Host 'Retrying from the last confirmed chunk...'
        }
    }
} finally {
    $Source.Dispose()
    $Hasher.Dispose()
    if (Test-Path -LiteralPath $ChunkPath) { Remove-Item -LiteralPath $ChunkPath }
}
$FinishHeaders = @{} + $Headers
$FinishHeaders['X-Upload-ID'] = $Hash
try {
    $null = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime/upload/finish') -Method Post -Headers $FinishHeaders -TimeoutSec 30
} catch {
    # The acknowledgement may be lost; runtime status is authoritative.
    Write-Host 'Checking whether Railway accepted background import...'
}
Write-Host 'Archive received. Railway is verifying and importing it...'
$Deadline = [DateTime]::UtcNow.AddMinutes(30)
do {
    $Runtime = Invoke-RestMethod -Uri ($DashboardUrl + '/api/runtime') -Headers $Headers -TimeoutSec 30
    if ($Runtime.database_imported) { return }
    if ($Runtime.import_error) { throw ('Railway import failed: ' + $Runtime.import_error) }
    if ($Runtime.mode -ne 'importing') { throw 'Railway has not confirmed import. Keep the ZIP and retry -ResumeUpload after checking status.' }
    if ([DateTime]::UtcNow -gt $Deadline) { throw 'Import still running. Keep the ZIP and VPS; check runtime status before retrying.' }
    Start-Sleep -Seconds 2
} while ($true)
