"""本机 Colab CLI 的唯一进程入口。仅显式幂等操作可重试。"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import inspect
import ipaddress
import json
import math
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import weakref
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple

from . import util
from .worker import osutil

Runner = Callable[[Sequence[str], float, Optional[str]], Tuple[int, str, str]]
BACKOFF = (2.0, 4.0)
READ_DEADLINE_S = 45.0
MIN_INTERVAL = 0.2
PROXY_TTL = 5.0
_board_hosts: tuple[str, ...] = ()
_proxy_known = False
_local = threading.local()
_proxy_lock = threading.Lock()
_proxy_cache: tuple[float, dict[str, str]] = (0, {})
_sessions_lock = threading.Lock()
_sessions: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_last: dict[tuple[str, str], float] = {}
_SECRET_ENV_KEYS = ("LABMON_TOKEN", "LABMON_AGENT_TOKEN", "LABMON_COLAB_HOST_TOKEN")
ACCOUNT_CHECK = "请池主检查账号风控、黑名单及计费状态"
_MESSAGES = {
    "session_cap": "账号并发会话已满", "capacity": "当前档位无卡", "limited": "请求限流", "ineligible": "机型不可用或订阅资格不足",
    "account_disabled": ACCOUNT_CHECK, "unavailable": "Colab 暂不可用 (503)",
    "auth": "Google 登录已失效，请在本机重新运行 colab usage",
    "proxy": "代理连接失败", "offline": "本机网络离线", "transient": "连接抖动", "timeout": "操作超时", "reclaimed": "会话已回收或不存在",
    "stop_identity": "停卡实例或启动身份不匹配", "stop_endpoint": "停卡端点不匹配",
    "stop_pending": "孤立会话仍有操作待核对", "stop_recovered": "连接已恢复，取消离线停卡",
    "stop_lease": "停卡租约与远端不符", "stop_changed": "领取释放权期间租约已变化",
    "stop_guard": "未能核实远端看门狗", "stop_claim": "看门狗尚未允许释放",
    "stop_revalidate": "会话仍在线，已跳过旧停卡指令，等待看板复核",
    "stop_guard_version": "远端看门狗版本未确认",
    "stop_missing": "缺少实例或启动编号", "stop_unconfirmed": "远端报告回收，列表尚未确认",
    "other": "调用失败", "unverified": "尚未确认新会话身份", "preflight": "开卡前检查失败",
}
_LEGACY_TRANSIENT_PREFIX = "网络瞬态抖动"
_UNAVAILABLE_503_LABEL = _MESSAGES["unavailable"]
_SERVER_ERR_5XX_CODES = frozenset(("500", "502", "504"))
_SERVER_ERR_5XX_RE = re.compile(r"^Colab 服务异常 \((500|502|504)\)")

MIN_COLAB_CLI_VERSION: tuple[int, int, int] = (0, 8, 0)
MIN_COLAB_CLI_VERSION_TEXT = f"{MIN_COLAB_CLI_VERSION[0]}.{MIN_COLAB_CLI_VERSION[1]}.{MIN_COLAB_CLI_VERSION[2]}"
COLAB_CLI_UPGRADE_CMD = "pip install -U google-colab-cli"
_MIN_COLAB_CLI_KEY = (*MIN_COLAB_CLI_VERSION, 4, 0, 0)
_PRE_STAGE_RANK = {"dev": 0, "a": 1, "alpha": 1, "b": 2, "beta": 2, "rc": 3}

_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_UPDATE_NOTICE_LINE_RE = re.compile(
    r"^\s*(?:\[colab\]\s*)?A new version of (?:Colab CLI|colab-cli) is available:\s*(?P<rest>.+?)\s*$",
    re.I,
)
_NOTICE_ARROW_RE = re.compile(r"(?P<cur>[^\s]+)\s*(?:->|=>|→)\s*(?P<lat>[^\s]+)")
_NOTICE_CURRENT_RE = re.compile(r"(?P<lat>[^\s(]+)\s*\(\s*current\s*[:=]?\s*(?P<cur>[^)\s]+)\s*\)", re.I)
_SEMVER_RE = re.compile(
    r"(?<![A-Za-z0-9._-])v?(?P<major>\d+)\.(?P<minor>\d+)(?:\.(?P<patch>\d+))?"
    r"(?:[-._]?(?P<pre_kind>dev|alpha|a|beta|b|rc)[-._]?(?P<pre_num>\d*))?"
    r"(?:\.?post(?P<post_num>\d+))?(?:\+[A-Za-z0-9.-]+)?(?![A-Za-z0-9._-])",
    re.I,
)
_UPDATE_NOTICE_RE = re.compile(
    r"^\s*(?:\[colab\]\s*)?(?:"
    r"A new version of (?:Colab CLI|colab-cli) is available:.*|"
    r"You can run ['\"`][^'\"`]+['\"`] to (?:upgrade(?: in place)?|update)\.?|"
    r"Run ['\"`][^'\"`]+['\"`] to (?:upgrade(?: in place)?|update)\.?|"
    r"To silence this check,\s*set\s+\"enable_update_check\":\s*false.*"
    r")\s*$",
    re.I,
)


def strip_update_notice(text: str) -> str:
    """剥离 google-colab-cli 0.8.0+ 混入 stdout/stderr 的版本更新提示行与 ANSI 转义（唯一实现）。"""
    clean = _ANSI_RE.sub("", text or "")
    kept = [ln for ln in clean.splitlines() if not _UPDATE_NOTICE_RE.match(ln)]
    return "\n".join(kept).strip()


def parse_colab_cli_version(raw: object) -> tuple[str, tuple[int, int, int, int, int, int]] | None:
    """容错解析 google-colab-cli 版本号（兼容 v 前缀、预发布与 post 后缀，唯一实现）。"""
    if not isinstance(raw, str):
        return None
    clean = _ANSI_RE.sub("", raw).strip()
    if not clean:
        return None
    m = _SEMVER_RE.search(clean)
    if not m:
        return None
    norm = m.group(0).lstrip("vV")[:32]
    major = int(m.group("major"))
    minor = int(m.group("minor"))
    patch = int(m.group("patch") or 0)
    pre_kind = (m.group("pre_kind") or "").lower()
    post_num = m.group("post_num")
    if pre_kind:
        stage_rank = _PRE_STAGE_RANK[pre_kind]
        stage_num = int(m.group("pre_num") or 0)
        post_val = 0
    elif post_num is not None:
        stage_rank = 5
        stage_num = 0
        post_val = int(post_num)
    else:
        stage_rank = 4
        stage_num = 0
        post_val = 0
    return norm, (major, minor, patch, stage_rank, stage_num, post_val)


def extract_update_notice(text: str) -> tuple[str | None, str | None]:
    """从 google-colab-cli 输出的官方新版横幅中提取 (current, latest)（与 strip_update_notice 共用口径）。"""
    clean = _ANSI_RE.sub("", text or "")
    cur_out: str | None = None
    lat_out: str | None = None
    for ln in clean.splitlines():
        m = _UPDATE_NOTICE_LINE_RE.match(ln)
        if not m:
            continue
        rest = m.group("rest").strip()
        ma = _NOTICE_ARROW_RE.search(rest)
        if ma:
            cp = parse_colab_cli_version(ma.group("cur"))
            lp = parse_colab_cli_version(ma.group("lat"))
            if cp:
                cur_out = cp[0]
            if lp:
                lat_out = lp[0]
            continue
        mc = _NOTICE_CURRENT_RE.search(rest)
        if mc:
            cp = parse_colab_cli_version(mc.group("cur"))
            lp = parse_colab_cli_version(mc.group("lat"))
            if cp:
                cur_out = cp[0]
            if lp:
                lat_out = lp[0]
            continue
        sp = parse_colab_cli_version(rest)
        if sp:
            lat_out = sp[0]
    return cur_out, lat_out


def colab_cli_status(
    version: object = None,
    *,
    latest: object = None,
    checked_at: object = None,
) -> dict[str, Any] | None:
    """按唯一最低版本常量规范化 google-colab-cli 版本状态（用于本机落盘、心跳上报与看板只读投影）。"""
    vp = parse_colab_cli_version(version)
    lp = parse_colab_cli_version(latest)
    if vp is None and lp is None:
        return None
    ver_str, ver_key = vp if vp is not None else (None, None)
    lat_str, lat_key = lp if lp is not None else (None, None)
    outdated = bool(ver_key is not None and ver_key < _MIN_COLAB_CLI_KEY)
    if lat_key is not None and ver_key is not None and lat_key <= ver_key:
        lat_str = None
        update_available = False
    else:
        update_available = bool(lat_str is not None)
    chk = (
        round(float(checked_at), 3)
        if isinstance(checked_at, (int, float)) and not isinstance(checked_at, bool)
        and math.isfinite(float(checked_at)) and 0 < float(checked_at) < 1e12
        else 0
    )
    return {
        "version": ver_str,
        "latest": lat_str,
        "min_version": MIN_COLAB_CLI_VERSION_TEXT,
        "outdated": outdated,
        "update_available": update_available,
        "checked_at": chk,
    }


def normalize_colab_cli_info(raw: object) -> dict[str, Any] | None:
    """校验并规范化外部或落盘的 colab_cli 状态对象（重算 outdated/update_available 防篡改）。"""
    if not isinstance(raw, Mapping):
        return None
    return colab_cli_status(
        raw.get("version"),
        latest=raw.get("latest"),
        checked_at=raw.get("checked_at"),
    )


def _resolve_colab_exe(colab_bin: str | None) -> Path | None:
    if colab_bin:
        cand = Path(colab_bin).expanduser()
        if cand.is_file():
            return cand
        found = shutil.which(colab_bin)
        return Path(found) if found else None
    found = shutil.which("colab")
    if found:
        return Path(found)
    local_bin = Path("~/.local/bin/colab").expanduser()
    return local_bin if local_bin.is_file() else None


_PY_XY_RE = re.compile(r"^python(\d+\.\d+)(?:t|d|m)?(?:\.exe)?$", re.I)
_PYVENV_VER_RE = re.compile(r"^\s*version(?:_info)?\s*=\s*(\d+\.\d+)\b", re.I)


def _read_dist_info_version(meta: Path) -> str | None:
    try:
        with open(meta, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                if ln.startswith("Version:"):
                    parsed = parse_colab_cli_version(ln.split(":", 1)[1].strip())
                    return parsed[0] if parsed else None
                if not ln.strip():
                    break
    except OSError:
        return None
    return None


def _python_xy_from_name(name: str) -> str | None:
    m = _PY_XY_RE.match(name)
    return m.group(1) if m else None


def _python_xy_from_pyvenv(prefix: Path) -> str | None:
    cfg = prefix / "pyvenv.cfg"
    if not cfg.is_file():
        return None
    try:
        with open(cfg, encoding="utf-8", errors="replace") as fh:
            for ln in fh:
                m = _PYVENV_VER_RE.match(ln)
                if m:
                    return m.group(1)
    except OSError:
        return None
    return None


def _python_xy_for_interp(interp: Path | None, prefix: Path) -> str | None:
    """确定入口解释器实际对应的 Python X.Y 版本（绝不借底层路径读其他前缀的包）。"""
    if interp is not None:
        xy = _python_xy_from_name(interp.name)
        if xy:
            return xy
        try:
            real_name = Path(os.path.realpath(str(interp))).name
        except OSError:
            real_name = ""
        xy = _python_xy_from_name(real_name)
        if xy:
            return xy
    xy = _python_xy_from_pyvenv(prefix)
    if xy:
        return xy
    if interp is not None:
        try:
            if os.path.realpath(str(interp)) == os.path.realpath(sys.executable):
                return f"{sys.version_info.major}.{sys.version_info.minor}"
        except OSError:
            pass
    return None


def _scan_pkg_dirs_for_colab_cli(pkg_dirs: Sequence[Path]) -> tuple[str | None, bool]:
    """扫描已确定的包目录列表；命中唯一版本返回 (ver, False)，命中多个矛盾版本返回 (None, True)。"""
    versions: set[str] = set()
    seen_dirs: set[str] = set()
    for pdir in pkg_dirs:
        if not pdir.is_dir():
            continue
        dkey = _norm_prefix_dir(pdir)
        if dkey in seen_dirs:
            continue
        seen_dirs.add(dkey)
        for pat in ("google_colab_cli-*.dist-info/METADATA", "google-colab-cli-*.dist-info/METADATA"):
            for meta in sorted(pdir.glob(pat)):
                ver = _read_dist_info_version(meta)
                if ver:
                    versions.add(ver)
    if len(versions) == 1:
        return next(iter(versions)), False
    if len(versions) > 1:
        return None, True
    return None, False


def _version_from_dist_info(prefix: Path, py_xy: str | None) -> tuple[str | None, bool]:
    """严格按入口解释器的 Python X.Y 扫描前缀下的包目录；多版本目录或元数据冲突时返回 (None, True) 回退命令探测。"""
    if py_xy:
        pkg_dirs = [
            prefix / "lib" / f"python{py_xy}" / "site-packages",
            prefix / "lib" / f"python{py_xy}" / "dist-packages",
            prefix / "lib64" / f"python{py_xy}" / "site-packages",
            prefix / "Lib" / "site-packages",
        ]
        if py_xy.startswith("3."):
            pkg_dirs.append(prefix / "lib" / "python3" / "dist-packages")
        return _scan_pkg_dirs_for_colab_cli(pkg_dirs)

    # 未能确定 X.Y 时，仅当该前缀下至多存在 1 个 Python 版本目录才允许读取，防止多版本并存盲取首个旧目录。
    py_ver_dirs: dict[str, Path] = {}
    for lib_dir in ("lib", "lib64"):
        root = prefix / lib_dir
        if not root.is_dir():
            continue
        for cand in sorted(root.glob("python*")):
            if not cand.is_dir():
                continue
            if (cand / "site-packages").is_dir() or (cand / "dist-packages").is_dir():
                py_ver_dirs[_norm_prefix_dir(cand)] = cand
    if len(py_ver_dirs) > 1:
        return None, True
    pkg_dirs = [prefix / "Lib" / "site-packages"]
    for only_dir in py_ver_dirs.values():
        pkg_dirs.extend((only_dir / "site-packages", only_dir / "dist-packages"))
    return _scan_pkg_dirs_for_colab_cli(pkg_dirs)


def _norm_prefix_dir(prefix: Path) -> str:
    """规范化环境前缀目录路径（仅对目录解析软链，绝不穿透 bin/python 解释器软链）。"""
    try:
        return os.path.realpath(os.path.abspath(str(prefix)))
    except OSError:
        return os.path.abspath(str(prefix))


def _shebang_python(exe: Path) -> Path | None:
    """仅解析显式绝对路径的 Python 解释器 shebang（不解开 bin/python 软链）；env/shell/二进制入口一律返回 None。"""
    try:
        with open(exe, "rb") as fh:
            first = fh.readline(256)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    parts = first[2:].decode("utf-8", "replace").strip().split()
    if not parts:
        return None
    raw_interp = parts[0]
    if not os.path.isabs(raw_interp):
        return None
    name_low = Path(raw_interp).name.lower()
    if name_low == "env" or "python" not in name_low:
        return None
    return Path(os.path.abspath(raw_interp))


def _metadata_version_for_bin(colab_bin: str | None) -> str | None:
    """严格白名单读取入口脚本所属 Python 环境与对应 X.Y 包目录的元数据；非显式 Python 入口或存在歧义一律返回 None 回退命令探测。"""
    exe = _resolve_colab_exe(colab_bin)
    if exe is not None:
        interp = _shebang_python(exe)
        if interp is None:
            return None
        shebang_prefix = interp.parent.parent
        shebang_is_venv = (shebang_prefix / "pyvenv.cfg").is_file()
        if shebang_is_venv:
            raw_candidates = [shebang_prefix]
        else:
            try:
                exe_real_prefix = Path(os.path.realpath(str(exe))).parent.parent
            except OSError:
                exe_real_prefix = shebang_prefix
            raw_candidates = [exe_real_prefix, shebang_prefix]
        seen: set[str] = set()
        for cand in raw_candidates:
            key = _norm_prefix_dir(cand)
            if key in seen:
                continue
            seen.add(key)
            py_xy = _python_xy_for_interp(interp, cand)
            ver, ambiguous = _version_from_dist_info(cand, py_xy)
            if ambiguous:
                return None
            if ver:
                return ver
        primary_xy = _python_xy_for_interp(interp, shebang_prefix)
        cur_xy = f"{sys.version_info.major}.{sys.version_info.minor}"
        if _norm_prefix_dir(shebang_prefix) == _norm_prefix_dir(Path(sys.prefix)) and primary_xy == cur_xy:
            try:
                parsed = parse_colab_cli_version(importlib.metadata.version("google-colab-cli"))
                if parsed:
                    return parsed[0]
            except importlib.metadata.PackageNotFoundError:
                pass
        return None
    if colab_bin is None:
        try:
            parsed = parse_colab_cli_version(importlib.metadata.version("google-colab-cli"))
            if parsed:
                return parsed[0]
        except importlib.metadata.PackageNotFoundError:
            pass
    return None


def probe_colab_cli_version(
    colab_bin: str | None = None,
    *,
    runner: Runner | None = None,
    timeout: float = 5.0,
    allow_exec: bool = True,
) -> tuple[str | None, str | None]:
    """检测本机 google-colab-cli 版本与可能附带的新版横幅，返回 (version, latest)。"""
    use_real_env = runner is None or runner is transport
    if use_real_env:
        meta_ver = _metadata_version_for_bin(colab_bin)
        if meta_ver:
            return meta_ver, None
    if not allow_exec:
        return None, None
    exe = str(colab_bin or "colab")
    if use_real_env:
        resolved = _resolve_colab_exe(colab_bin)
        if resolved is None:
            return None, None
        exe = str(resolved)
    argv = [exe, "version"]
    try:
        rc, out, err = transport(argv, timeout) if use_real_env else runner(argv, timeout, None)
    except (OSError, subprocess.SubprocessError):
        return None, None
    combined = "\n".join(x for x in (out, err) if x)
    cur_notice, lat_notice = extract_update_notice(combined)
    ver: str | None = None
    if rc == 0:
        parsed = parse_colab_cli_version(strip_update_notice(combined))
        if parsed:
            ver = parsed[0]
    return ver or cur_notice, lat_notice


def format_colab_cli_hint(info: Mapping[str, Any] | None) -> str | None:
    """为池主本机 CLI（labmon colab host status）生成单行温和升级提示，最新或未知时返回 None。"""
    norm = normalize_colab_cli_info(info)
    if not norm:
        return None
    ver = norm["version"]
    lat = norm["latest"]
    min_v = norm["min_version"]
    if norm["outdated"] and ver:
        ver_part = f"当前 {ver}，最低要求 {min_v}，已有新版 {lat}" if lat else f"当前 {ver}，最低要求 {min_v}"
        return f"提示：本机 google-colab-cli 版本过旧（{ver_part}），建议升级：{COLAB_CLI_UPGRADE_CMD}（pipx 安装可用 pipx upgrade google-colab-cli）"
    if norm["update_available"] and lat:
        ver_part = f"{ver} -> {lat}" if ver else lat
        return f"提示：检测到 google-colab-cli 新版（{ver_part}），可按需升级：{COLAB_CLI_UPGRADE_CMD}（pipx 安装可用 pipx upgrade google-colab-cli）"
    return None


def strip_traceback_frames(text: str) -> str:
    """保留 CLI 正文与异常链末端。Rich 框内的源码、局部变量和 Python 缩进帧均不可信。"""
    kept: list[str] = []
    frame = ""
    start = None
    for line in strip_update_notice(text).splitlines():
        stripped = line.strip()
        if frame == "rich":
            if stripped.startswith("╰") and stripped.endswith("╯"):
                frame = ""
            continue
        if stripped.startswith("╭") and "Traceback" in stripped:
            frame = "rich"
        elif stripped.startswith("Traceback (most recent call last)"):
            frame = "python"
        elif frame == "python" and (not stripped or line[0].isspace()):
            continue
        else:
            frame = ""
            kept.append(line)
            continue
        if start is None:
            start = len(kept)
        else:
            del kept[start:]
    if start is not None and not any(ln.strip() for ln in kept[start:]):
        kept.append("Traceback 不完整")
    return "\n".join(kept).strip()


NO_SESSIONS_RE = re.compile(
    r"^\s*(?:\[colab\]\s*)?(?:no active sessions(?:\s+found(?:\s+on\s+server)?)?|no sessions found(?:\s+on\s+server)?)\.?\s*$",
    re.I,
)


_HTTP_CODES = "400|401|402|403|404|407|410|412|429|5[0-9]{2}"
_HTTP_CODE_RE = re.compile(
    rf"\b(?:http(?:/[0-9.]+)?|status(?:[\s:=]+code)?|error)\s*[:=#]?\s*({_HTTP_CODES})\b"
    rf"|\bcode\s*[:=#]\s*({_HTTP_CODES})\b"
    rf"|\bfailed to issue request\s+(?:get|post|put|patch|delete|head|options)\s+\S+:\s*({_HTTP_CODES})\b"
    rf"|\b({_HTTP_CODES})\s+(?:bad request|unauthorized|forbidden|not found|gone|precondition|too many|internal server error|bad gateway|service unavailable|gateway timeout)\b"
    rf"|(?:^| · )\s*({_HTTP_CODES})\s*(?=$| · )"
    rf"|\bcolab\s+(?:暂不可用|服务异常|unavailable|service error)\s*\(({_HTTP_CODES})\)"
)
_HTTP_REASON_CODES = (
    ("bad request", "400"),
    ("unauthorized", "401"),
    ("public api access denied", "403"),
    ("tunnel api access denied", "403"),
    ("forbidden", "403"),
    ("not found", "404"),
    ("gone", "410"),
    ("precondition failed", "412"),
    ("too many requests", "429"),
    ("internal server error", "500"),
    ("bad gateway", "502"),
    ("service unavailable", "503"),
    ("gateway timeout", "504"),
)
_HTTP_REASON_MAP = dict(_HTTP_REASON_CODES)
_HTTP_ANCHOR_RE = (
    r"(?:\bfailed to issue request\s+(?:get|post|put|patch|delete|head|options)\s+\S+:\s*"
    r"|\bcolabrequesterror\s*:\s*"
    r"|\bhttp(?:/[0-9.]+)?(?:\s+(?:status(?:\s+code)?|error|response))?\s*[:=-]\s*"
    r"|\bhttp(?:/[0-9.]+)?\s+"
    r"|\bstatus(?:\s+code)?\s*[:=-]\s*)"
)
_HTTP_ANCHORED_REASON_RE = re.compile(
    _HTTP_ANCHOR_RE
    + r"(" + "|".join(re.escape(p) for p, _ in _HTTP_REASON_CODES) + r")"
    + r"(?=\s*(?:$|[:.,;(\[]|\s[-–—]\s))",
    re.M,
)
_HTTP_SPECIFIC_REASON_RE = re.compile(
    r"\b(public api access denied|tunnel api access denied|precondition failed|too many requests|"
    r"internal server error|bad gateway|service unavailable|gateway timeout)\b"
)


def _extract_http_code(low: str) -> str:
    """从已转小写且去回溯帧的错误文本中提取 HTTP 状态码（数字码或受锚定/高特异性 reason phrase）。"""
    m = _HTTP_CODE_RE.search(low)
    if m:
        return next(filter(None, m.groups()))
    ma = _HTTP_ANCHORED_REASON_RE.search(low)
    if ma:
        return _HTTP_REASON_MAP[ma.group(1)]
    ms = _HTTP_SPECIFIC_REASON_RE.search(low)
    if ms:
        return _HTTP_REASON_MAP[ms.group(1)]
    return ""


def extract_http_code(detail: str = "", *, http_code: object = None) -> str:
    """规范化提取 HTTP 状态码（优先有效显式 http_code，兜底从去回溯帧文本解析；唯一入口）。"""
    if http_code is not None and not isinstance(http_code, bool):
        raw = str(http_code).strip()
        if raw.isdecimal() and 100 <= int(raw) <= 599:
            return raw
        parsed = _extract_http_code(raw.lower()) if raw else ""
        if parsed:
            return parsed
    if not detail:
        return ""
    return _extract_http_code(strip_traceback_frames(detail).lower())


_NEW_TIMEOUT_RE = re.compile(
    r"\btimeoutexpired\b|allocation request.{0,80}timed? ?out|timed? ?out after\b",
)
_TIMEOUT_DUR_RE = re.compile(
    r"(?:timed?\s*out\s+after\s+(\d{1,4}(?:\.\d{1,2})?)\s*(?:s|sec(?:onds?)?)?(?!\s*(?:ms|m\b|min\b))\b"
    r"|timeout\s*[:=]\s*(\d{1,4}(?:\.\d{1,2})?)\s*(?:s|sec(?:onds?)?)?(?!\s*(?:ms|m\b|min\b))\b)",
    re.I,
)
_CERT_ERR_RE = re.compile(r"certificate[ _]verify[ _]failed|hostname mismatch|wrong.version.number")


def _timeout_duration_mark(clean: str, kind: str) -> str | None:
    """提取脱敏超时秒数标记（如 90s），避免回显任何命令或远端原文。"""
    m = _TIMEOUT_DUR_RE.search(clean)
    raw = (m.group(1) or m.group(2)) if m else None
    if raw is not None:
        val = float(raw)
        if val > 0:
            return f"{int(val)}s" if val.is_integer() else f"{val:g}s"
    if kind == "timeout":
        prev = re.search(r" · (\d{1,4}(?:\.\d{1,2})?s)(?=$| · )", clean)
        if prev:
            return prev.group(1)
    return None


def _map_http_code(code: str, command: str) -> str:
    if code == "412":
        return "capacity"
    if code == "410":
        return "reclaimed"
    if code in ("401", "403"):
        return "auth"
    if code == "400":
        return "ineligible" if command in ("", "new", "create", "exec") else "other"
    if code == "404":
        return "transient" if command == "sessions" else "other"
    return "transient"


def new_refused(kind: str) -> bool:
    """只允许分配前失败或明确拒绝的申请直接重试。两端共用，未知分类须核对。"""
    return kind in ("session_cap", "capacity", "unavailable", "ineligible", "limited", "auth", "preflight", "forbidden", "config", "account_disabled")


_DENYLISTED = re.compile(r"""\bdenylisted\b|(?:["']outcome["']|\boutcome)\s*:\s*5(?=\s*(?:[,}\]]|$))""", re.M)


def _new_response_kind(kind, code, text, outcome):
    """先识别分配响应里的风控拒绝，不能被外层 503 或通用错误分类掩盖。"""
    if outcome == 5 or kind == "denylisted" or _DENYLISTED.search(text):
        return "account_disabled"
    if kind in ("auth", "forbidden", "config", "account_disabled"):
        return kind
    if code in ("401", "403"):
        return "auth"
    if code == "402" or kind in ("account_banned", "billing_disabled"):
        return "account_disabled"
    return "unavailable" if code == "503" else None


_PROXY_ERROR = re.compile(
    r"proxyerror|proxy error|proxy authentication required|(?:connect|connection) to (?:the )?proxy|"
    r"(?:proxy|socks[45]?).{0,50}(?:connect|refused|tunnel|unreachable|failed|timeout)|"
    r"tunnel connection failed|proxyconnect|代理连接失败"
)
_AUTH_ERROR = re.compile(
    r"not (?:authenticated|logged in)|unauthenticated|^unauthorized$|login required|please run [`'\"]?colab login|"
    r"authentication required|no credentials|credentials not found|"
    r"(?:oauth2?|login|credentials?|token)(?: (?:access |refresh )?token| credentials?| session)? (?:has |is )?expired|"
    r"token has been expired|credentials have expired|未登录|登录已过期"
)


def _connection_kind(s, command):
    if re.search(r"network is (?:unreachable|down)|offline|no route to host|name resolution|nodename nor servname|"
                 r"name or service not known|internet disconnected|\bdns\b|failed to resolve|gaierror|nameresolutionerror", s):
        return "offline"
    if _CERT_ERR_RE.search(s):
        return "other"
    if command in ("new", "create") and (_NEW_TIMEOUT_RE.search(s) or (
        not re.search(r"ssl(?:eof)?|tls|handshake", s)
        and re.search(r"\b(?:timed? ?out|timeout|readtimeout|connecttimeout)\b", s)
    )):
        return "timeout"
    if re.search(r"ssl eof|ssl(?:eof)?error|tls handshake|ssl handshake|maxretryerror|timed? ?out|"
                 r"connect(?:ion)? failed|failed to (?:establish|connect)|connection(?:error| ?reset| ?refused| aborted)|"
                 r"unexpected[_ ]eof|eof occurred in violation of protocol|broken pipe", s):
        return "transient"
    return "other"


def classify_error(detail: str, *, command: str = "", http_code: object = None, error_kind: str = "",
                   outcome: object = None) -> str:
    """统一解析本机 CLI 与供给端回执。只有明确会话限制才能把普通 412 升为账号拒绝。"""
    s = strip_traceback_frames(detail).lower()
    code = extract_http_code(s, http_code=http_code)
    kind = error_kind.strip().lower()
    if kind == "proxy" or code == "407" or _PROXY_ERROR.search(s):
        return "proxy"
    if command == "new" and (response := _new_response_kind(kind, code, s, outcome)):
        return response
    if code == "429" or kind in ("limited", "rate_limit", "rate_limit_429"):
        return "limited"
    if "invalid_grant" in s:
        return "auth"
    if command == "usage" and not code:
        network = _connection_kind(s, command)
        if network != "other":
            return network
    auth = _AUTH_ERROR.search(s)
    if command == "new" and not code and re.search(r"(?m)^\s*(?:error: )?(?:no such option:|invalid value for |missing option )", s):
        return "config"
    if command == "sessions":
        if auth or kind == "auth" or code in ("401", "403"):
            return "auth"
        # 旧 CLI 可能以非零退出码报告空列表，交给列表解析器确认，不能重试。
        if NO_SESSIONS_RE.fullmatch(s):
            return "other"
        if kind == "reclaimed" or code in ("404", "410") or re.search(r"\b404\b", s):
            return "transient"
    # CLI 0.8.1 的通用 412 把会话上限列为可能原因之一，不能据此暂停整池。
    reason = " ".join(s.split())
    if code in ("", "412") and re.search(r"\btoomanyassignmentserror\b", reason):
        return "capacity"
    if kind == "session_cap" or (code in ("", "412") and re.search(
        r"\b(?:too many (?:active |concurrent )?sessions|active session limit|"
        r"maximum number of (?:active |concurrent )?sessions|session limit exceeded)\b", reason,
    )):
        if re.search(r"\b(?:capacity|temporary usage|usage limits?)\b", reason):
            return "capacity"
        return "session_cap"
    if code in ("400", "401", "403", "410", "412") or code.startswith("5"):
        return _map_http_code(code, command)
    if kind == "capacity_412":
        return "capacity"
    if kind and kind != "other":
        return kind
    if re.search(r"allocation refused|precondition failed|capacity limit|no available (?:gpu|tpu|runtime)"
                 r"|cannot currently connect to a gpu|no backend with gpu", s):
        return "capacity"
    if command in ("", "new", "create", "exec") and re.search(
        r"backend rejected accelerator|not have quota or entitlement|entitlement for this accelerator|unsupported accelerator",
        s,
    ):
        return "ineligible"
    if re.search(r"too many requests|rate[ _-]?limit(?:ed| exceeded)?", s):
        return "limited"
    if auth:
        return "auth"
    if re.search(r"(?:session|runtime|assignment|server).{0,80}(?:not found|does not exist|expired|reclaimed|terminated|\b410\b)"
                 r"|no (?:active )?(?:session|runtime)|会话已回收", s):
        return "transient" if command == "sessions" else "reclaimed"
    return _connection_kind(s, command)


def diagnostic(detail: str, *, command: str = "") -> str:
    return _MESSAGES[classify_error(detail, command=command)]


def summary_kind(clean: str) -> str:
    """识别供给端已脱敏的固定诊断。"""
    if clean.startswith("申请超时"):
        return "timeout"
    if (
        clean.startswith(_LEGACY_TRANSIENT_PREFIX)
        or clean.startswith(_UNAVAILABLE_503_LABEL)
        or _SERVER_ERR_5XX_RE.match(clean)
    ):
        return "transient"
    return next((k for k, msg in _MESSAGES.items() if clean.startswith(msg)), "")


def _probe_summary(clean, kind, label):
    """重放回执时只从固定词表重建阶段和原因。"""
    if kind == "kernel_blocked" or "控制内核阻断" in clean or _KERNEL_STATUS.fullmatch(clean):
        return "控制内核阻断"
    stage = re.search(r"colab (?:upload|exec)(?: 退出码 -?[0-9]{1,3}\b)?", clean)
    if stage:
        cause = next((msg for msg in (*_MESSAGES.values(), _LEGACY_TRANSIENT_PREFIX) if msg in clean),
                     "超时" if "超时" in clean else "调用失败")
        if cause == _LEGACY_TRANSIENT_PREFIX:
            cause = _MESSAGES["transient"]
        return f"{label}（{stage[0]} {cause}）"
    return "启动前未能复核会话身份" if "启动前未能复核会话身份" in clean else label


def failure_summary(detail: str, kind: str = "", *, command: str = "", http_code: object = None) -> str:
    """只输出固定诊断、已知异常名与错误码，避免回显 URL、命令、凭据或远端原文。"""
    clean = strip_traceback_frames(detail)
    # 看板再次脱敏供给端已经归类的短因时，保留固定诊断，绝不透传原文。
    if not kind:
        kind = summary_kind(clean)
    if command and kind in ("", "reclaimed"):
        kind = classify_error(clean, command=command, http_code=http_code, error_kind=kind)
    norm_code = extract_http_code(clean, http_code=http_code)
    embedded_code = ""
    if kind == "config" and command == "new":
        label = "请检查本机 CLI 与开卡参数"
    elif kind == "timeout" and (command in ("new", "create") or clean.startswith("申请超时")):
        label = "申请超时"
    elif kind == "unavailable" or (kind == "transient" and norm_code == "503"):
        label = _UNAVAILABLE_503_LABEL
        embedded_code = "503"
    elif kind == "transient" and norm_code in _SERVER_ERR_5XX_CODES:
        label = f"Colab 服务异常 ({norm_code})"
        embedded_code = norm_code
    else:
        label = _MESSAGES.get(kind) or {
            "lost": "未收到本次操作结果", "config": "启动参数不完整",
            "forbidden": "操作未获授权", "probe_error": "远端进程探测失败", "ambiguous": "存在未命名会话，无法确认释卡",
        }.get(kind) or diagnostic(clean)
    if kind in ("probe_error", "kernel_blocked"):
        label = _probe_summary(clean, kind, label)
    for reason in ("仍存在于活跃列表中", "远端返回结果须为 JSON 对象", "远端输出缺少结果标记", "远端输出不完整", "远端 JSON 解析失败",
                   "远端返回含敏感信息", "启动参数含敏感信息", "无法解析 colab usage 输出", "复核 sessions 失败"):
        if reason in clean:
            label = f"{reason} · {label}"
            break
    marks = re.findall(
        r"\b(?:SSLError|SSLEOFError|ProxyError|MaxRetryError|HTTPStatusError|TimeoutExpired|ReadTimeout|ConnectTimeout|"
        r"ConnectionError|UNEXPECTED_EOF_WHILE_READING|CERTIFICATE_VERIFY_FAILED|"
        rf"{_HTTP_CODES})\b", clean,
    )
    if norm_code and norm_code not in marks:
        marks.append(norm_code)
    if embedded_code:
        marks = [m for m in marks if m != embedded_code]
    dur_mark = _timeout_duration_mark(clean, kind)
    if dur_mark:
        marks.append(dur_mark)
    return " · ".join([label, *list(dict.fromkeys(marks))[-3:]])


def parse_proxy(output: str) -> dict[str, str]:
    """仅取系统启用的手动代理和例外，忽略自动配置脚本。"""
    values = dict(re.findall(r"^\s*(\w+)\s*:\s*(\S+)\s*$", output, re.M))
    result = {}
    for key, var in (("HTTP", "HTTP_PROXY"), ("HTTPS", "HTTPS_PROXY"), ("SOCKS", "ALL_PROXY")):
        host, port = values.get(key + "Proxy"), values.get(key + "Port", "")
        if values.get(key + "Enable") == "1" and host and port.isdecimal():
            if ":" in host and not host.startswith("["):
                host = "[" + host + "]"
            scheme = "socks5" if key == "SOCKS" else "http"
            result[var] = f"{scheme}://{host}:{port}"
    block = re.search(r"ExceptionsList\s*:\s*<array>\s*\{([^}]*)}", output)
    if block:
        exceptions = re.findall(r"\d+\s*:\s*([^\s,]+)", block[1])
        if exceptions:
            result["NO_PROXY"] = ",".join(x.removeprefix("*") if x.startswith("*.") else x for x in exceptions)
    return result


def invalidate_proxy_cache() -> None:
    global _proxy_cache, _probe_cache
    _probe_cache = None
    with _proxy_lock:
        _proxy_cache = (0, _proxy_cache[1])


def configure_managed_proxy(hosts: Sequence[str]) -> None:
    global _board_hosts
    _board_hosts = tuple(hosts)
    invalidate_proxy_cache()


def _is_socks_proxy_url(url: str) -> bool:
    return bool(re.match(r"^socks[0-9a-z]*://", url, re.I))


def _win_proxy_override() -> str:
    try:
        import winreg
    except ImportError:
        return ""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        ) as key:
            raw, _ = winreg.QueryValueEx(key, "ProxyOverride")
    except OSError:
        return ""
    if not isinstance(raw, str):
        return ""
    items = [
        item.removeprefix("*") if item.startswith("*.") else item
        for part in raw.split(";")
        if (item := part.strip()) and item.lower() != "<local>"
    ]
    return ",".join(dict.fromkeys(items))


def _parse_win_proxy_registry(raw: Mapping[str, Any], override: str = "") -> dict[str, str]:
    """解析 Windows 注册表代理；拦截 stdlib 误塞进 http/https 的 socks*:// 改映射到 ALL_PROXY。"""
    low = {k.lower(): str(v).strip() for k, v in raw.items() if isinstance(k, str) and v}
    result: dict[str, str] = {}
    socks_url = ""
    for key, var in (("http", "HTTP_PROXY"), ("https", "HTTPS_PROXY")):
        val = low.get(key, "")
        if not val:
            continue
        if _is_socks_proxy_url(val):
            if not socks_url:
                socks_url = val
        else:
            result[var] = val
    raw_socks = low.get("socks", "")
    if raw_socks:
        result["ALL_PROXY"] = raw_socks
    elif socks_url:
        result["ALL_PROXY"] = socks_url
    if result and override:
        result["NO_PROXY"] = override
    return result


def _platform() -> str:
    return sys.platform


def _system_proxy(*, deadline: float | None = None, clock=time.monotonic) -> dict[str, str]:
    global _proxy_cache, _proxy_known
    plat = _platform()
    if plat not in ("darwin", "win32"):
        return {}
    if deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            return _proxy_cache[1]
        acquired = _proxy_lock.acquire(timeout=left)
    else:
        acquired = _proxy_lock.acquire()
    if not acquired:
        return _proxy_cache[1]
    try:
        now = clock()
        if now >= _proxy_cache[0]:
            if plat == "darwin":
                sc_to = 2.0 if deadline is None else min(2.0, deadline - now)
                if sc_to <= 0:
                    return _proxy_cache[1]
                try:
                    output = subprocess.check_output(["/usr/sbin/scutil", "--proxy"], timeout=sc_to, text=True,
                                                     stderr=subprocess.DEVNULL, env={})
                    proxy = parse_proxy(output)
                    _proxy_known = True
                except (OSError, subprocess.SubprocessError):
                    proxy = _proxy_cache[1]
            else:
                getter = getattr(urllib.request, "getproxies_registry", None)
                if callable(getter):
                    try:
                        raw = getter()
                        if isinstance(raw, Mapping):
                            override = _win_proxy_override() if raw else ""
                            proxy = _parse_win_proxy_registry(raw, override)
                            _proxy_known = True
                        else:
                            proxy = _proxy_cache[1]
                    except OSError:
                        proxy = _proxy_cache[1]
                else:
                    proxy = _proxy_cache[1]
            _proxy_cache = (now + PROXY_TTL, proxy)
        return _proxy_cache[1]
    finally:
        _proxy_lock.release()


_PROXY_NAMES = ("https_proxy", "all_proxy", "http_proxy")
_probe_cache = None


def _direct_env(env):
    return {k: v for k, v in env.items() if k.lower() not in _PROXY_NAMES}


def _loopback_endpoint(url):
    """只认回环字面地址，localhost 也不交给外部解析。"""
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url else "//" + url)
        host = parsed.hostname
        if host == "localhost":
            host = "127.0.0.1"
        if host and ipaddress.ip_address(host).is_loopback and parsed.port:
            return host, parsed.port
    except ValueError:
        pass
    return None


