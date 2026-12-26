$ErrorActionPreference = "Stop"
$backend = Split-Path -Parent $PSScriptRoot
$url = "http://127.0.0.1:8020"
function Test-PaperObserver {
    try {
        $status = Invoke-RestMethod "$url/status" -TimeoutSec 3
        return $null -ne $status.alerts
    } catch { return $false }
}
if (Test-PaperObserver) { Write-Host "TradeMatrix Observer already running at $url"; return }
$logs = Join-Path $backend "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$errLog = Join-Path $logs "observer-$stamp.err.log"
$worker = Start-Process -FilePath python -ArgumentList @("-X","utf8","-u","-m","scripts.observer") `
    -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "observer-$stamp.out.log") -RedirectStandardError $errLog
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($worker.HasExited) { throw "Observer exited. Check $errLog" }
    if (Test-PaperObserver) { Write-Host "TradeMatrix Observer running at $url"; return }
    Start-Sleep -Seconds 1
}
throw "Observer startup timed out. Check $errLog"
