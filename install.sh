#!/usr/bin/env bash
# labmon 命令行一键安装脚本（macOS / Linux / WSL2）
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.sh | bash -s -- --url <看板地址> [--ca-file <路径>] [--public-url <地址>] [--repo <git地址>]
set -euo pipefail

DEFAULT_REPO="https://github.com/SmallSpider0/labmon-open.git"
DEFAULT_TARBALL="https://github.com/SmallSpider0/labmon-open/archive/refs/heads/main.tar.gz"

REPO="$DEFAULT_REPO"
BOARD_URL=""
PUBLIC_URL=""
CA_FILE=""

usage() {
  cat <<'EOF'
用法：
  install.sh [--url <看板地址>] [--ca-file <内网CA公钥路径>] [--public-url <公网看板地址>] [--repo <仓库地址>]

选项：
  --url <URL>         写入或增量更新 ~/.config/labmon/client.toml 的看板根地址（支持 http/https）
  --ca-file <PATH>    内网自签 HTTPS 看板的 CA 公钥证书（PEM 格式，不含私钥），配合 --url 使用
  --public-url <URL>  可选：同时写入公网看板根地址作为备用入口
  --repo <GIT_URL>    覆盖安装源仓库地址（默认 https://github.com/SmallSpider0/labmon-open.git）
  -h, --help          显示此帮助
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --url)
      [ "$#" -ge 2 ] || { echo "[labmon] --url 需要一个参数" >&2; exit 2; }
      BOARD_URL="$2"
      shift 2
      ;;
    --url=*)
      BOARD_URL="${1#*=}"
      shift
      ;;
    --ca-file)
      [ "$#" -ge 2 ] || { echo "[labmon] --ca-file 需要一个参数" >&2; exit 2; }
      CA_FILE="$2"
      shift 2
      ;;
    --ca-file=*)
      CA_FILE="${1#*=}"
      shift
      ;;
    --public-url)
      [ "$#" -ge 2 ] || { echo "[labmon] --public-url 需要一个参数" >&2; exit 2; }
      PUBLIC_URL="$2"
      shift 2
      ;;
    --public-url=*)
      PUBLIC_URL="${1#*=}"
      shift
      ;;
    --repo)
      [ "$#" -ge 2 ] || { echo "[labmon] --repo 需要一个参数" >&2; exit 2; }
      REPO="$2"
      shift 2
      ;;
    --repo=*)
      REPO="${1#*=}"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "[labmon] 未知参数：$1（运行 --help 查看用法）" >&2
      exit 2
      ;;
  esac
done

find_python() {
  local cand
  for cand in "${PYTHON:-}" python3.13 python3.12 python3.11 python3; do
    [ -n "$cand" ] || continue
    if command -v "$cand" >/dev/null 2>&1; then
      if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
        echo "$cand"
        return 0
      fi
    fi
  done
  return 1
}

PY="$(find_python || true)"
if [ -z "$PY" ]; then
  echo "[labmon] 需要 Python 3.11 或更新版本。可用 PYTHON=/路径/python3 指定后重试。" >&2
  exit 1
fi

DATA_ROOT="${XDG_DATA_HOME:-$HOME/.local/share}/labmon"
VENV_DIR="$DATA_ROOT/venv"
SRC_DIR="$DATA_ROOT/src"
BIN_DIR="$HOME/.local/bin"
BIN_LINK="$BIN_DIR/labmon"

mkdir -p "$DATA_ROOT" "$BIN_DIR"

echo "[labmon] 准备源码（来源：$REPO）..."
if [ -d "$REPO" ] && [ -f "$REPO/pyproject.toml" ]; then
  rm -rf "$SRC_DIR"
  mkdir -p "$SRC_DIR"
  cp -R "$REPO/." "$SRC_DIR/"
elif command -v git >/dev/null 2>&1; then
  if [ -d "$SRC_DIR/.git" ]; then
    git -C "$SRC_DIR" remote set-url origin "$REPO" >/dev/null 2>&1 || true
    git -C "$SRC_DIR" fetch --depth 1 origin main >/dev/null 2>&1 && git -C "$SRC_DIR" reset --hard FETCH_HEAD >/dev/null 2>&1 || {
      rm -rf "$SRC_DIR"
      git clone --depth 1 "$REPO" "$SRC_DIR"
    }
  else
    rm -rf "$SRC_DIR"
    git clone --depth 1 "$REPO" "$SRC_DIR"
  fi
elif [ "$REPO" = "$DEFAULT_REPO" ] && command -v curl >/dev/null 2>&1; then
  TMP_TGZ="$(mktemp -d)"
  trap 'rm -rf "$TMP_TGZ"' EXIT
  curl -fsSL "$DEFAULT_TARBALL" -o "$TMP_TGZ/labmon.tar.gz"
  tar -xzf "$TMP_TGZ/labmon.tar.gz" -C "$TMP_TGZ"
  EXTRACTED="$(find "$TMP_TGZ" -mindepth 1 -maxdepth 1 -type d | head -n 1)"
  [ -n "$EXTRACTED" ] || { echo "[labmon] 解压源码包失败" >&2; exit 1; }
  rm -rf "$SRC_DIR"
  mv "$EXTRACTED" "$SRC_DIR"
