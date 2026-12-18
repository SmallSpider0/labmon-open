#Requires -RunAsAdministrator
param(
  [Parameter(Mandatory)][ValidatePattern('^[a-zA-Z0-9_.-]{1,64}$')][string]$HostId,
  [Parameter(Mandatory)][ValidatePattern('^S-1-5-21-[0-9-]+$')][string]$ServiceSid,
  [ValidatePattern('^(S-1-5-21-[0-9-]+)?$')][string]$WorkerSid = '',
  [string]$AllowConsoleUser = ''
)
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\labmon-maint'
$task = 'labmon-win-maint'
$trusted = @('S-1-5-18','S-1-5-32-544')
$svc = [Security.Principal.SecurityIdentifier]::new($ServiceSid)
$null = $svc.Translate([Security.Principal.NTAccount])
$worker = $null
if ($WorkerSid) {
  $worker = [Security.Principal.SecurityIdentifier]::new($WorkerSid)
  $null = $worker.Translate([Security.Principal.NTAccount])
}
if ((Test-Path -LiteralPath $root) -or (Get-ScheduledTask -TaskName $task -ErrorAction SilentlyContinue)) {
  throw '已有维护目录或任务，请先核对未结束交易和历史记录，卸载后再安装'
}
$src = Get-Item -LiteralPath (Join-Path $PSScriptRoot 'labmon-win-maint.ps1') -Force
if ($src.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '拒绝脚本链接' }

if ($AllowConsoleUser) {
  # 在子作用域加载执行器的校验函数，不启动维护。
  & {
    . $src.FullName
    if (!(Test-ConsoleUserName $AllowConsoleUser)) { throw '控制台账号无效或属于内置高权账号' }
  }
}

function New-ProtectedDirectory($Path, $Mode) {
  $acl = [Security.AccessControl.DirectorySecurity]::new()
  $acl.SetOwner([Security.Principal.SecurityIdentifier]::new($trusted[1]))
  $acl.SetAccessRuleProtection($true,$false)
  $both = [Security.AccessControl.InheritanceFlags]'ContainerInherit, ObjectInherit'
  foreach ($who in $trusted) {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new(
      [Security.Principal.SecurityIdentifier]::new($who),'FullControl',$both,'None','Allow'))
  }
  if ($Mode -ne 'private') {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($svc,'ReadAndExecute',$both,'None','Allow'))
  }
  if ($Mode -eq 'outbox' -and $worker) {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($worker,'ReadAndExecute',$both,'None','Allow'))
  }
  if ($Mode -eq 'inbox') {
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($svc,'CreateFiles','None','None','Allow'))
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($svc,'Modify','ObjectInherit','InheritOnly','Allow'))
  }
  # 用独占创建阻止接管既有路径，检查未授权子项后才写脚本。
  New-Item -ItemType Directory -Path $Path | Out-Null
  $item = Get-Item -LiteralPath $Path -Force
  if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) { throw '拒绝链接' }
  if ((Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value -notin
      ($trusted + [Security.Principal.WindowsIdentity]::GetCurrent().User.Value)) { throw '不可信所有者' }
  Set-Acl -LiteralPath $Path -AclObject $acl
  $check = Get-Acl -LiteralPath $Path
  if (!$check.AreAccessRulesProtected -or $check.GetOwner([Security.Principal.SecurityIdentifier]).Value -ne $trusted[1] -or
      (Get-ChildItem -LiteralPath $Path -Force)) { throw '目录权限或内容异常' }
}
New-ProtectedDirectory $root 'read'
New-ProtectedDirectory "$root\state" 'private'
New-ProtectedDirectory "$root\bin" 'read'
New-ProtectedDirectory "$root\outbox" 'outbox'
New-ProtectedDirectory "$root\inbox" 'inbox'
[IO.File]::WriteAllText("$root\state\host.txt",$HostId,[Text.Encoding]::ASCII)
$allowPath = "$root\state\allow_console_user.txt"
if ($AllowConsoleUser) {
  [IO.File]::WriteAllText($allowPath,$AllowConsoleUser,[Text.UTF8Encoding]::new($false))
} else {
  [IO.File]::Delete($allowPath)
}
# Windows PowerShell 5.1 依赖 BOM 识别中文。先在受保护的同一目录写完，再改名且不覆盖。
$scriptText = [IO.File]::ReadAllText($src.FullName,[Text.UTF8Encoding]::new($false,$true))
$tmp = Join-Path "$root\bin" ([IO.Path]::GetRandomFileName())
[IO.File]::WriteAllText($tmp,$scriptText,[Text.UTF8Encoding]::new($true))
[IO.File]::Move($tmp,"$root\bin\labmon-win-maint.ps1")
$action = New-ScheduledTaskAction -Execute "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -Argument '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File C:\ProgramData\labmon-maint\bin\labmon-win-maint.ps1'
$boot = New-ScheduledTaskTrigger -AtStartup
$every = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 3)
Register-ScheduledTask -TaskName $task -Action $action -Trigger @($boot,$every) -Principal $principal -Settings $settings | Out-Null
