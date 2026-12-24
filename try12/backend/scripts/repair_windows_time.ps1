# Standalone Windows NTP clients only. Preview by default.
[CmdletBinding(SupportsShouldProcess)]
param([switch]$Apply)
$ErrorActionPreference = 'Stop'
$root = 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time'
$config = "$root\Config"
$client = "$root\TimeProviders\NtpClient"
$peer = Get-ItemProperty -LiteralPath "$root\Parameters"
$cfg = Get-ItemProperty -LiteralPath $config
$ntp = Get-ItemProperty -LiteralPath $client
if ((Get-CimInstance Win32_ComputerSystem).PartOfDomain -or
    (Test-Path -LiteralPath 'HKLM:\SOFTWARE\Policies\Microsoft\W32Time') -or
    $peer.Type -ne 'NTP' -or $peer.NtpServer.Trim() -ne 'time.windows.com,0x9' -or
    $ntp.Enabled -ne 1 -or (Get-Service W32Time).Status -ne 'Running') {
    throw 'Unsupported or managed time configuration. No change.'
}
# Microsoft high-accuracy polling and phase correction settings. Leave
# provider, secure time seeding and permitted clock steps unchanged.
$plan = [ordered]@{MinPollInterval=6; MaxPollInterval=6; UpdateInterval=100;
                   FrequencyCorrectRate=2; SpecialPollInterval=64}
$previous = [ordered]@{}
foreach ($key in $plan.Keys) {
    $previous[$key] = if ($key -eq 'SpecialPollInterval') { $ntp.$key } else { $cfg.$key }
}
if (($previous.Values -join ',') -notin @('10,15,360000,4,32768','8,15,360000,4,300',
                                          '6,15,360000,4,128','6,6,100,2,64')) {
    throw 'Unexpected time settings. No change.'
}
foreach ($key in $plan.Keys) { Write-Output "$key $($previous[$key]) -> $($plan[$key])" }
if (!$Apply -or !$PSCmdlet.ShouldProcess('Windows Time','Update polling and request resynchronization')) { return }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (!([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Administrator approval required. No change.'
}
$tool = Join-Path $env:SystemRoot 'System32\w32tm.exe'
$changed = @()
try {
    foreach ($key in $plan.Keys) {
        if ($plan[$key] -eq $previous[$key]) { continue }
        $path = if ($key -eq 'SpecialPollInterval') { $client } else { $config }
        Set-ItemProperty -LiteralPath $path -Name $key -Value $plan[$key]
        $changed += $key
    }
    & $tool /config /update
    if ($LASTEXITCODE -ne 0) { throw 'Windows Time rejected the polling change.' }
    & $tool /resync /rediscover
    if ($LASTEXITCODE -ne 0) { throw 'Windows Time resync failed.' }
} catch {
    foreach ($key in $changed) {
        $path = if ($key -eq 'SpecialPollInterval') { $client } else { $config }
        Set-ItemProperty -LiteralPath $path -Name $key -Value $previous[$key]
    }
    if ($changed.Count) { & $tool /config /update }
    throw
}
& $tool /query /status /verbose
if ($LASTEXITCODE -ne 0) { throw 'Unable to read Windows Time status.' }
# Slewing is gradual. Recheck across two poll intervals before failing.
for ($attempt=0; $attempt -lt 3; $attempt++) {
    if ($attempt) { Start-Sleep -Seconds 65 }
    $raw = & $tool /stripchart /computer:time.windows.com /samples:5 /dataonly
    $offsets = @($raw | ForEach-Object {
        if ($_ -match '([+-]\d+[.,]\d+)s\s*$') {
            [Math]::Abs([double]($Matches[1] -replace ',', '.') * 1000)
        }
    })
    if ($LASTEXITCODE -eq 0 -and $offsets.Count -ge 3 -and
        ($offsets | Select-Object -Last 3 | Measure-Object -Maximum).Maximum -lt 50) {
        Write-Output 'Last three NTP samples within 50 ms. Continue monitoring drift.'
        return
    }
}
throw 'Settings applied. Clock accuracy still unconfirmed after two polling intervals.'