else
  echo "[labmon] 未检测到 git，无法克隆 $REPO；请先安装 git 后重试。" >&2
  exit 1
fi

if [ ! -x "$VENV_DIR/bin/python" ]; then
  echo "[labmon] 创建独立虚拟环境：$VENV_DIR"
  "$PY" -m venv "$VENV_DIR"
fi

echo "[labmon] 安装 labmon 到独立虚拟环境..."
"$VENV_DIR/bin/python" -m pip install --no-deps --upgrade --quiet "$SRC_DIR"

VENV_LABMON="$VENV_DIR/bin/labmon"
if [ ! -x "$VENV_LABMON" ]; then
  echo "[labmon] 安装异常：未找到 $VENV_LABMON" >&2
  exit 1
fi

if [ -e "$BIN_LINK" ] && [ ! -L "$BIN_LINK" ]; then
  echo "[labmon] 提示：$BIN_LINK 已存在且非软链，未覆盖；可直接运行 $VENV_LABMON 或移开旧文件后重跑。"
else
  ln -sfn "$VENV_LABMON" "$BIN_LINK"
  echo "[labmon] 已链接命令：$BIN_LINK -> $VENV_LABMON"
fi

# 写入/增量更新 client.toml（不覆盖已有证书/私钥及其他入口）并同步 skill 入口
"$VENV_DIR/bin/python" -c '
import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
from pathlib import Path

src_dir = Path(sys.argv[1]).resolve()
data_root = Path(sys.argv[2]).resolve()
board_url = sys.argv[3].strip()
public_url = sys.argv[4].strip()
ca_file = sys.argv[5].strip()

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
                fixed.symlink_to(skill_src)
        else:
            print(f"[labmon] 提示：skill 固定入口 {fixed} 已被普通目录占用，未覆盖。")
            return
    else:
        fixed.symlink_to(skill_src)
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
        if e.is_symlink() and e.readlink() == fixed:
            continue
        if e.is_symlink() and not e.exists():
            e.unlink()
            e.symlink_to(fixed)
            print(f"[labmon] 已修复断链 skill 入口：{e} -> {fixed}")
            continue
        if os.path.lexists(e):
            print(f"[labmon] 提示：{e} 已存在其他配置，未覆盖。")
            continue
        e.parent.mkdir(parents=True, exist_ok=True)
        e.symlink_to(fixed)
        print(f"[labmon] 已同步 skill 入口：{e} -> {fixed}")

def norm_url(u: str) -> str:
    return u.strip().rstrip("/")

def update_client_toml():
    if not board_url and not public_url:
        return
    for label, u in (("--url", board_url), ("--public-url", public_url)):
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
            sys.exit("[labmon] --ca-file 须为 PEM 公钥证书（不含私钥）")
        ca_dir = conf_path.parent / "ca"
        ca_dir.mkdir(parents=True, exist_ok=True)
        ca_name = f"labmon-ca-{hashlib.sha256(pem).hexdigest()[:16]}.crt"
        ca_dest = ca_dir / ca_name
        ca_dest.write_bytes(pem)
        try:
            os.chmod(ca_dest, 0o600)
        except OSError:
            pass
        print(f"[labmon] 已保存 CA 公钥证书：{ca_dest}")

    new_items = []
    if board_url:
        new_items.append((norm_url(board_url), str(ca_dest) if (ca_dest and board_url.startswith("https://")) else None))
    if public_url and norm_url(public_url).lower() != norm_url(board_url).lower():
        new_items.append((norm_url(public_url), None))

    if not conf_path.exists():
        lines = ["# labmon 命令行看板配置（由 install.sh 生成）"]
        for i, (u, ca_p) in enumerate(new_items):
            if i:
                lines.append("")
            lines += ["[[servers]]", f"url = {json.dumps(u)}"]
            if ca_p:
                lines.append(f"ca = {json.dumps(ca_p)}")
        text = "\n".join(lines) + "\n"
        tmp = conf_path.with_name(conf_path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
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
    try:
        os.chmod(bak, 0o600)
    except OSError:
        pass
    sep = "\n\n" if raw.endswith("\n") else "\n\n"
    merged = raw.rstrip("\n") + sep + "\n\n".join(add_blocks) + "\n"
    tmp = conf_path.with_name(conf_path.name + ".tmp")
    tmp.write_text(merged, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    tmp.replace(conf_path)
    print(f"[labmon] 已增量更新客户端配置：{conf_path}（原配置已备份至 {bak}，未覆盖已有条目）")

sync_skills()
update_client_toml()
' "$SRC_DIR" "$DATA_ROOT" "$BOARD_URL" "$PUBLIC_URL" "$CA_FILE"

"$VENV_LABMON" skill sync >/dev/null 2>&1 || true
"$VENV_LABMON" --version
"$VENV_LABMON" skill status || true

case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "[labmon] 提示：$BIN_DIR 当前不在 PATH 中，请将其加入 shell 配置（如 export PATH=\"\$HOME/.local/bin:\$PATH\"）。"
    ;;
esac

echo "[labmon] 安装完成。下一步请在终端手动运行：labmon login"
