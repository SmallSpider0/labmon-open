# labmon 命令行一键安装脚本（Windows PowerShell）
# 用法：
#   & ([scriptblock]::Create((irm https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.ps1))) -Url <看板地址> [-CaFile <路径>] [-PublicUrl <地址>] [-Repo <git地址>]
[CmdletBinding()]
param(
    [string]$Url = "",
    [string]$CaFile = "",
    [string]$PublicUrl = "",
    [string]$Repo = "https://github.com/SmallSpider0/labmon-open.git",
    [string]$Python = ""
)

$ErrorActionPreference = "Stop"
$DefaultRepo = "https://github.com/SmallSpider0/labmon-open.git"
$DefaultZip = "https://github.com/SmallSpider0/labmon-open/archive/refs/heads/main.zip"

function Find-Python311 {
    $candidates = @()
    if ($Python) { $candidates += ,@($Python) }
    $candidates += ,@("py", "-3.13")
    $candidates += ,@("py", "-3.12")
    $candidates += ,@("py", "-3.11")
    $candidates += ,@("python")
    $candidates += ,@("python3")

    foreach ($cand in $candidates) {
        $exe = $cand[0]
        $prefix = @()
        if ($cand.Count -gt 1) { $prefix = $cand[1..($cand.Count - 1)] }
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        try {
            & $exe @prefix -c "import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)" 2>$null
            if ($LASTEXITCODE -eq 0) {
                return ,$cand
            }
        } catch {
            continue
        }
    }
    return $null
}

$PyCmd = Find-Python311
if (-not $PyCmd) {
    throw "[labmon] 需要 Python 3.11 或更新版本。请安装 Python 3.11+ 或通过 -Python 指定路径后重试。"
}
$PyExe = $PyCmd[0]
$PyArgs = @()
if ($PyCmd.Count -gt 1) { $PyArgs = $PyCmd[1..($PyCmd.Count - 1)] }

$LocalApp = if ($env:LOCALAPPDATA) { $env:LOCALAPPDATA } else { Join-Path $env:USERPROFILE "AppData\Local" }
$DataRoot = Join-Path $LocalApp "labmon"
$VenvDir = Join-Path $DataRoot "venv"
$SrcDir = Join-Path $DataRoot "src"
New-Item -ItemType Directory -Force -Path $DataRoot | Out-Null

Write-Host "[labmon] 准备源码（来源：$Repo）..."
if ((Test-Path -LiteralPath $Repo -PathType Container) -and (Test-Path -LiteralPath (Join-Path $Repo "pyproject.toml"))) {
    if (Test-Path -LiteralPath $SrcDir) { Remove-Item -Recurse -Force -LiteralPath $SrcDir }
    Copy-Item -Recurse -Force -LiteralPath $Repo -Destination $SrcDir
} elseif (Get-Command git -ErrorAction SilentlyContinue) {
    if (Test-Path -LiteralPath (Join-Path $SrcDir ".git")) {
        try {
            & git -C $SrcDir remote set-url origin $Repo 2>$null
            & git -C $SrcDir fetch --depth 1 origin main 2>$null
            if ($LASTEXITCODE -ne 0) { throw "fetch failed" }
            & git -C $SrcDir reset --hard FETCH_HEAD 2>$null
            if ($LASTEXITCODE -ne 0) { throw "reset failed" }
        } catch {
            Remove-Item -Recurse -Force -LiteralPath $SrcDir
            & git clone --depth 1 $Repo $SrcDir
            if ($LASTEXITCODE -ne 0) { throw "[labmon] git clone 失败" }
        }
    } else {
        if (Test-Path -LiteralPath $SrcDir) { Remove-Item -Recurse -Force -LiteralPath $SrcDir }
        & git clone --depth 1 $Repo $SrcDir
        if ($LASTEXITCODE -ne 0) { throw "[labmon] git clone 失败" }
    }
} elseif ($Repo -eq $DefaultRepo) {
    $TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("labmon-install-" + [System.Guid]::NewGuid().ToString("N"))
    New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
    try {
        $ZipPath = Join-Path $TmpDir "labmon.zip"
        Invoke-WebRequest -Uri $DefaultZip -OutFile $ZipPath -UseBasicParsing
        Expand-Archive -Path $ZipPath -DestinationPath $TmpDir -Force
        $Extracted = Get-ChildItem -Path $TmpDir -Directory | Select-Object -First 1
        if (-not $Extracted) { throw "[labmon] 解压源码包失败" }
        if (Test-Path -LiteralPath $SrcDir) { Remove-Item -Recurse -Force -LiteralPath $SrcDir }
        Move-Item -Path $Extracted.FullName -Destination $SrcDir
    } finally {
        Remove-Item -Recurse -Force -LiteralPath $TmpDir -ErrorAction SilentlyContinue
    }
} else {
    throw "[labmon] 未检测到 git，无法克隆 $Repo；请先安装 git 后重试。"
}

