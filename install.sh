#!/usr/bin/env bash
# labmon 命令行一键安装脚本（macOS / Linux / WSL2）
# 复用仓库唯一的 dist.wheel + dist.install_wheel 流程，完整保留提交标识、skill 同步与 labmon update / wait 自动更新能力。
# 用法：
#   curl -fsSL https://raw.githubusercontent.com/SmallSpider0/labmon-open/main/install.sh | bash -s -- --url <看板地址> [--ca-file <路径>] [--public-url <地址>] [--repo <git地址>]
set -euo pipefail

DEFAULT_REPO="https://github.com/SmallSpider0/labmon-open.git"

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
  --repo <GIT_URL>    覆盖安装源 Git 仓库地址（默认 https://github.com/SmallSpider0/labmon-open.git）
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

if ! command -v git >/dev/null 2>&1; then
  echo "[labmon] 未检测到 git。请先安装 git，或在看板「我的账号 → 命令行 → 无 GitHub / 离线环境备用」下载离线安装脚本。" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT
SRC_DIR="$TMP_DIR/repo"

echo "[labmon] 拉取仓库（${REPO}）..."
git clone --depth 1 --branch main "$REPO" "$SRC_DIR"
COMMIT="$(git -C "$SRC_DIR" rev-parse HEAD)"

echo "[labmon] 通过 dist.wheel / dist.install_wheel 安装到独立虚拟环境（提交 ${COMMIT:0:7}）..."
"$PY" -I -c '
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
        pem = dist.ca_cert(src_ca.read_bytes())
        ca_dir = conf_path.parent / "ca"
        ca_dir.mkdir(parents=True, exist_ok=True)
        ca_dest = ca_dir / f"labmon-ca-{hashlib.sha256(pem).hexdigest()[:16]}.crt"
        ca_dest.write_bytes(pem)
        try:
            os.chmod(ca_dest, 0o600)
        except OSError:
            pass
        print(f"[labmon] 已保存 CA 公钥证书：{ca_dest}", file=sys.stderr)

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
        tmp = conf_path.with_name(conf_path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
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
            try:
                os.chmod(bak, 0o600)
            except OSError:
                pass
            merged = raw.rstrip("\n") + "\n\n" + "\n\n".join(add_blocks) + "\n"
            tmp = conf_path.with_name(conf_path.name + ".tmp")
            tmp.write_text(merged, encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(conf_path)
            print(f"[labmon] 已增量更新客户端配置：{conf_path}（原配置已备份至 {bak}，未覆盖已有条目）", file=sys.stderr)

(tmp_dir / "fixed_bin").write_text(str(got.fixed), encoding="utf-8")
' "$SRC_DIR" "$TMP_DIR" "$COMMIT" "$BOARD_URL" "$PUBLIC_URL" "$CA_FILE"

LABMON_BIN="$(cat "$TMP_DIR/fixed_bin")"

"$LABMON_BIN" skill sync
"$LABMON_BIN" --version

BIN_DIR="$HOME/.local/bin"
case ":${PATH:-}:" in
  *":$BIN_DIR:"*) ;;
  *)
    echo "[labmon] 提示：${BIN_DIR} 当前不在 PATH 中，请将其加入 shell 配置（如 export PATH=\"\$HOME/.local/bin:\$PATH\"）。"
    ;;
esac

echo "[labmon] 安装完成。下一步请在终端手动运行：labmon login"
