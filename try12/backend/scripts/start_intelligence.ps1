$ErrorActionPreference = "Stop"
$backend = Split-Path -Parent $PSScriptRoot
$url = "http://127.0.0.1:8023"
function Test-IntelligenceWorker {
    try {
        $status = Invoke-RestMethod "$url/status" -TimeoutSec 3
        return ($status.service -eq "intelligence")
    } catch { return $false }
}
if (Test-IntelligenceWorker) { Write-Host "TradeMatrix Trading Intelligence Centre already running at $url"; return }
$logs = Join-Path $backend "logs"
New-Item -ItemType Directory -Force -Path $logs | Out-Null
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$errLog = Join-Path $logs "intelligence-$stamp.err.log"
$worker = Start-Process -FilePath python -ArgumentList @("-X","utf8","-u","-m","scripts.intelligence") `
    -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs "intelligence-$stamp.out.log") -RedirectStandardError $errLog
for ($attempt = 0; $attempt -lt 30; $attempt++) {
    if ($worker.HasExited) { throw "Centre exited. Check $errLog" }
    if (Test-IntelligenceWorker) { Write-Host "TradeMatrix Trading Intelligence Centre running at $url"; return }
    Start-Sleep -Seconds 1
}
throw "Centre startup timed out. Check $errLog"