def _proxy_reachable(url, deadline):
    global _probe_cache
    endpoint = _loopback_endpoint(url)
    if endpoint is None:
        return True
    now = util.monotonic()
    cached = _probe_cache
    if cached and cached[0] == endpoint and now < cached[1]:
        return cached[2]
    timeout = .35 if deadline is None else min(.35, deadline - now)
    if timeout <= 0:
        return False
    try:
        with socket.create_connection(endpoint, timeout=timeout):
            reachable = True
    except OSError:
        reachable = False
    _probe_cache = (endpoint, now + PROXY_TTL, reachable)
    return reachable


def _configured_env(env, deadline, managed, board_hosts):
    base = os.environ if env is None else env
    result = {k: v for k, v in base.items() if k not in _SECRET_ENV_KEYS}
    snapshot = _system_proxy(deadline=deadline)
    if (managed or _board_hosts) and _platform() in ("darwin", "win32") and (_proxy_known or snapshot):
        result = _direct_env(result)
    exceptions = [result.get("NO_PROXY", ""), result.get("no_proxy", ""), snapshot.get("NO_PROXY", ""),
                  *board_hosts, *_board_hosts, "localhost", "127.0.0.1", "::1"]
    result["no_proxy"] = result["NO_PROXY"] = ",".join(dict.fromkeys(x.strip() for x in ",".join(exceptions).split(",") if x.strip()))
    for key, val in snapshot.items():
        if key.lower() not in result:
            result.setdefault(key, val)
    result.setdefault("PYTHONIOENCODING", "utf-8")
    result.setdefault("PYTHONUTF8", "1")
    return result


