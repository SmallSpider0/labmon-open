<#
labmon：原生 Windows Worker / Agent 常驻计划任务卸载脚本（#403）。

  个人机（UserLogon）：
      powershell -NoProfile -ExecutionPolicy Bypass -File tools\win\uninstall-worker-task.ps1 -HostId win-pc
  固定服务器（MachineBoot，需“以管理员身份运行”）：
      powershell -NoProfile -ExecutionPolicy Bypass -File tools\win\uninstall-worker-task.ps1 -HostId lab-win-01 -Mode MachineBoot

仅停止并注销计划任务、通知 worker 优雅退出并可选删除生成的启动包装脚本；
绝不删除用户实验数据目录（projects/）或 worker_home 下的历史状态与用量记录。
#>
param(
  [Parameter(Mandatory = $true)]
  [string]$HostId,

  [ValidateSet('UserLogon', 'MachineBoot')]
  [string]$Mode = 'UserLogon',

  [string]$TaskName = '',
  [string]$DataRoot = '',
  [string]$WorkerHome = '',
  [string]$WrapperDir = '',
  [bool]$RemoveWrapper = $true
)

$ErrorActionPreference = 'Stop'

if ($HostId -notmatch '^[A-Za-z0-9_.-]{1,64}$') {
  throw "HostId 不合法：$HostId（仅允许字母、数字、_、.、-，长度 1-64）"
}
if (-not $TaskName) {
  $TaskName = "labmon-worker-$HostId"
}

$isMachine = ($Mode -eq 'MachineBoot')
if ($isMachine) {
  $id = [Security.Principal.WindowsIdentity]::GetCurrent()
  if (-not (New-Object Security.Principal.WindowsPrincipal $id).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'MachineBoot 模式卸载要用“以管理员身份运行”的 PowerShell 跑'
  }
  if (-not $DataRoot) { $DataRoot = 'C:\ProgramData\labmon\work' }
  if (-not $WrapperDir) { $WrapperDir = 'C:\ProgramData\labmon\worker' }
  if (-not $WorkerHome) { $WorkerHome = 'C:\ProgramData\labmon\runtime' }
} else {
  $baseLocal = Join-Path $env:LOCALAPPDATA 'labmon'
  if (-not $DataRoot) { $DataRoot = Join-Path $baseLocal 'work' }
  if (-not $WrapperDir) { $WrapperDir = Join-Path $baseLocal 'service' }
  if (-not $WorkerHome) { $WorkerHome = Join-Path $DataRoot 'labmon' }
}

# 先写 stopped / stop.req 触发 worker 优雅退出（detach Job Object，不误杀正在跑的训练任务）
$hostDir = Join-Path (Join-Path $WorkerHome 'hosts') $HostId
if (Test-Path -LiteralPath $hostDir -PathType Container) {
  $ts = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')
  Set-Content -LiteralPath (Join-Path $hostDir 'stopped') -Value "manual:$ts" -Encoding UTF8
  $pidFile = Join-Path $hostDir 'worker.pid'
  if (Test-Path -LiteralPath $pidFile -PathType Leaf) {
    $wpid = (Get-Content -LiteralPath $pidFile -Raw).Trim()
    if ($wpid -match '^\d+$') {
      Set-Content -LiteralPath (Join-Path $hostDir 'stop.req') -Value "$wpid stop" -Encoding UTF8
      Start-Sleep -Seconds 2
    }
  }
}

$existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existing) {
  try {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  } catch {
  }
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
  Write-Host "已卸载计划任务：$TaskName"
} else {
  Write-Host "未找到计划任务：$TaskName（跳过注销）"
}

$wrapperPath = Join-Path $WrapperDir ("run-worker-$HostId.ps1")
if ($RemoveWrapper -and (Test-Path -LiteralPath $wrapperPath -PathType Leaf)) {
  Remove-Item -LiteralPath $wrapperPath -Force
  Write-Host "已移除启动包装脚本：$wrapperPath"
}

Write-Host "卸载完成；实验数据目录 $DataRoot 与历史状态目录 $WorkerHome 均完整保留。"
