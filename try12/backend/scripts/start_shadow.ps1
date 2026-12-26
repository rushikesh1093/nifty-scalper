$ErrorActionPreference = "Stop"
$backend = Split-Path -Parent $PSScriptRoot
$url = "http://127.0.0.1:8022"
function Test-ShadowWorker {
    try {
        $status = Invoke-RestMethod "$url/status" -TimeoutSec 3
        return ($status.account -eq "momentum-shadow")
    } catch { return $false }
}
if (Test-ShadowWorker) { Write-Host "TradeMatrix Momentum shadow already running at $url"; return }
$logs = Join-Path $backend "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$errLog = Join-Path $logs "shadow-$stamp.err.log"
$worker = Start-Process -FilePath python -ArgumentList @("-X","utf8","-u","-m","scripts.momentum_shadow") `
    -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "shadow-$stamp.out.log") -RedirectStandardError $errLog
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($worker.HasExited) { throw "Shadow exited. Check $errLog" }
    if (Test-ShadowWorker) { Write-Host "TradeMatrix Momentum shadow running at $url"; return }
    Start-Sleep -Seconds 1
}
throw "Shadow startup timed out. Check $errLog"
