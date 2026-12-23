# Standalone Windows NTP clients only. Defaults to a read-only preview.
[CmdletBinding(SupportsShouldProcess)]
param([switch]$Apply)
$ErrorActionPreference = 'Stop'
$root = 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time'
$config = "$root\Config"
$client = "$root\TimeProviders\NtpClient"
$peer = Get-ItemProperty -LiteralPath "$root\Parameters"
$oldMin = (Get-ItemProperty -LiteralPath $config).MinPollInterval
$oldSpecial = (Get-ItemProperty -LiteralPath $client).SpecialPollInterval
if ((Get-CimInstance Win32_ComputerSystem).PartOfDomain -or
    (Test-Path -LiteralPath 'HKLM:\SOFTWARE\Policies\Microsoft\W32Time') -or
    $peer.Type -ne 'NTP' -or $peer.NtpServer.Trim() -ne 'time.windows.com,0x9' -or
    (Get-ItemProperty -LiteralPath $client).Enabled -ne 1 -or
    (Get-Service W32Time).Status -ne 'Running') {
    throw 'Unsupported or managed time configuration. No change.'
}
if (!(($oldMin -eq 10 -and $oldSpecial -eq 32768) -or
      ($oldMin -eq 8 -and $oldSpecial -eq 300) -or
      ($oldMin -eq 6 -and $oldSpecial -eq 128))) {
    throw 'Unexpected poll settings. No change.'
}
Write-Output "Windows Time MinPollInterval $oldMin -> 6, SpecialPollInterval $oldSpecial -> 128 seconds. Same NTP source."
if (!$Apply -or !$PSCmdlet.ShouldProcess('Windows Time','Update polling and request resynchronization')) { return }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
if (!([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Administrator approval required. No change.'
}
$tool = Join-Path $env:SystemRoot 'System32\w32tm.exe'
if ($oldMin -ne 6) {
    try {
        Set-ItemProperty -LiteralPath $config -Name MinPollInterval -Value 6
        Set-ItemProperty -LiteralPath $client -Name SpecialPollInterval -Value 128
        & $tool /config /update
        if ($LASTEXITCODE -ne 0) { throw 'Windows Time rejected the polling change.' }
    } catch {
        Set-ItemProperty -LiteralPath $config -Name MinPollInterval -Value $oldMin
        Set-ItemProperty -LiteralPath $client -Name SpecialPollInterval -Value $oldSpecial
        & $tool /config /update
        throw
    }
}
& $tool /resync /rediscover
if ($LASTEXITCODE -ne 0) { throw 'Poll settings applied but Windows Time resync failed. Check NTP connectivity.' }
& $tool /query /status
if ($LASTEXITCODE -ne 0) { throw 'Unable to read Windows Time status.' }
