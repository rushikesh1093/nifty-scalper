$ErrorActionPreference = "Stop"
$backend = Split-Path -Parent $PSScriptRoot
$url = "http://127.0.0.1:8018"
function Test-ForwardWorker {
    try {
        $status = Invoke-RestMethod "$url/status" -TimeoutSec 3
        return [bool]$status.state
    } catch { return $false }
}
if (Test-ForwardWorker) { Write-Host "TradeMatrix Comparison already running at $url"; return }
$logs = Join-Path $backend "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$errLog = Join-Path $logs "trial-$stamp.err.log"
$worker = Start-Process -FilePath python -ArgumentList @("-X","utf8","-u","-m","scripts.forward_trial") `
    -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "trial-$stamp.out.log") -RedirectStandardError $errLog
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($worker.HasExited) { throw "Trial exited. Check $errLog" }
    if (Test-ForwardWorker) { Write-Host "TradeMatrix Comparison running at $url"; return }
    Start-Sleep -Seconds 1
}
throw "Trial startup timed out. Check $errLog"
