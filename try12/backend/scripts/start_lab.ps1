$ErrorActionPreference = "Stop"
$backend = Split-Path -Parent $PSScriptRoot
$url = "http://127.0.0.1:8021"
function Test-StrategyLab {
    try {
        $status = Invoke-RestMethod "$url/health" -TimeoutSec 3
        return $status.service -eq 'strategy-lab'
    } catch { return $false }
}
if (Test-StrategyLab) { Write-Host "TradeMatrix Strategy Lab already running at $url"; return }
$logs = Join-Path $backend "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$errLog = Join-Path $logs "lab-$stamp.err.log"
$worker = Start-Process -FilePath python -ArgumentList @("-X","utf8","-u","-m","scripts.strategy_lab") `
    -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "lab-$stamp.out.log") -RedirectStandardError $errLog
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($worker.HasExited) { throw "Strategy Lab exited. Check $errLog" }
    if (Test-StrategyLab) { Write-Host "TradeMatrix Strategy Lab running at $url"; return }
    Start-Sleep -Seconds 1
}
throw "Strategy Lab startup timed out. Check $errLog"