def _proxy_plan(env=None, *, deadline=None, managed=False, board_hosts=()):
    result = _configured_env(env, deadline, managed, board_hosts)
    # Google 请求走 HTTPS。只探测实际选中的代理，避免被闲置的 HTTP 或 SOCKS 端口拖累。
    proxies = tuple(result.get(k) or result.get(k.upper()) or "" for k in _PROXY_NAMES)
    reachable = _proxy_reachable(next(filter(None, proxies), ""), deadline)
    return (result if reachable else _direct_env(result)), (hash((proxies, result["NO_PROXY"])), reachable)


def proxy_fingerprint():
    """仅供本进程比较配置和回环端口状态，不落盘、不上传。"""
    return _proxy_plan()[1]


class _ResolvedEnv(dict):
    """本次只读请求已选定的环境。下层启动进程时不可再次注入系统代理。"""


def process_env(env: Optional[Mapping[str, str]] = None, *, deadline: Optional[float] = None,
                managed: bool = False, board_hosts: Sequence[str] = ()) -> dict:
    if isinstance(env, _ResolvedEnv):
        return env
    return _proxy_plan(env, deadline=deadline, managed=managed, board_hosts=board_hosts)[0]


def _split_global_opts(argv: Sequence[str]) -> tuple[str, str]:
    """跳过子命令前的全局带值选项（--config / --auth），返回 (config, subcommand)。"""
    config = ""
    i = 1
    while i < len(argv):
        tok = argv[i]
        if tok in ("--config", "--auth") and i + 1 < len(argv):
            if tok == "--config":
                config = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--config="):
            config = tok.split("=", 1)[1]
            i += 1
            continue
        if tok.startswith("--auth="):
            i += 1
            continue
        return config, tok
    return config, ""