$VenvPy = Join-Path $VenvDir "Scripts\python.exe"
$VenvScripts = Join-Path $VenvDir "Scripts"
$LabmonExe = Join-Path $VenvScripts "labmon.exe"

if (-not (Test-Path -LiteralPath $VenvPy)) {
    Write-Host "[labmon] 创建独立虚拟环境：$VenvDir"
    & $PyExe @PyArgs -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) { throw "[labmon] 创建虚拟环境失败" }
}

Write-Host "[labmon] 安装 labmon 到独立虚拟环境..."
& $VenvPy -m pip install --no-deps --upgrade --quiet $SrcDir
if ($LASTEXITCODE -ne 0) { throw "[labmon] pip 安装失败" }
if (-not (Test-Path -LiteralPath $LabmonExe)) {
    throw "[labmon] 安装异常：未找到 $LabmonExe"
}

# 将 venv\Scripts 加入用户 PATH（若尚未在其中）
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
$PathEntries = @()
if ($UserPath) {
    $PathEntries = $UserPath.Split(";") | Where-Object { $_ -and $_.Trim() -ne "" }
}
$NormTarget = $VenvScripts.TrimEnd("\").ToLowerInvariant()
$HasPath = $false
foreach ($p in $PathEntries) {
    if ($p.Trim().TrimEnd("\").ToLowerInvariant() -eq $NormTarget) {
        $HasPath = $true
        break
    }
}
if (-not $HasPath) {
    $NewUserPath = if ($UserPath) { "$VenvScripts;$UserPath" } else { $VenvScripts }
    [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
    Write-Host "[labmon] 已将 $VenvScripts 加入用户 PATH（新开终端生效）。"
}
if (($env:Path -split ";") -notcontains $VenvScripts) {
    $env:Path = "$VenvScripts;$env:Path"
}

# 同步 skill 并安全写入/增量更新 client.toml（与 labmon/client.py 的 ~/.config/labmon/client.toml 路径 100% 一致）
$PyHelper = @'
import hashlib
import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

src_dir = Path(sys.argv[1]).resolve()
data_root = Path(sys.argv[2]).resolve()
board_url = sys.argv[3].strip()
public_url = sys.argv[4].strip()
ca_file = sys.argv[5].strip()

def link_or_copy(dst: Path, src: Path):
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        dst.symlink_to(src, target_is_directory=True)
        return "软链"
    except OSError:
        shutil.copytree(src, dst)
        return "复制"

def sync_skills():
    skill_src = src_dir / "skills" / "lab-experiments"
    if not (skill_src / "SKILL.md").is_file():
        return
    fixed = data_root / "skills" / "lab-experiments"
    fixed.parent.mkdir(parents=True, exist_ok=True)
    if os.path.lexists(fixed):
        if fixed.is_symlink():
            if fixed.readlink() != skill_src:
                fixed.unlink()
                link_or_copy(fixed, skill_src)
        elif fixed.is_dir():
            shutil.rmtree(fixed)
            link_or_copy(fixed, skill_src)
    else:
        link_or_copy(fixed, skill_src)
    home = Path.home()
    entries = []
    if (home / ".claude").is_dir():
        entries.append(home / ".claude" / "skills" / "lab-experiments")
    codex = home / ".codex" / "skills" / "lab-experiments"
    if os.path.lexists(codex):
        entries.append(codex)
    elif (home / ".agents").is_dir() or (home / ".codex").is_dir():
        entries.append(home / ".agents" / "skills" / "lab-experiments")
    if (home / ".gemini").is_dir():
        entries.append(home / ".gemini" / "config" / "skills" / "lab-experiments")
    for e in entries:
        if e.is_symlink() and e.exists() and e.readlink() == fixed:
            continue
        if e.is_symlink() and not e.exists():
            e.unlink()
            mode = link_or_copy(e, fixed)
            print(f"[labmon] 已修复断链 skill 入口（{mode}）：{e}")
            continue
        if os.path.lexists(e):
            print(f"[labmon] 提示：{e} 已存在其他配置，未覆盖。")
            continue
        mode = link_or_copy(e, fixed)
        print(f"[labmon] 已同步 skill 入口（{mode}）：{e}")

def norm_url(u: str) -> str:
    return u.strip().rstrip("/")

def update_client_toml():
    if not board_url and not public_url:
        return
    for label, u in (("-Url", board_url), ("-PublicUrl", public_url)):
        if u and not u.startswith(("http://", "https://")):
            sys.exit(f"[labmon] {label} 须以 http:// 或 https:// 开头：{u}")
    conf_path = Path(os.environ.get("LABMON_CLIENT") or "~/.config/labmon/client.toml").expanduser()
    conf_path.parent.mkdir(parents=True, exist_ok=True)
    ca_dest = None
    if ca_file:
        src_ca = Path(ca_file).expanduser()
        if not src_ca.is_file():
            sys.exit(f"[labmon] 找不到 CA 证书文件：{src_ca}")
        pem = src_ca.read_bytes()
        if b"PRIVATE KEY" in pem or b"-----BEGIN CERTIFICATE-----" not in pem:
            sys.exit("[labmon] -CaFile 须为 PEM 公钥证书（不含私钥）")
        ca_dir = conf_path.parent / "ca"
        ca_dir.mkdir(parents=True, exist_ok=True)
        ca_name = f"labmon-ca-{hashlib.sha256(pem).hexdigest()[:16]}.crt"
        ca_dest = ca_dir / ca_name
        ca_dest.write_bytes(pem)
        print(f"[labmon] 已保存 CA 公钥证书：{ca_dest}")

    new_items = []
    if board_url:
        new_items.append((norm_url(board_url), str(ca_dest) if (ca_dest and board_url.startswith("https://")) else None))
    if public_url and norm_url(public_url).lower() != norm_url(board_url).lower():
        new_items.append((norm_url(public_url), None))

    if not conf_path.exists():
        lines = ["# labmon 命令行看板配置（由 install.ps1 生成）"]
        for i, (u, ca_p) in enumerate(new_items):
            if i:
                lines.append("")
            lines += ["[[servers]]", f"url = {json.dumps(u)}"]
            if ca_p:
                lines.append(f"ca = {json.dumps(ca_p)}")
        text = "\n".join(lines) + "\n"
        tmp = conf_path.with_name(conf_path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(conf_path)
        print(f"[labmon] 已写入客户端配置：{conf_path}")
        return

    raw = conf_path.read_text(encoding="utf-8")
    try:
        parsed = tomllib.loads(raw)
    except tomllib.TOMLDecodeError as exc:
        sys.exit(f"[labmon] 现有配置 {conf_path} 解析失败（未改动）：{exc}")
    existing = parsed.get("servers") or []
    existing_urls = {norm_url(str(s.get("url") or "")).lower() for s in existing if isinstance(s, dict)}
    add_blocks = []
    for u, ca_p in new_items:
        if u.lower() in existing_urls:
            if ca_p:
                print(f"[labmon] 提示：{conf_path} 已包含 {u}；如需启用新 CA，请确认该段 ca = {json.dumps(ca_p)}")
            else:
                print(f"[labmon] 客户端配置已包含 {u}，保留现有配置（未覆盖证书/私钥）。")
            continue
        blk = ["[[servers]]", f"url = {json.dumps(u)}"]
        if ca_p:
            blk.append(f"ca = {json.dumps(ca_p)}")
        add_blocks.append("\n".join(blk))
    if not add_blocks:
        return
    bak = conf_path.with_name(conf_path.name + ".bak")
    shutil.copy2(conf_path, bak)
    merged = raw.rstrip("\n") + "\n\n" + "\n\n".join(add_blocks) + "\n"
    tmp = conf_path.with_name(conf_path.name + ".tmp")
    tmp.write_text(merged, encoding="utf-8")
    tmp.replace(conf_path)
    print(f"[labmon] 已增量更新客户端配置：{conf_path}（原配置已备份至 {bak}，未覆盖已有条目）")

sync_skills()
update_client_toml()
'@

& $VenvPy -c $PyHelper $SrcDir $DataRoot $Url $PublicUrl $CaFile
if ($LASTEXITCODE -ne 0) { throw "[labmon] 写入配置或同步 skill 失败" }

try { & $LabmonExe skill sync 2>$null | Out-Null } catch {}
& $LabmonExe --version
try { & $LabmonExe skill status } catch {}

Write-Host "[labmon] 安装完成。下一步请在终端手动运行：labmon login"
