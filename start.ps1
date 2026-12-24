# Start the local TradeMatrix paper workspace.
param([switch]$PauseRecovery, [switch]$StatusOnly)
$ErrorActionPreference = 'Stop'
$backend = Join-Path $PSScriptRoot 'try12/backend'
$logs = Join-Path $backend 'logs'
$state = Join-Path $logs 'workspace.json'
$pauseFile = Join-Path $logs 'pause-recovery'
New-Item -ItemType Directory -Force -Path $logs | Out-Null
if ($PauseRecovery) {
    New-Item -ItemType File -Force -Path $pauseFile | Out-Null
    Write-Host 'Automatic recovery paused. All existing workers remain running.'
    return
}
function Get-WorkspaceState {
    if (Test-Path -LiteralPath $state) {
        $snapshot = Get-Content -LiteralPath $state -Raw | ConvertFrom-Json
        $age = ([DateTimeOffset]::UtcNow - [DateTimeOffset]$snapshot.updated).TotalSeconds
        if ($age -lt 45 -and (Get-Process -Id $snapshot.pid -ErrorAction SilentlyContinue)) { return $snapshot }
    }
}
function Confirm-LocalDependency([int]$PortNumber, [string]$Pattern) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $client.Connect("127.0.0.1",$PortNumber)
        return
    } catch {
        $services = @(Get-Service | Where-Object { $_.Name -match $Pattern })
        if ($services.Count -ne 1) { throw "Port $PortNumber unavailable. Expected one matching database service." }
        if ($services[0].Status -eq 'Stopped') {
            Start-Service -InputObject $services[0] -ErrorAction Stop
        }
    } finally { $client.Close() }
    for ($i=0; $i -lt 15; $i++) {
        $check = New-Object System.Net.Sockets.TcpClient
        try { $check.Connect("127.0.0.1",$PortNumber); return }
        catch { Start-Sleep -Seconds 1 } finally { $check.Close() }
    }
    throw "Database service on port $PortNumber did not become ready."
}
$process = $null
if (-not $StatusOnly) {
    Confirm-LocalDependency 5432 '^postgresql(-x64)?(-[0-9]+)?$'
    Confirm-LocalDependency 6379 '^(Memurai|Redis)$'
    if (Test-Path -LiteralPath $pauseFile) { Remove-Item -LiteralPath $pauseFile }
    if (-not (Get-WorkspaceState)) {
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        $err = Join-Path $logs "supervisor-$stamp.err.log"
        $process = Start-Process -FilePath python -ArgumentList @('-X','utf8','-u','-m','scripts.workspace') `
          -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
          -RedirectStandardOutput (Join-Path $logs "supervisor-$stamp.out.log") -RedirectStandardError $err
    }
}
$deadline = (Get-Date).AddMinutes(7)
do {
    $snapshot = Get-WorkspaceState
    if ($StatusOnly) { break }
    if ($snapshot -and -not $snapshot.paused) {
        $waiting = @($snapshot.services.PSObject.Properties | Where-Object { $_.Value.status -in @('Starting','Waiting for dependencies','No response','Waiting for snapshot','Restart backoff') })
        if ($waiting.Count -eq 0) { break }
    }
    if ($process -and $process.HasExited -and -not $snapshot -and $process.ExitCode -ne 0) { throw "Supervisor failed. See $err" }
    Start-Sleep -Seconds 2
} while ((Get-Date) -lt $deadline)
if (-not $snapshot) { throw 'Supervisor heartbeat missing. Check backend/logs/supervisor*.log.' }
$snapshot.services.PSObject.Properties | ForEach-Object {
    [PSCustomObject]@{ Component=$_.Name; State=$_.Value.status; Process=$_.Value.pid }
} | Format-Table -AutoSize
if ($snapshot.paused) { Write-Warning 'Automatic recovery is paused.' }
if ($snapshot.services.Dashboard.status -eq 'Ready') { Write-Host 'Open TradeMatrix at http://127.0.0.1:3000/workspace' }
if ($snapshot.services.PSObject.Properties | Where-Object { $_.Value.status -ne 'Ready' }) {
    Write-Warning 'Review component warnings before relying on the forward test.'
}