def _subcommand(argv: Sequence[str]) -> str:
    return _split_global_opts(argv)[1]


def _session(argv: Sequence[str]) -> tuple[str, str]:
    config = _split_global_opts(argv)[0]
    return config, _option(argv, "-s", "--session")


def _option(argv, *names):
    for idx, token in enumerate(argv):
        if token in names and idx+1 < len(argv):
            return argv[idx+1]
        key, sep, value = token.partition("=")
        if sep and key in names:
            return value
    return ""


@contextlib.contextmanager
def session_guard(colab_config, server, *, deadline=None, required=True):
    """同配置、同会话串行。嵌套调用复用线程持有的文件锁。"""
    key = (colab_config or "", server or "")
    with _sessions_lock:
        lock = _sessions.setdefault(key, threading.RLock())
        if len(_last) > 256:
            for stale in list(_last):
                if stale not in _sessions:
                    _last.pop(stale, None)
    acquired = lock.acquire(timeout=max(0., deadline - time.monotonic())) if deadline is not None else lock.acquire()
    held = _local.held = getattr(_local, "held", set())
    try:
        if not acquired:
            if required:
                raise TimeoutError("等待会话锁超时")
            yield False
        elif not server or key in held or os.name != "posix":
            yield True
        else:
            import fcntl
            digest = hashlib.sha256(repr(key).encode()).hexdigest()
            path = os.path.join(tempfile.gettempdir(), "labmon-session-" + digest)
            with open(path, "a", encoding="utf-8") as stream:
                while True:
                    try:
                        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if deadline is not None and time.monotonic() >= deadline:
                            if required:
                                raise TimeoutError("等待会话文件锁超时")
                            yield False
                            return
                        time.sleep(.05)
                held.add(key)
                try:
                    yield True
                finally:
                    held.remove(key)
    finally:
        if acquired:
            lock.release()


