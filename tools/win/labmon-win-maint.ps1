# 固定的 SYSTEM 任务。入口不接收参数。只在已授权的宿主上安装。
$ErrorActionPreference = 'Stop'
$root = 'C:\ProgramData\labmon-maint'
$active = "$root\state\active.json"
$consumed = "$root\state\consumed.json"
$ux = 'HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UX\Settings'
function Get-Epoch { [DateTimeOffset]::UtcNow.ToUnixTimeSeconds() }
function Get-Boot { ([DateTimeOffset](Get-CimInstance Win32_OperatingSystem).LastBootUpTime).ToUnixTimeSeconds() }
function Test-Pending {
  (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\WindowsUpdate\Auto Update\RebootRequired') -or
  (Test-Path 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Component Based Servicing\RebootPending') -or
  (New-Object -ComObject Microsoft.Update.SystemInfo).RebootRequired
}
function Test-ConsoleUserName([string]$Name) {
  # \z 连末尾换行也拒绝。安装和读取共用同一规则。
  return ($Name -cmatch '^[A-Za-z0-9._-]{1,64}\z' -and
    $Name -notin @('administrator','system','local service','network service','trustedinstaller'))
}
function Get-AllowConsoleUser {
  try {
    $path = Join-Path $root 'state/allow_console_user.txt'
    if (![IO.File]::Exists($path)) { return '' }
    $bytes = [IO.File]::ReadAllBytes($path)
    $name = [Text.UTF8Encoding]::new($false,$true).GetString($bytes)
    if (Test-ConsoleUserName $name) { return $name }
  } catch { return '' }
  return ''
}
function Get-ConsoleIdleSeconds {
  # SYSTEM 在会话 0 中运行，必须向 WTS 查询物理控制台。
  try {
    if (!('LabmonConsole' -as [type])) {
      Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;

public static class LabmonConsole {
    [DllImport("kernel32.dll")]
    static extern uint WTSGetActiveConsoleSessionId();
    [DllImport("wtsapi32.dll", ExactSpelling = true)]
    static extern bool WTSQuerySessionInformationW(IntPtr server, uint session, int infoClass,
                                                   out IntPtr buffer, out uint bytes);
    [DllImport("wtsapi32.dll")]
    static extern void WTSFreeMemory(IntPtr buffer);

    // wtsapi32.h 的 WTSSessionInfo。x64 下共 216 字节，五个时间从偏移 176 开始。
    [StructLayout(LayoutKind.Sequential, CharSet = CharSet.Unicode, Pack = 8)]
    struct WTSINFOW {
        public int State;
        public uint SessionId, IncomingBytes, OutgoingBytes, IncomingFrames, OutgoingFrames;
        public uint IncomingCompressedBytes, OutgoingCompressedBytes;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 32)] public string WinStationName;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 17)] public string Domain;
        [MarshalAs(UnmanagedType.ByValTStr, SizeConst = 21)] public string UserName;
        public long ConnectTime, DisconnectTime, LastInputTime, LogonTime, CurrentTime;
    }

    public static long IdleSeconds() {
        const int WTSSessionInfo = 24;
        uint id = WTSGetActiveConsoleSessionId();
        if (id == 0xFFFFFFFF) return -1;
        IntPtr buffer = IntPtr.Zero;
        try {
            uint bytes;
            if (!WTSQuerySessionInformationW(IntPtr.Zero, id, WTSSessionInfo, out buffer, out bytes)
                || buffer == IntPtr.Zero || bytes < Marshal.SizeOf(typeof(WTSINFOW))) return -1;
            WTSINFOW info = (WTSINFOW)Marshal.PtrToStructure(buffer, typeof(WTSINFOW));
            if (info.SessionId != id || info.State != 0 || info.CurrentTime <= 0) return -1;
            long start = info.LastInputTime == 0 ? info.LogonTime : info.LastInputTime;
            if (start <= 0 || start > info.CurrentTime) return -1;
            return (info.CurrentTime - start) / 10000000;
        } finally {
            if (buffer != IntPtr.Zero) WTSFreeMemory(buffer);
        }
    }
}
'@
    }
    return [LabmonConsole]::IdleSeconds()
  } catch { return -1 }
}
function Assert-Unattended {
  # 注销后可能残留空会话。任何仍有进程的远程会话都阻止维护。
  foreach ($session in Get-CimInstance Win32_LogonSession -Filter 'LogonType=10') {
    if (Get-CimAssociatedInstance -InputObject $session -ResultClassName Win32_Process -ErrorAction Stop) {
      throw 'interactive session active'
    }
  }
  $user = (Get-CimInstance Win32_ComputerSystem).UserName
  $allow = Get-AllowConsoleUser
  if (!$allow) {
    if ($user -or (Get-Process -Name explorer -ErrorAction SilentlyContinue)) { throw 'interactive session active' }
    return
  }
  if ($user -and ![string]::Equals(($user -replace '^[^\\]+\\',''),$allow,[StringComparison]::OrdinalIgnoreCase)) {
    throw 'interactive session active'
  }
  $explorers = @(Get-CimInstance Win32_Process -Filter "Name='explorer.exe'")
  foreach ($process in $explorers) {
    try { $owner = Invoke-CimMethod -InputObject $process -MethodName GetOwner -ErrorAction Stop }
    catch { throw 'interactive session active' }
    if ($owner.ReturnValue -ne 0 -or ![string]::Equals($owner.User,$allow,[StringComparison]::OrdinalIgnoreCase)) {
      throw 'interactive session active'
    }
  }
  if (($user -or $explorers.Count) -and (Get-ConsoleIdleSeconds) -lt 1800) { throw 'interactive session active' }
}
function Write-Record($Path, $Data) {
  $tmp = $Path + '.tmp'
  [IO.File]::WriteAllText($tmp,(ConvertTo-Json -InputObject $Data -Compress -Depth 5),[Text.UTF8Encoding]::new($false))
  if ([IO.File]::Exists($Path)) { [IO.File]::Replace($tmp,$Path,[System.Management.Automation.Language.NullString]::Value) }
  else { [IO.File]::Move($tmp,$Path) }
}
function Read-Inbox($Name) {
  $path = Join-Path "$root\inbox" $Name
  if (!(Test-Path -LiteralPath $path)) { return '' }
  $f = Get-Item -Force -LiteralPath $path
  if ($f.PSIsContainer -or $f.Length -gt 512 -or ($f.Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'invalid' }
  $stream = [IO.File]::OpenRead($path)
  try {
    if ($stream.Length -gt 512) { throw 'invalid' }
    $buf = New-Object byte[] 513
    $n = $stream.Read($buf,0,513)
    if ($n -ne $stream.Length) { throw 'invalid' }
    [Text.Encoding]::ASCII.GetString($buf,0,$n)
  } finally { $stream.Dispose() }
}
function Read-Request($Text) {
  # 只认看板生成的规范 JSON。拒绝重复键、额外字段、转义和类型转换。
  $pattern = '\A\{"action":"(install_and_reboot|refresh_pause)","nonce":"[a-f0-9]{32}","expires_at":[1-9][0-9]{9},"exclude_drivers":true,"pause_days":35\}\z'
  if ($Text -cnotmatch $pattern) { throw 'invalid' }
  $r = ConvertFrom-Json -InputObject $Text
  if ($r.expires_at -gt (Get-Epoch) + 300) { throw 'invalid' }
  return $r
}
function Publish-Capability {
  $boot = Get-Boot
  $path = Join-Path $root 'state/boot_probe.json'
  $saved = $null
  if ([IO.File]::Exists($path)) {
    $saved = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($path))
  }
  if ($saved.boot -ne $boot -or $saved.probe -isnot [string] -or $saved.probe -cnotmatch '\A[0-9a-f]{32}\z') {
    $bytes = [byte[]]::new(16)
    $rng = [Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    $saved = @{boot=$boot; probe=[BitConverter]::ToString($bytes).Replace('-','').ToLowerInvariant()}
    Write-Record $path $saved
  }
  Write-Record (Join-Path $root 'outbox/capability.json') @{
    version=1; host=[IO.File]::ReadAllText((Join-Path $root 'state/host.txt')); name=$env:COMPUTERNAME; boot=$boot; at=(Get-Epoch); probe=$saved.probe
  }
}
function Save-Phase($Tx, $Phase) {
  $Tx.phase = $Phase
  $terminal = $Phase -in @('completed','expired','failed')
  if ($terminal) { $Tx.finished_at = Get-Epoch }
  Write-Record $active $Tx
  Write-Record "$root\outbox\result.json" $Tx
  if ($terminal) { [IO.File]::Delete($active) }
}
function Test-AllowedUpdate($Update) {
  if ($Update.Type -ne 1 -or $Update.BrowseOnly -or $Update.IsBeta -or
      $Update.Title -match 'Preview|预览|Feature update|功能更新') { return $false }
  foreach ($cat in $Update.Categories) {
    if ($cat.CategoryID -eq '3689BDC8-B205-4AF4-8D4A-A63924C5E9D5') { return $false }
  }
  if (!$Update.EulaAccepted -or $Update.InstallationBehavior.CanRequestUserInput) { throw 'interactive' }
  return $true
}
function Assert-Result($Result, $Count, $Tx, $ErrorCode) {
  $errors = 0
  for ($i=0; $i -lt $Count; $i++) {
    $item = $Result.GetUpdateResult($i)
    if ($item.ResultCode -ne 2 -or $item.HResult -ne 0) { $errors++ }
  }
  $Tx.failed = $errors
  if ($ErrorCode -eq 'install_failed') {
    $Tx.installed = $Count - $errors
    $Tx.reboot_required = [bool]$Result.RebootRequired
  }
  if ($errors -or $Result.ResultCode -ne 2 -or $Result.HResult -ne 0) { throw $ErrorCode }
}
function Install-Software($Tx) {
  Save-Phase $Tx 'searching'
  $session = New-Object -ComObject Microsoft.Update.Session
  $searcher = $session.CreateUpdateSearcher()
  $searcher.Online = $true
  $search = $searcher.Search("IsInstalled=0 and IsHidden=0 and Type='Software'")
  if ($search.ResultCode -ne 2 -or $search.Warnings.Count) { throw 'scan_incomplete' }
  $updates = New-Object -ComObject Microsoft.Update.UpdateColl
  $Tx.found = $search.Updates.Count
  foreach ($u in $search.Updates) {
    if (Test-AllowedUpdate $u) { $null = $updates.Add($u) } else { $Tx.skipped++ }
  }
  if (!$updates.Count) {
    if ((Get-ItemProperty $ux).PauseUpdatesExpiryTime -and
        [DateTimeOffset]::Parse((Get-ItemProperty $ux).PauseUpdatesExpiryTime) -gt [DateTimeOffset]::UtcNow) {
      throw 'scan_incomplete'
    }
    return
  }
  Save-Phase $Tx 'downloading'
  $downloader = $session.CreateUpdateDownloader()
  $downloader.Updates = $updates
  Assert-Result ($downloader.Download()) $updates.Count $Tx 'download_failed'
  foreach ($u in $updates) { if (!$u.IsDownloaded) { throw 'download_failed' } }
  Assert-Unattended
  Save-Phase $Tx 'installing'
  $installer = $session.CreateUpdateInstaller()
  $installer.Updates = $updates
  $installer.AllowSourcePrompts = $false
  $installer.ForceQuiet = $true
  Assert-Result ($installer.Install()) $updates.Count $Tx 'install_failed'
}
function Set-LabmonUpdatePause($Tx) {
  $policy = 'HKLM:\SOFTWARE\Policies\Microsoft\Windows\WindowsUpdate'
  if ((Test-Path $policy) -and ((Get-Item $policy).Property -match 'Pause|Defer|TargetRelease')) { throw 'policy_managed' }
  $now = [DateTimeOffset]::UtcNow
  $end = $now.AddDays(35)
  $fmt = "yyyy-MM-ddTHH:mm:ss'Z'"
  $a = $now.ToString($fmt,[Globalization.CultureInfo]::InvariantCulture)
  $b = $end.ToString($fmt,[Globalization.CultureInfo]::InvariantCulture)
  $values = @{FlightSettingsMaxPauseDays=35; PauseUpdatesStartTime=$a; PauseUpdatesExpiryTime=$b
              PauseFeatureUpdatesStartTime=$a; PauseFeatureUpdatesEndTime=$b
              PauseQualityUpdatesStartTime=$a; PauseQualityUpdatesEndTime=$b}
  foreach ($k in $values.Keys) {
    $kind = if ($k -eq 'FlightSettingsMaxPauseDays') { 'DWord' } else { 'String' }
    New-ItemProperty -LiteralPath $ux -Name $k -Value $values[$k] -PropertyType $kind -Force | Out-Null
  }
  $read = Get-Item -LiteralPath $ux
  foreach ($k in $values.Keys) {
    $kind = if ($k -eq 'FlightSettingsMaxPauseDays') { 'DWord' } else { 'String' }
    if ($read.GetValue($k) -cne $values[$k] -or $read.GetValueKind($k).ToString() -ne $kind) { throw 'pause_unverified' }
  }
  $Tx.pause_until = $end.ToUnixTimeSeconds()
  $effective = 'HKLM:\SOFTWARE\Microsoft\WindowsUpdate\UpdatePolicy\Settings'
  if (Test-Path $effective) {
    $status = Get-ItemProperty $effective
    $Tx.pause_verified = ($status.PausedFeatureStatus -eq 1 -and $status.PausedQualityStatus -eq 1)
  }
  if (!$Tx.pause_verified) { $Tx.error = 'pause_unverified' }
}
function Complete-Update($Tx) {
  if (Test-Pending) { throw 'pending' }
  try { Set-LabmonUpdatePause $Tx } catch {
    $Tx.error = if ($_.Exception.Message -eq 'policy_managed') { 'policy_managed' } else { 'pause_unverified' }
  }
  Save-Phase $Tx 'completed'
}
function Wait-ForStop($Tx) {
  Save-Phase $Tx 'reboot_required'
  $end = (Get-Epoch) + 480
  while ((Get-Epoch) -lt $end) {
    Publish-Capability
    $ack = Read-Inbox 'stopped.json'
    if ($ack -cmatch '\A\{"nonce":"([a-f0-9]{32})","expires_at":([0-9]{10})\}\z') {
      $expires = [long]$Matches[2]
      if ($Matches[1] -ceq $Tx.nonce -and $expires -gt (Get-Epoch) -and $expires -le (Get-Epoch) + 60) {
        Assert-Unattended
        if ((Get-Boot) -ne $Tx.old_boot -or (Get-Epoch) -ge $expires) { throw 'stop_timeout' }
        Save-Phase $Tx 'rebooting'
        Restart-Computer -Force
        return
      }
    }
    Start-Sleep -Seconds 5
  }
  throw 'stop_timeout'
}
function Resume-Transaction($Tx) {
  if ($Tx.phase -in @('completed','failed','expired')) { Save-Phase $Tx $Tx.phase; return }
  if ($Tx.phase -ne 'rebooting') { throw 'interrupted' }
  $Tx.new_boot = Get-Boot
  if ($Tx.new_boot -le $Tx.old_boot) {
    if ((Get-Epoch) -gt $Tx.started_at + 10800) { throw 'reboot_failed' }
    return
  }
  Save-Phase $Tx 'post_boot'
  Complete-Update $Tx
}
function Read-Consumed {
  if (Test-Path $consumed) {
    $items = (ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($consumed))).tickets
    if ($items -isnot [array]) { throw 'invalid' }
    $items
  }
}
function Claim-Request($Request) {
  $cutoff = (Get-Epoch) - 86400
  $seen = @(Read-Consumed | Where-Object { $_.expires_at -gt $cutoff })
  if ($seen.nonce -contains $Request.nonce -or $Request.expires_at -le $cutoff) { return $false }
  if ($seen.Count -ge 512) { throw 'invalid' }
  Write-Record $consumed @{tickets=($seen + @($Request))}
  return $true
}
function Invoke-Maintenance {
  Publish-Capability
  $tx = $null
  try {
    if (Test-Path $active) {
      $tx = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($active))
      Resume-Transaction $tx
      return
    }
    $text = Read-Inbox 'request.json'
    if (!$text) { return }
    $r = Read-Request $text
    if (!(Claim-Request $r)) { return }
    $tx = [ordered]@{nonce=$r.nonce; untouched=$true; phase='accepted'; started_at=(Get-Epoch); finished_at=$null
      old_boot=(Get-Boot); new_boot=$null; found=0; installed=0; failed=0; skipped=0; error=$null
      pause_verified=$false; pause_until=$null; reboot_required=$false}
    if ($r.expires_at -le (Get-Epoch) -or $r.expires_at - 300 -lt $tx.old_boot) { Save-Phase $tx 'expired'; return }
    Save-Phase $tx 'accepted'
    if ($r.action -ceq 'install_and_reboot') {
      Assert-Unattended
      $tx.untouched = $false
      if (!(Test-Pending)) { Install-Software $tx }
      if ($tx.reboot_required -or (Test-Pending)) {
        $tx.reboot_required = $true
        Wait-ForStop $tx
        return
      }
    }
    Complete-Update $tx
  } catch {
    if (!$tx) { throw }
    $why = $_.Exception.Message
    if ($why -eq 'interactive session active') { $why = 'interactive' }
    $tx.error = if ($why -in @('interactive','scan_incomplete','download_failed','install_failed','pending',
        'interrupted','stop_timeout','reboot_failed')) { $why } else { 'executor_failed' }
    Save-Phase $tx 'failed'
  }
}

if ($MyInvocation.InvocationName -ne '.') {
  if ($args.Count -or ![Security.Principal.WindowsIdentity]::GetCurrent().IsSystem) { throw '仅允许运行固定 SYSTEM 任务' }
  $lock = [IO.File]::Open("$root\state\run.lock",'OpenOrCreate','ReadWrite','None')
  try { Invoke-Maintenance } finally { $lock.Dispose() }
}
