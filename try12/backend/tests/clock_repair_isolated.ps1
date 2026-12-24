# Run the production script against in-memory fakes only.
$ErrorActionPreference = "Stop"
$code = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot '../scripts/repair_windows_time.ps1')
$code = $code.Replace('[Security.Principal.WindowsIdentity]::GetCurrent()', '$null')
$code = $code.Replace('([Security.Principal.WindowsPrincipal]$identity).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)', '$true')
$code = $code.Replace('& $tool ', 'Invoke-FakeClock ')
if ($code -match '& \$tool|WindowsIdentity|WindowsPrincipal') { throw 'Unmocked clock call' }
$block = [scriptblock]::Create($code)
function Get-CimInstance { [pscustomobject]@{PartOfDomain=$managed} }
function Test-Path { param($LiteralPath) $false }
function Start-Sleep { param($Seconds) }
function Get-Service { [pscustomobject]@{Status='Running'} }
function Get-ItemProperty { param($LiteralPath) [pscustomobject]$values }
function Set-ItemProperty { param($LiteralPath,$Name,$Value) $values[$Name]=$Value }
function Invoke-FakeClock {
    $global:LASTEXITCODE = 0
    if ($args[0] -eq '/resync' -and $fail) { $global:LASTEXITCODE=1 }
    if ($args[0] -eq '/stripchart') { 1..5 | ForEach-Object { "11:00:00, +00.$($phase)s" } }
}
$values=@{MinPollInterval=6;MaxPollInterval=15;UpdateInterval=360000;FrequencyCorrectRate=4;
          SpecialPollInterval=128;Enabled=1;Type='NTP';NtpServer='time.windows.com,0x9'}
$phase='012'
$managed=$false
$fail=$false
& $block | Out-Null
if ($values.MaxPollInterval -ne 15) { throw 'Preview changed settings' }
$managed=$true
try { & $block -Apply; throw 'Domain guard missing' } catch { if ($_ -notmatch 'Unsupported') { throw } }
$managed=$false
$fail=$true
try { & $block -Apply | Out-Null; throw 'Expected sync failure' } catch { if ($_ -notmatch 'resync failed') { throw } }
if ($values.SpecialPollInterval -ne 128 -or $values.UpdateInterval -ne 360000 -or $values.MaxPollInterval -ne 15 -or $values.FrequencyCorrectRate -ne 4) { throw 'Rollback failed' }
$fail=$false
& $block -Apply | Out-Null
if ($values.SpecialPollInterval -ne 64 -or $values.UpdateInterval -ne 100 -or $values.MaxPollInterval -ne 6 -or $values.FrequencyCorrectRate -ne 2) { throw 'Unexpected output' }
$phase='250'
try { & $block -Apply | Out-Null; throw 'Bad drift accepted' } catch { if ($_ -notmatch 'accuracy still unconfirmed') { throw } }
$values.UpdateInterval=500
try { & $block -Apply; throw 'Unknown config accepted' } catch { if ($_ -notmatch 'Unexpected time settings') { throw } }
'6 simulated Windows time checks passed'