def _call_budget(key, deadline, delay, retryable):
    pause = _last.get(key, 0) + MIN_INTERVAL - time.monotonic()
    if pause > 0:
        if deadline is not None and deadline - time.monotonic() <= pause:
            return 0
        time.sleep(pause)
    remaining = None if deadline is None else deadline - time.monotonic()
    # 幂等命令首轮最多用掉约三分之二，慢超时后仍留一次退避与重试。
    if retryable and remaining is not None and delay and delay == BACKOFF[0] and remaining > 3 * delay:
        remaining *= 2 / 3
    return remaining


def _retry_delay(idx, detail, delay):
    if re.search(r"unexpected[_ ]eof|handshake", detail, re.I):
        return (0.5, 1, 2, 0)[idx]
    return delay


def _call(argv: Sequence[str], invoke: Callable[[float | None], tuple[int, str, str]], *,
          probe: bool, wait: Callable[[float], None] = time.sleep,
          deadline: float | None = None) -> tuple[int, str, str]:
    key = _session(argv)
    cmd = _subcommand(argv)
    for idx in range(4):
        delay = BACKOFF[idx] if idx < len(BACKOFF) else 0
        with session_guard(*key, deadline=deadline, required=False) as acquired:
            if not acquired:
                return -1, "", "timeout"
            rem = _call_budget(key, deadline, delay, probe and cmd in _IDEMPOTENT_COLAB_CMDS)
            if rem is not None and rem <= 0:
                return -1, "", "timeout"
            _last[key] = time.monotonic()
            try:
                rc, out, err = invoke(rem)
            except (OSError, subprocess.TimeoutExpired) as exc:
                delay = _retry_delay(idx, str(exc), delay)
                if not probe or not delay or (not isinstance(exc, subprocess.TimeoutExpired) and classify_error(str(exc), command=cmd) != "transient"):
                    raise
                if deadline is not None and (deadline - time.monotonic()) <= delay:
                    raise
                rc, out, err = -1, "", str(exc) or "timeout"
        if cmd == "exec" and kernel_retry(err) is not None:
            return rc, out, err
        delay = _retry_delay(idx, err + out, delay)
        if not rc or not probe or not delay or classify_error(err + "\n" + out, command=cmd) not in ("transient", "limited"):
            return rc, out, err
        if deadline is not None:
            left = deadline - time.monotonic()
            if left <= delay:
                return rc, out, err
        wait(delay)
    raise AssertionError


