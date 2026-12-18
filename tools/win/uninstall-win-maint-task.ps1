#Requires -RunAsAdministrator
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\labmon-maint'
$task = Get-ScheduledTask -TaskName 'labmon-win-maint' -TaskPath '\'
if ($task.State -eq 'Running' -or (Test-Path "$root\state\active.json")) { throw '请等维护交易结束' }
$task | Disable-ScheduledTask | Out-Null
if ((Get-ScheduledTask -TaskName 'labmon-win-maint' -TaskPath '\').State -eq 'Running' -or
    (Test-Path "$root\state\active.json")) { throw '维护尚未完成，请核查任务' }
$task | Unregister-ScheduledTask -Confirm:$false
Write-Host '计划任务已卸载。保留维护目录及消费记录，核实无在途票据后再由管理员移走。'
