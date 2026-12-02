# labmon 命令行一键安装脚本（Windows PowerShell）
# 复用仓库唯一的 dist.wheel + dist.install_wheel 流程，完整保留提交标识、skill 同步与 labmon update / wait 自动更新能力。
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

if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
    throw "[labmon] 未检测到 git。请先安装 Git for Windows 后重试。"
}

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("labmon-install-" + [System.Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Force -Path $TmpDir | Out-Null
$SrcDir = Join-Path $TmpDir "repo"

try {
    Write-Host "[labmon] 拉取仓库（${Repo}）..."
    & git clone --depth 1 --branch main $Repo $SrcDir
    if ($LASTEXITCODE -ne 0) { throw "[labmon] git clone 失败" }
    $Commit = (& git -C $SrcDir rev-parse HEAD).Trim()
    if ($LASTEXITCODE -ne 0 -or -not $Commit) { throw "[labmon] 无法读取提交号" }

    Write-Host "[labmon] 通过 dist.wheel / dist.install_wheel 安装到独立虚拟环境（提交 $($Commit.Substring(0, 7))）..."
    $PyHelper = @'
import hashlib
import json
import os
import shutil
import sys
import tomllib
from pathlib import Path

src_dir = Path(sys.argv[1]).resolve()
tmp_dir = Path(sys.argv[2]).resolve()
commit = sys.argv[3].strip()
board_url = sys.argv[4].strip()
public_url = sys.argv[5].strip()
ca_file = sys.argv[6].strip()

sys.path.insert(0, str(src_dir))
from labmon import dist

whl_name, whl_bytes, built_commit = dist.wheel(commit)
whl_path = tmp_dir / whl_name
whl_path.write_bytes(whl_bytes)
got = dist.install_wheel(whl_path, built_commit)
for note in got.notes:
    print(f"[labmon] {note}", file=sys.stderr)

def norm_url(u: str) -> str:
    return u.strip().rstrip("/")

if board_url or public_url:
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
        pem = dist.ca_cert(src_ca.read_bytes())
        ca_dir = conf_path.parent / "ca"
        ca_dir.mkdir(parents=True, exist_ok=True)
        ca_dest = ca_dir / f"labmon-ca-{hashlib.sha256(pem).hexdigest()[:16]}.crt"
        ca_dest.write_bytes(pem)
        print(f"[labmon] 已保存 CA 公钥证书：{ca_dest}", file=sys.stderr)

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
        tmp = conf_path.with_name(conf_path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        tmp.replace(conf_path)
        print(f"[labmon] 已写入客户端配置：{conf_path}", file=sys.stderr)
    else:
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
                    print(f"[labmon] 提示：{conf_path} 已包含 {u}；如需启用新 CA，请确认该段 ca = {json.dumps(ca_p)}", file=sys.stderr)
                else:
                    print(f"[labmon] 客户端配置已包含 {u}，保留现有配置（未覆盖证书/私钥）。", file=sys.stderr)
                continue
            blk = ["[[servers]]", f"url = {json.dumps(u)}"]
            if ca_p:
                blk.append(f"ca = {json.dumps(ca_p)}")
            add_blocks.append("\n".join(blk))
        if add_blocks:
            bak = conf_path.with_name(conf_path.name + ".bak")
            shutil.copy2(conf_path, bak)
            merged = raw.rstrip("\n") + "\n\n" + "\n\n".join(add_blocks) + "\n"
            tmp = conf_path.with_name(conf_path.name + ".tmp")
            tmp.write_text(merged, encoding="utf-8")
            tmp.replace(conf_path)
            print(f"[labmon] 已增量更新客户端配置：{conf_path}（原配置已备份至 {bak}，未覆盖已有条目）", file=sys.stderr)

(tmp_dir / "fixed_bin").write_text(str(got.fixed), encoding="utf-8")
'@

    & $PyExe @PyArgs -I -c $PyHelper $SrcDir $TmpDir $Commit $Url $PublicUrl $CaFile
    if ($LASTEXITCODE -ne 0) { throw "[labmon] 安装或写入配置失败" }
    $FixedCmd = (Get-Content -Raw -Encoding UTF8 (Join-Path $TmpDir "fixed_bin")).Trim()
    if (-not $FixedCmd) { throw "[labmon] 安装异常：未写入入口路径" }

    $BinDir = Split-Path -Parent $FixedCmd
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $PathEntries = @()
    if ($UserPath) {
        $PathEntries = $UserPath.Split(";") | Where-Object { $_ -and $_.Trim() -ne "" }
    }
    $NormTarget = $BinDir.TrimEnd("\").ToLowerInvariant()
    $HasPath = $false
    foreach ($p in $PathEntries) {
        if ($p.Trim().TrimEnd("\").ToLowerInvariant() -eq $NormTarget) {
            $HasPath = $true
            break
        }
    }
    if (-not $HasPath) {
        $NewUserPath = if ($UserPath) { "$BinDir;$UserPath" } else { $BinDir }
        [Environment]::SetEnvironmentVariable("Path", $NewUserPath, "User")
        Write-Host "[labmon] 已将 $BinDir 加入用户 PATH（新开终端生效）。"
    }
    if (($env:Path -split ";") -notcontains $BinDir) {
        $env:Path = "$BinDir;$env:Path"
    }

    & $FixedCmd skill sync
    & $FixedCmd --version

    Write-Host "[labmon] 安装完成。下一步请在终端手动运行：labmon login"
} finally {
    Remove-Item -Recurse -Force -LiteralPath $TmpDir -ErrorAction SilentlyContinue
}
