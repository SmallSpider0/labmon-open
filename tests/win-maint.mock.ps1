# 离线模拟。只加载函数，替换注册表、系统查询、WUA、重启和文件边界。
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot '..\tools\win\labmon-win-maint.ps1')
function Assert-True($Value) { if (!$Value) { throw '模拟断言失败' } }
function Expect-Error($Code, [scriptblock]$Test) {
  try { & $Test } catch { if ($_.Exception.Message -eq $Code) { return }; throw }
  throw "未拒绝 $Code"
}
$store = @{}
$types = @{}
$mock = @{clock=1800000000; boot=1799000000; restarts=0; ack=''; phases=@(); policy=0; pending=$false}
function Get-Epoch { $mock.clock }
function Get-Boot { $mock.boot }
function Test-Pending { $mock.pending }
# 用临时目录验证真实心跳的落盘、复用和轮换。
& {
  $root = Join-Path ([IO.Path]::GetTempPath()) ([IO.Path]::GetRandomFileName())
  $initialBoot = $mock.boot
  try {
    [void][IO.Directory]::CreateDirectory((Join-Path $root 'state'))
    [void][IO.Directory]::CreateDirectory((Join-Path $root 'outbox'))
    [IO.File]::WriteAllText((Join-Path $root 'state/host.txt'),'local')
    $allowFile = Join-Path $root 'state/allow_console_user.txt'
    Assert-True ((Get-AllowConsoleUser) -eq '')
    foreach ($bad in @('Administrator','SYSTEM','TrustedInstaller','a\b','a@b',' printer','a b',"a`n",('a' * 65))) {
      [IO.File]::WriteAllText($allowFile,$bad)
      Assert-True ((Get-AllowConsoleUser) -eq '')
    }
    [IO.File]::WriteAllText($allowFile,'printer')
    Assert-True ((Get-AllowConsoleUser) -ceq 'printer')
    $file = Join-Path $root 'outbox/capability.json'
    Publish-Capability
    $first = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($file))
    Assert-True ($first.host -eq 'local' -and $first.probe -cmatch '^[0-9a-f]{32}$')
    Publish-Capability
    Assert-True ((ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($file))).probe -ceq $first.probe)
    $mock.boot++
    Publish-Capability
    $next = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($file))
    Assert-True ($next.boot -eq $mock.boot -and $next.probe -cne $first.probe)
  } finally {
    $mock.boot = $initialBoot
    [IO.Directory]::Delete($root,$true)
  }
}
function Publish-Capability {}
function Get-AllowConsoleUser { $mock.allow }
function Get-ConsoleIdleSeconds { $mock.idle }
function Invoke-CimMethod($InputObject,$MethodName,$ErrorAction) {
  Assert-True ($MethodName -eq 'GetOwner')
  if ($InputObject.fail) { throw '查询失败' }
  return $InputObject
}
function Get-CimInstance($ClassName,$Filter) {
  if ($ClassName -eq 'Win32_ComputerSystem') { return @{UserName=$mock.user} }
  if ($ClassName -eq 'Win32_Process') {
    Assert-True ($Filter -eq "Name='explorer.exe'")
    return $mock.owners
  }
  Assert-True ($ClassName -eq 'Win32_LogonSession' -and $Filter -eq 'LogonType=10')
  return $mock.sessions
}
function Get-Process($Name,$ErrorAction) {
  Assert-True ($Name -eq 'explorer')
  if ($mock.explorer) { @{Name='explorer'} }
}
function Get-CimAssociatedInstance($InputObject,$ResultClassName,$ErrorAction) {
  Assert-True ($ResultClassName -eq 'Win32_Process')
  if ($InputObject.busy) { @{ProcessId=123} }
}
Assert-Unattended
$mock.sessions = @(@{busy=$false})
Assert-Unattended
$mock.sessions += @{busy=$true}
Expect-Error 'interactive session active' { Assert-Unattended }
$mock.sessions = @()
$mock.user = 'demo'
Expect-Error 'interactive session active' { Assert-Unattended }
$mock.user = $null
$mock.explorer = $true
Expect-Error 'interactive session active' { Assert-Unattended }
$mock.explorer = $false
$mock.allow = 'printer'
$mock.user = 'HOST\Printer'
$mock.idle = 1800
$mock.owners = @(@{ReturnValue=0; User='PRINTER'})
Assert-Unattended
$mock.sessions = @(@{busy=$true})
Expect-Error 'interactive session active' { Assert-Unattended }
$mock.sessions = @()
$mock.user = 'HOST\other'
Expect-Error 'interactive session active' { Assert-Unattended }
$mock.user = $null
foreach ($idle in @(-1,1799)) {
  $mock.idle = $idle
  Expect-Error 'interactive session active' { Assert-Unattended }
}
$mock.idle = 1800
Assert-Unattended
foreach ($bad in @(@{ReturnValue=0; User='other'},@{ReturnValue=2; User='printer'},@{fail=$true})) {
  $mock.owners = @(@{ReturnValue=0; User='printer'},$bad)
  Expect-Error 'interactive session active' { Assert-Unattended }
}
$mock.owners = @()
$mock.allow = ''
function Read-Inbox($Name) { $mock.ack }
function Start-Sleep { param($Seconds) $mock.clock += $Seconds }
function Restart-Computer { param([switch]$Force) $mock.restarts++ }
function Save-Phase($Tx,$Phase) { $Tx.phase=$Phase; $mock.phases += $Phase }
function Test-Path($Path) { $Path -like '*UpdatePolicy\Settings' }
function Get-ItemProperty { @{PausedFeatureStatus=$mock.policy; PausedQualityStatus=$mock.policy} }
function New-ItemProperty {
  param($LiteralPath,$Name,$Value,$PropertyType,[switch]$Force)
  $store[$Name]=$Value
  $types[$Name]=$PropertyType
}
function Get-Item {
  param($LiteralPath)
  $obj = [pscustomobject]@{}
  $obj | Add-Member ScriptMethod GetValue {param($key) $store[$key]}
  $obj | Add-Member ScriptMethod GetValueKind {param($key) $types[$key]}
  return $obj
}
function New-Object { throw '不允许访问真实 COM' }