def transport(argv: Sequence[str], timeout: float, stdin_text: str | None = None, *,
              env: dict[str, str] | None = None, deadline: float | None = None) -> tuple[int, str, str]:
    if _subcommand(argv) in _MANAGED_CMDS:
        remaining = timeout if deadline is None else min(timeout, deadline - time.monotonic())
        return _AssignmentRunner(transport, "", None, True)(argv, remaining, stdin_text, env=env)
    penv = process_env(env, deadline=deadline)
    eff_to = timeout if deadline is None else min(timeout, deadline - time.monotonic())
    return _run_process(argv, eff_to, stdin_text, penv)


def _run_process(argv, eff_to, stdin_text, penv):
    if eff_to <= 0:
        return -1, "", "timeout"
    proc = subprocess.run(list(argv), input=stdin_text, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", timeout=eff_to, env=penv, **osutil.no_window_kwargs())
    return proc.returncode, proc.stdout or "", proc.stderr or ""


_MANAGED_CMDS = ("exec", "remove_env", "upload_env")
_READ_ONLY_COLAB_CMDS = frozenset({"sessions", "status", "usage", "ls"})
_IDEMPOTENT_COLAB_CMDS = _READ_ONLY_COLAB_CMDS | {"stop"}


# 只把固定引导程序放到命令行。先关闭库输出，再从当前安装目录导入同一份实现。
_ASSIGNMENT_SCRIPT = r"""
import logging, os, sys
reply = os.dup(1)
with open(os.devnull, "w") as sink:
    os.dup2(sink.fileno(), 1)
    os.dup2(sink.fileno(), 2)
logging.disable(logging.CRITICAL)
sys.path.insert(0, %r)
os.environ["LABMON_STATE"] = %r
from labmon.colab_kernel import child_main
child_main(reply)
os._exit(0)
"""


def assignment_python(colab_bin: str) -> Path | None:
    exe = _resolve_colab_exe(colab_bin)
    if not exe:
        return None
    if os.name == "nt" and exe.suffix.lower() == ".exe":
        sibling = exe.with_name("python.exe")
        return sibling if sibling.is_file() else None
    return _shebang_python(exe)


def _assignment_call(runner, interp, request, deadline, env=None):
    from .state import state_root
    script = _ASSIGNMENT_SCRIPT % (str(Path(__file__).resolve().parents[1]), str(state_root().absolute()))
    args = [str(interp), "-I", "-B", "-c", script]
    if runner is transport:
        env = process_env(env, deadline=deadline)
    timeout = deadline - util.monotonic()
    if timeout <= 0:
        raise subprocess.TimeoutExpired(args, 0)
    data = json.dumps(dict(request, budget=timeout))
    if runner is transport:
        return _run_process(args, timeout, data, env)
    if env is not None and _runner_accepts_env(runner):
        return runner(args, timeout, data, env=env)
    return runner(args, timeout, data)


def cleanup_due(colab_bin, config, auth, *, wait=0, runner=None, key="", python=None, env=None, operation=""):
    from . import colab_kernel

    def clean(target, generation):
        interp = python or assignment_python(colab_bin)
        if interp:
            request = dict(action="cleanup", key=target, generation=generation, endpoint="", name="",
                           config=config, auth=auth)
            _assignment_call(runner or transport, interp, request, util.monotonic() + 8, env)

    colab_kernel.cleanup_due(clean, key=key, wait=wait, operation=operation)


_BLOCKED = ("cooldown", "busy", "create_unknown", "delete_pending", "corrupt", "transient", "stale", "endpoint")
_KERNEL_STATUS = re.compile(r"控制内核 (" + "|".join(_BLOCKED) + r") next_retry_at=(\d{1,12})")
_PROBE_ENUMS = {
    "probe_stage": ("sessions", "ownership", "upload_env", "kernel_budget", "kernel_create", "kernel_attach",
                    "ws_connect", "execute", "guard_status", "launch_check", "parse_reply"),
    "probe_cause": (*_BLOCKED, "create_limit_60s", "create_limit_600s", "kernel_blocked", "timeout",
                    "connection_failed", "execution_error", "identity_conflict", "invalid_reply", "missing_record", "unverified",
                    "auth", "proxy", "offline", "limited", "reclaimed", "other"),
    "exec_state": ("not_sent", "submitted_unknown", "reply_received"),
}


def probe_fields(raw):
    """子进程、供给回执和旧快照共用。只取固定枚举与台账最多四条创建记录的计数。"""
    data = raw if isinstance(raw, Mapping) else {}
    fields = {}
    for key, choices in _PROBE_ENUMS.items():
        value = data.get(key)
        fields[key] = value if type(value) is str and value in choices else None
    for key in ("create_count_60s", "create_count_600s"):
        value = data.get(key)
        fields[key] = value if type(value) is int and 0 <= value <= 4 else None
    return fields


class _KernelFailure(str):
    """保持 runner 的三元组与原有退避判定，诊断不拼进错误文本。"""

    probe: dict

    def __new__(cls, text, fields):
        obj = super().__new__(cls, text)
        obj.probe = probe_fields(fields)
        return obj


def kernel_probe(detail):
    match = _KERNEL_STATUS.fullmatch(detail.strip())
    if match:
        # 旧文本只能还原分类，不能证明本次 execute 未发送。
        return dict(probe_stage="kernel_budget", probe_cause=match[1])
    return {}


def kernel_budget_wait(fields):
    """只认受管执行层在提交前报告的创建或退役冷却。"""
    return (fields.get("exec_state") == "not_sent"
            and fields.get("probe_stage") in ("kernel_budget", "kernel_create")
            and fields.get("probe_cause") in ("create_limit_60s", "create_limit_600s", "cooldown",
                                              "busy", "create_unknown", "delete_pending", "kernel_blocked"))


def kernel_retry(detail):
    match = _KERNEL_STATUS.fullmatch(detail.strip())
    if not match:
        return None
    if match[1] == "corrupt":
        return util.now() + 300
    return float(match[2])


def _reply(out, action):
    status, value = json.loads(out)
    if status == "ok" and isinstance(value, str):
        return 0, value, ""
    if status == "missing":
        status = _MESSAGES["reclaimed"]
        if action == "exec":
            status = _KernelFailure(status, dict(probe_stage="ownership", probe_cause="reclaimed", exec_state="not_sent"))
        return 1, "", status
    if status not in ("timeout", "connection reset") and not _KERNEL_STATUS.fullmatch(status):
        status = failure_summary(str(status), command=action)
    if action == "exec" and isinstance(value, dict):
        status = _KernelFailure(status, value)
    return 1, "", status


def _assignment_result(runner, interp, p, deadline, env):
    def compensate():
        if p["action"] != "exec":
            return
        from . import colab_kernel_ledger as ledger
        with contextlib.suppress(OSError, RuntimeError):
            key = ledger.digest(p["endpoint"]) if p["endpoint"] else ""
            cleanup_due("", p["config"], p["auth"], runner=runner, key=key, python=interp, env=env, operation=p["operation"])

    try:
        rc, out, _ = _assignment_call(runner, interp, p, deadline, env)
        if not rc:
            return _reply(out, p["action"])
        failure = rc, "", "调用失败"
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout
        failure = -1, "", "timeout"
    except (ValueError, TypeError, OSError):
        out = None
        failure = 1, "", "调用失败"
    compensate()
    if p["action"] == "exec" and out:
        with contextlib.suppress(ValueError, TypeError):
            result = _reply(out, "exec")
            if not result[0]:
                return result
    return failure


class _AssignmentRunner:
    def __init__(self, runner, endpoint, python, exec_only):
        self.runner = runner
        self.endpoint = endpoint
        self.python = python
        self.exec_only = exec_only

    def __call__(self, argv, timeout, source, *, env=None, entry=""):
        from .colab_kernel import REUSABLE
        deadline = util.monotonic() + timeout
        config, action = _split_global_opts(argv)
        if self.exec_only and action not in _MANAGED_CMDS:
            return self.runner(argv, timeout, source, env=env)
        interp = self.python or assignment_python(argv[0])
        allowed = (*_MANAGED_CMDS, "upload", "stop") if self.endpoint or self.exec_only else ("sessions",)
        if not interp or action not in allowed:
            return 1, "", "调用失败"
        request = dict(action=action, endpoint=self.endpoint, name=_session(argv)[1], config=config, source=source,
                       reuse=entry in REUSABLE, path=argv[-1] if action.endswith("_env") else "",
                       auth=_option(argv, "--auth"), operation=secrets.token_hex(12),
                       paths=argv[-2:] if action == "upload" else [],
                       idle=float(_option(argv, "--timeout") or timeout))
        return _assignment_result(self.runner, interp, request, deadline, env)


def endpoint_runner(runner: Runner, endpoint: str, *, python: Path | None = None, exec_only=False) -> Runner:
    """统一具名和网页会话。具名通道仅接管执行及其临时文件补删。"""
    return _AssignmentRunner(runner, endpoint, python, exec_only)


def uses_transport(runner):
    return runner is transport or (isinstance(runner, _AssignmentRunner) and runner.runner is transport)


def _runner_accepts_env(runner: Runner) -> bool:
    """检查自定义测试 runner 是否接受 env 关键字参数，保持旧三参 runner 兼容。"""
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind is inspect.Parameter.VAR_KEYWORD or (
            param.name == "env" and param.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
        ):
            return True
    return False


def _new_env(env: Mapping[str, str] | None) -> dict[str, str]:
    """分配只能由池调度重试。仅覆盖子进程副本，保留调用者的其他设置。"""
    return {**os.environ, **(env or {}), "COLAB_CLI_ASSIGN_RETRIES": "0"}


def _invoke(runner, argv, limit, source, env, entry, deadline):
    if runner is transport:
        return transport(argv, limit, source, env=env, deadline=deadline)
    safe_env = env
    if env is not None and not isinstance(env, _ResolvedEnv):
        safe_env = {k: v for k, v in env.items() if k not in _SECRET_ENV_KEYS}
    if isinstance(runner, _AssignmentRunner):
        return runner(argv, limit, source, env=safe_env, entry=entry)
    if safe_env is not None and _runner_accepts_env(runner):
        return runner(argv, limit, source, env=safe_env)
    return runner(argv, limit, source)


def _direct_connection_failed(detail, command):
    """只有直连未收到响应时才沿用代理诊断。服务端 5xx 也属于 transient。"""
    clean = strip_traceback_frames(detail).lower()
    if not clean:
        return True
    kind = classify_error(clean, command=command)
    if kind == "proxy":
        return True
    if extract_http_code(clean) or kind not in ("offline", "transient", "other"):
        return False
    return _connection_kind(clean, command) != "other" or bool(re.search(
        r"remotedisconnected|no (?:http )?response|closed connection without response", clean,
    ))


def _read_with_proxy(command, env, deadline, invoke, board_hosts):
    """端口已断时只发直连。实际代理请求失败后也只补一次，沿用原截止时间。"""
    resolved, (_, reachable) = _proxy_plan(env, deadline=deadline, board_hosts=board_hosts)
    if reachable:
        try:
            result = invoke(_ResolvedEnv(resolved), False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            if classify_error(str(exc), command=command) != "proxy":
                raise
            result = (-1, "", "ProxyError")
        rc, out, err = result
        if not rc or classify_error(err + "\n" + out, command=command) != "proxy":
            return result
        if time.monotonic() >= deadline:
            return rc, "", "ProxyError"
        resolved = _direct_env(resolved)
    try:
        direct = invoke(_ResolvedEnv(resolved), True)
    except (ConnectionError, TimeoutError, socket.gaierror, subprocess.TimeoutExpired):
        return -1, "", "ProxyError"
    except OSError as exc:
        if not _direct_connection_failed(str(exc), command):
            raise
        return -1, "", "ProxyError"
    rc, out, err = direct
    if rc and _direct_connection_failed(err + "\n" + out, command):
        return rc, "", "ProxyError"
    return direct


def colab(runner: Runner, argv: Sequence[str], timeout: float, source: str | None = None, *,
          entry: str = "", wait: Callable[[float], None] = time.sleep,
          deadline: float | None = None, idempotent: bool = False,
          env: Mapping[str, str] | None = None, endpoint: str | None = None,
          board_hosts: Sequence[str] = ()) -> tuple[int, str, str]:
    """exec、upload、stop 可传 endpoint。保留原逻辑参数作会话锁键，不用合成名称执行 CLI。"""
    if endpoint is not None:
        runner = endpoint_runner(runner, endpoint)
    command = _subcommand(argv)
    if command == "new":
        merged_env = _new_env(env)
    else:
        merged_env = {**os.environ, **env} if env is not None else None
    if deadline is None:
        deadline = time.monotonic() + timeout
    if runner is transport and command in _MANAGED_CMDS:
        runner = endpoint_runner(runner, "", exec_only=True)
    def invoke(rem):
        limit = timeout if rem is None else min(timeout, rem)
        if command in _READ_ONLY_COLAB_CMDS and (uses_transport(runner) or (env is not None and _runner_accepts_env(runner))):
            def read(selected, direct):
                # 独立心跳要读清单，代理故障后的直连最多占用 5 秒。
                budget = min(limit, 5.0) if direct and command == "sessions" else limit
                return _invoke(runner, argv, min(budget, deadline - time.monotonic()), source, selected, entry, deadline)
            return _read_with_proxy(command, merged_env, deadline, read, board_hosts)
        return _invoke(runner, argv, limit, source, merged_env, entry, deadline)

    allow_retry = (
        (command == "exec" and not isinstance(runner, _AssignmentRunner) and entry in ("relay_probe", "launch_check", "guard_status"))
        or (idempotent and command in _IDEMPOTENT_COLAB_CMDS)
    )
    return _call(
        argv,
        invoke,
        probe=allow_retry,
        wait=wait,
        deadline=deadline,
    )


def run(argv: list[str], *, timeout: float, env: dict[str, str] | None = None,
        deadline: Optional[float] = None, board_hosts: Sequence[str] = ()) -> subprocess.CompletedProcess[str]:
    rc, out, err = colab(transport, argv, timeout, env=env, deadline=deadline, board_hosts=board_hosts,
                         idempotent=_subcommand(argv) in ("usage", "sessions", "status"))
    return subprocess.CompletedProcess(argv, rc, out, err)


_COLAB_NUM = r"((?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?)(?=$|[\s,;/)])"
_COLAB_BALANCE_RE = re.compile(
    r"(?:(?:^|\n)\s*(?:current\s+balance|compute\s+units?\s+balance|balance)"
    r"|\b(?:current|compute\s+units?)\s+balance)(?:\s*\([^)]*\))?\s*[:=]?\s*~?\s*" + _COLAB_NUM,
    re.IGNORECASE,
)
_COLAB_RATE_RE = re.compile(
    r"\b(?:(?:usage|consumption|burn|compute|current)\s+rate(?:\s*\([^)]*\))?\s*[:=]?"
    r"|rate(?:\s*\([^)]*\))?\s*[:=])\s*~?\s*" + _COLAB_NUM,
    re.IGNORECASE,
)
_COLAB_RATE_UNIT_RE = re.compile(r"(?<![0-9,.])" + _COLAB_NUM + r"\s*(?:compute\s+units?|cu)\s*/\s*(?:hr|hour|h)\b", re.IGNORECASE)
_COLAB_ACTIVE_RE = re.compile(r"(?:^|\n)\s*active\s+assignments(?:\s*\([^)]*\))?\s*[:=]?\s*([0-9]+)(?=$|\s)", re.IGNORECASE)


def find_colab_bin(explicit: str | None = None) -> str:
    """按 --colab-bin → PATH 中的 colab → ~/.local/bin/colab 顺序查找 google-colab-cli 可执行文件。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        resolved = shutil.which(explicit)
        if resolved:
            return resolved
        raise FileNotFoundError(f"指定的 colab 可执行文件不存在或不可执行：{explicit}")
    found = shutil.which("colab")
    if found:
        return found
    local_bin = Path("~/.local/bin/colab").expanduser()
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    raise FileNotFoundError(
        "未找到 google-colab-cli（colab 命令）。请在本机安装并登录：\n"
        "  pip install google-colab-cli   # 或 pipx install google-colab-cli\n"
        "  colab usage\n"
        "若已安装在其他路径，可用 --colab-bin /path/to/colab 指定。"
    )


def parse_colab_usage(text: str) -> dict:
    """解析 `colab usage` 输出中的 Current balance、Usage rate、Active assignments（先剥离 ANSI 转义码，支持千位分隔符与字段边界）。"""
    clean = strip_traceback_frames(text)
    out: dict = {}
    m = _COLAB_BALANCE_RE.search(clean)
    if m:
        out["balance"] = round(float(m.group(1).replace(",", "")), 2)
    m = _COLAB_RATE_RE.search(clean) or _COLAB_RATE_UNIT_RE.search(clean)
    if m:
        out["rate"] = round(float(m.group(1).replace(",", "")), 2)
    m = _COLAB_ACTIVE_RE.search(clean)
    if m:
        out["active"] = int(m.group(1))
    return out
