# Start the local paper backend and dashboard using the project's installed dependencies.
$ErrorActionPreference = "Stop"
$backend = Join-Path $PSScriptRoot "try12/backend"
$frontend = Join-Path $PSScriptRoot "try12/frontend"
$url = "http://127.0.0.1:3000"

& (Join-Path $backend "scripts/start_backend.ps1")
if ($LASTEXITCODE -ne 0) { throw "Backend startup failed." }

# Resume the separate paper comparison only after it has been initialized locally.
if (Test-Path -LiteralPath (Join-Path $backend "forward_data/comparison.sqlite3")) {
    try { & (Join-Path $backend "scripts/start_trial.ps1") }
    catch { Write-Warning "Paper comparison did not start. $_" }
    try { & (Join-Path $backend "scripts/start_observer.ps1") }
    catch { Write-Warning "Read-only observer did not start. $_" }
}

try { & (Join-Path $backend "scripts/start_lab.ps1") }
catch { Write-Warning "Strategy Lab did not start. $_" }

function Test-Dashboard {
    try {
        $page = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 5
        return $page.Content.Contains("<title>Nifty Scalper</title>")
    } catch { return $false }
}

if (Test-Dashboard) {
    Write-Host "Dashboard is ready at $url"
    return
}

$next = Join-Path $frontend "node_modules/next/dist/bin/next"
if (-not (Test-Path -LiteralPath $next)) { throw "Install frontend dependencies with npm ci in $frontend." }
$logs = Join-Path $backend "logs"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$errLog = Join-Path $logs "dashboard-$stamp.err.log"
$server = Start-Process -FilePath "node" -ArgumentList @("node_modules/next/dist/bin/next", "dev", "-H", "127.0.0.1", "-p", "3000") `
    -WorkingDirectory $frontend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "dashboard-$stamp.out.log") -RedirectStandardError $errLog
$deadline = (Get-Date).AddMinutes(3)
while ((Get-Date) -lt $deadline) {
    if ($server.HasExited) { throw "Dashboard exited with code $($server.ExitCode). See $errLog" }
    if (Test-Dashboard) {
        Write-Host "Dashboard is ready at $url"
        return
    }
    Start-Sleep -Seconds 2
}
throw "Dashboard did not respond at $url within three minutes. See $errLog"