$request = '{"action":"install_and_reboot","nonce":"0123456789abcdef0123456789abcdef","expires_at":1800000300,"exclude_drivers":true,"pause_days":35}'
function Read-Consumed { $mock.seen }
function Write-Record($Path, $Data) { Assert-True ($Path -eq $consumed); $mock.seen = $Data.tickets }
Invoke-Maintenance
Assert-True ($mock.phases.Count -eq 0 -and $mock.restarts -eq 0)
$r = Read-Request $request
Assert-True (Claim-Request $r)
Assert-True (!(Claim-Request $r))
$mock.ack = $request.Replace('abcdef0123456789abcdef','abcdef0123456789abcde0').Replace('1800000300','1800000000')
Invoke-Maintenance
Assert-True ($mock.phases[-1] -eq 'expired')
$mock.ack = ''
Expect-Error 'invalid' { Read-Request ($request.Replace('35}', '35,"pause_days":35}')) }
Expect-Error 'invalid' { Read-Request ($request.Replace('true','false')) }
Expect-Error 'invalid' { Read-Request ($request.Replace('0300','0301')) }
$u = @{Type=2;EulaAccepted=$true;InstallationBehavior=@{CanRequestUserInput=$false}}
Assert-True (!(Test-AllowedUpdate $u))
$u.Type = 1
Assert-True (Test-AllowedUpdate $u)
foreach ($title in @('预览','功能更新')) {
  $u.Title = $title
  Assert-True (!(Test-AllowedUpdate $u))
}
$u.Title = ''
$u.EulaAccepted=$false
Expect-Error 'interactive' { Test-AllowedUpdate $u }
$u.EulaAccepted=$true
$u.InstallationBehavior.CanRequestUserInput=$true
Expect-Error 'interactive' { Test-AllowedUpdate $u }

$tx = @{nonce=$r.nonce;old_boot=$mock.boot;started_at=$mock.clock}
$result = [pscustomobject]@{ResultCode=3;HResult=1;RebootRequired=$true}
$result | Add-Member ScriptMethod GetUpdateResult {param($i) @{ResultCode=2+$i;HResult=$i}}
Expect-Error 'install_failed' { Assert-Result $result 2 $tx 'install_failed' }
Assert-True ($tx.failed -eq 1 -and $tx.installed -eq 1)
Set-LabmonUpdatePause $tx
Assert-True ($store.Count -eq 7 -and $types.FlightSettingsMaxPauseDays -eq 'DWord' -and !$tx.pause_verified)
Assert-True ($store.PauseUpdatesExpiryTime.EndsWith('Z') -and $store.PauseUpdatesExpiryTime -eq $store.PauseQualityUpdatesEndTime)
Expect-Error 'stop_timeout' { Wait-ForStop $tx }
Assert-True ($mock.restarts -eq 0)
$mock.ack = '{"nonce":"0123456789abcdef0123456789abcdef","expires_at":1800000540}'
Wait-ForStop $tx
Resume-Transaction $tx
Assert-True ($mock.restarts -eq 1)
$mock.boot=$mock.clock
$mock.policy=1
Resume-Transaction $tx
Assert-True ($tx.phase -eq 'completed' -and $tx.pause_verified -and $mock.restarts -eq 1)
$tx.phase='installing'
Expect-Error 'interrupted' { Resume-Transaction $tx }
