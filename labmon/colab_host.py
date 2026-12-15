"""Colab 池供给侧本机常驻守护 `labmon colab host`（唯一实现，#1170）。

核心架构红线：
- Google OAuth 凭据（`colab login` 与 Google Drive `refresh_token`）永不离开供给侧池主本机；
- 守护通过出站 HTTPS 长轮询接入看板（支持多入口自动切流、免公网暴露），仅使用专用受限 Provider 令牌（`lmcp_`）；
- 本地持久化控制代次 `control_gen`、在途 `op_id` 与近期幂等结果；进程重启后先只读核对 `colab sessions` 再接新单；
- 完整供给闭环：领单 `colab new` → 走 #1168 安全通道下发 `EphemeralAgent` zipapp 启动实例 → 定期同步 `colab usage`
  与按需调用 #1172 `colab_drive` 短时 token 同步及池空间汇总 → 低频 kernel 保活 → 两阶段 `colab stop` 确权释放；
- 幂等 `stop` 与只读 `sessions`/`usage` 在 `deadline` 预算内对 `SSLError: UNEXPECTED_EOF_WHILE_READING` 等瞬断做有界重试，
  `colab new` 绝不盲目自动重试；严格拦截对非托管且未收编个人手工会话的任何操作。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import platform as PYPLAT
import plistlib
import re
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import agent as AG
from . import client as CL
from . import colab_cli as CC
from . import colab_drive as CD
from . import colab_launch as CLN
from . import colab_relay as CR
from . import colabpool as CLP
from . import ephemeral as EP
from . import labmon_ephemeral as LE
from . import service as SV
from . import util
from . import workerctl as W
from .state import load_json, state_root, write_atomic

HOST_VERSION = "1.0"
DEFAULT_POLL_TIMEOUT_S = 20.0
DEFAULT_HEARTBEAT_S = 30.0
DEFAULT_USAGE_SYNC_S = float(EP.COLAB_SYNC_EVERY_S)  # 15 分钟
DEFAULT_KEEPALIVE_S = float(CLN.DEFAULT_KEEPALIVE_S)  # 5 分钟
DEFAULT_STOP_DEADLINE_S = 90.0
DEFAULT_READ_DEADLINE_S = 45.0
DEFAULT_NEW_TIMEOUT_S = 90.0
MAX_COMPLETED_OPS = 200
SINGLE_SHAPE_ACCELS = frozenset({"L4", "v5e1", "v6e1"})
GPU_ACCELS = frozenset({"A100", "H100", "G4", "L4", "T4"})
TPU_ACCELS = frozenset({"v5e1", "v6e1"})

_SESSION_LINE_RE = re.compile(
    r"^\s*\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s*\|\s*Hardware:\s*(?P<hw>[^|\n]+?)"
    r"(?:\s*\|\s*Shape:\s*(?P<shape>[^|\n]+?))?"
    r"(?:\s*\|\s*Variant:\s*(?P<variant>[^|\n]+?))?"
    r"(?:\s*\|\s*Status:\s*(?P<status>[^|\n]+?))?\s*$",
    re.M,
)
_NO_SESSIONS_RE = re.compile(r"no active sessions|session.+not found|no sessions found", re.I)

HttpRequester = Callable[[str, str, str, Mapping[str, Any] | None, float], tuple[int, dict[str, Any]]]


# ==============================================================================
# google-colab-cli 0.8.0+ 参数构造、输出解析与瞬断重试封装
# ==============================================================================

def parse_colab_sessions(output: str, *, rc: int = 0) -> tuple[list[dict[str, Any]], str | None]:
    """解析 `colab sessions`（兼容无会话退出码 1 与 0.8.0 三行版本更新提示）。返回 (sessions, error_or_none)。"""
    clean = CC.strip_update_notice(output)
    sessions: list[dict[str, Any]] = []
    for m in _SESSION_LINE_RE.finditer(clean):
        name = m.group("name").strip()
        hw = m.group("hw").strip()
        accel = "CPU" if hw.upper() in ("NONE", "CPU", "") else hw
        shape = (m.group("shape") or "").strip()
        high_mem = bool(re.search(r"high[_ -]?ram|high[_ -]?mem", shape, re.I))
        variant = (m.group("variant") or "").strip()
        status = (m.group("status") or "ACTIVE").strip()
        sessions.append({
            "name": name,
            "endpoint": m.group("endpoint").strip(),
            "accel": accel,
            "high_mem": high_mem,
            "variant": variant,
            "status": status,
            "managed": CLP.is_managed_session_name(name),
        })
    if sessions:
        return sessions, None
    if _NO_SESSIONS_RE.search(clean) or (rc == 0 and not clean):
        return [], None
    if rc != 0:
        return [], clean or f"colab sessions 退出码 {rc}"
    return [], None


def build_colab_new_argv(
    colab_bin: str,
    session_name: str,
    *,
    accel: str = "T4",
    high_mem: bool = False,
    colab_config: str | None = None,
) -> list[str]:
    """按 google-colab-cli 0.8.0 参数规范构造 `colab [--config P] new -s <name> [--gpu|--tpu] [--high-mem]`。"""
    extra: list[str] = []
    acc_clean = str(accel or "CPU").strip()
    if acc_clean.upper() in GPU_ACCELS:
        extra.extend(["--gpu", acc_clean.upper()])
    elif acc_clean.lower() in TPU_ACCELS:
        extra.extend(["--tpu", acc_clean.upper()])
    if high_mem and acc_clean not in SINGLE_SHAPE_ACCELS:
        extra.append("--high-mem")
    return CR.build_colab_argv(colab_bin, "new", colab_config=colab_config, server=session_name, extra_args=extra)


def list_colab_sessions(
    runner: CR.Runner,
    colab_bin: str,
    *,
    colab_config: str | None = None,
    timeout: float = 30.0,
    deadline: float | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> tuple[list[dict[str, Any]], str | None, str]:
    """只读列出本账号全部活跃 Colab 会话（在 deadline 预算内对 SSLError/transient 瞬断做有界重试）。
    返回 (sessions, error_or_none, error_kind)。"""
    argv = CR.build_colab_argv(colab_bin, "sessions", colab_config=colab_config)
    eff_deadline = deadline if deadline is not None else (time.monotonic() + DEFAULT_READ_DEADLINE_S)
    try:
        rc, out, err = CC.colab(runner, argv, timeout, wait=wait, deadline=eff_deadline, idempotent=True)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        return [], detail, CC.classify_error(detail, command="sessions")
    combined = "\n".join(x for x in (out, err) if x)
    sessions, parse_err = parse_colab_sessions(combined, rc=rc)
    if parse_err is None:
        return sessions, None, ""
    return [], parse_err, CC.classify_error(combined, command="sessions")


def read_colab_usage(
    runner: CR.Runner,
    colab_bin: str,
    *,
    colab_config: str | None = None,
    timeout: float = 30.0,
    deadline: float | None = None,
    wait: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """只读调用 `colab usage` 并解析 CU 余额/速率/活跃数（剥离 0.8.0 更新提示并支持 transient 有界重试）。"""
    argv = CR.build_colab_argv(colab_bin, "usage", colab_config=colab_config)
    eff_deadline = deadline if deadline is not None else (time.monotonic() + DEFAULT_READ_DEADLINE_S)
    try:
        rc, out, err = CC.colab(runner, argv, timeout, wait=wait, deadline=eff_deadline, idempotent=True)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        return None, detail, CC.classify_error(detail, command="usage")
    combined = CC.strip_update_notice("\n".join(x for x in (out, err) if x))
    if rc != 0:
        return None, combined or f"colab usage 退出码 {rc}", CC.classify_error(combined, command="usage")
    parsed = EP.parse_colab_usage(combined)
    if not parsed:
        return None, "无法解析 colab usage 输出", CC.classify_error(combined, command="usage")
    return parsed, None, ""


def stop_colab_session(
    runner: CR.Runner,
    colab_bin: str,
    session_name: str,
    *,
    colab_config: str | None = None,
    timeout: float = 60.0,
    deadline: float | None = None,
    wait: Callable[[float], None] = time.sleep,
    verify_sessions: bool = True,
) -> dict[str, Any]:
    """两阶段幂等 `colab stop`：在 deadline 预算内对 SSLError 等瞬断做有界重试，随后复查 sessions 确权消失。"""
    eff_deadline = deadline if deadline is not None else (time.monotonic() + DEFAULT_STOP_DEADLINE_S)
    argv = CR.build_colab_argv(colab_bin, "stop", colab_config=colab_config, server=session_name)
    try:
        rc, out, err = CC.colab(runner, argv, timeout, wait=wait, deadline=eff_deadline, idempotent=True)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "error": detail, "error_kind": CC.classify_error(detail, command="stop"),
        }
    combined = CC.strip_update_notice("\n".join(x for x in (out, err) if x))
    if rc != 0 and not _NO_SESSIONS_RE.search(combined):
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "error": combined or f"colab stop 退出码 {rc}",
            "error_kind": CC.classify_error(combined, command="stop"),
        }
    if not verify_sessions:
        return {"ok": True, "confirmed": True, "session_name": session_name}
    sessions, ls_err, ls_kind = list_colab_sessions(
        runner, colab_bin, colab_config=colab_config, timeout=min(30.0, timeout), deadline=eff_deadline, wait=wait,
    )
    if ls_err is not None:
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "error": f"stop 执行后复核 sessions 失败：{ls_err}", "error_kind": ls_kind or "transient",
        }
    still_there = any(s["name"] == session_name for s in sessions)
    if still_there:
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "error": f"执行 colab stop 后会话 {session_name} 仍存在于活跃列表中",
            "error_kind": "other",
        }
    return {"ok": True, "confirmed": True, "session_name": session_name, "sessions": sessions}


# ==============================================================================
# 本地持久化幂等状态（control_gen + 在途 op_id + 已完成结果缓存）
# ==============================================================================

def _pool_slug(pool_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", str(pool_id or "").strip().lower()) or "default"


def default_host_state_path(pool_id: str) -> Path:
    return state_root() / "colab_host" / f"{_pool_slug(pool_id)}.json"


def default_host_token_path(pool_id: str) -> Path:
    cfg = Path(os.environ.get("LABMON_CONFIG_DIR") or "~/.config/labmon").expanduser()
    return cfg / "colab_host" / f"{_pool_slug(pool_id)}.token"


class ProviderLocalState:
    """供给侧本地持久化状态：记录已接受控制代次、在途 op_id、已完成幂等回执与托管会话映射。"""

    def __init__(self, path: Path, pool_id: str) -> None:
        self.path = path
        self.pool_id = pool_id
        self._lock = threading.Lock()
        self.data = self._load()

    def _blank(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "pool_id": self.pool_id,
            "control_gen": 0,
            "inflight_ops": {},
            "completed_ops": {},
            "managed_sessions": {},
        }

    def _load(self) -> dict[str, Any]:
        raw = load_json(self.path, None)
        st = self._blank()
        if not isinstance(raw, dict):
            return st
        st["control_gen"] = int(raw.get("control_gen") or 0)
        if isinstance(raw.get("inflight_ops"), dict):
            st["inflight_ops"] = {str(k): dict(v) for k, v in raw["inflight_ops"].items() if isinstance(v, dict)}
        if isinstance(raw.get("completed_ops"), dict):
            st["completed_ops"] = {str(k): dict(v) for k, v in raw["completed_ops"].items() if isinstance(v, dict)}
        if isinstance(raw.get("managed_sessions"), dict):
            st["managed_sessions"] = {str(k): dict(v) for k, v in raw["managed_sessions"].items() if isinstance(v, dict)}
        return st

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        comp = self.data["completed_ops"]
        if len(comp) > MAX_COMPLETED_OPS:
            keys = sorted(comp.keys(), key=lambda k: float(comp[k].get("_done_at") or 0))
            for old_k in keys[: len(comp) - MAX_COMPLETED_OPS]:
                comp.pop(old_k, None)
        write_atomic(self.path, json.dumps(self.data, ensure_ascii=False, indent=1), mode=0o600)

    def control_gen(self) -> int:
        with self._lock:
            return int(self.data.get("control_gen") or 0)

    def accept_control_gen(self, gen: int | None) -> bool:
        """校验并推进本地控制代次：拒绝旧代次重放（None 或 >= 当前代次均接受）。"""
        if gen is None:
            return True
        with self._lock:
            cur = int(self.data.get("control_gen") or 0)
            if int(gen) < cur:
                return False
            if int(gen) > cur:
                self.data["control_gen"] = int(gen)
                self._save_unlocked()
            return True

    def completed_result(self, op_id: str) -> dict[str, Any] | None:
        with self._lock:
            res = self.data["completed_ops"].get(op_id)
            return dict(res) if isinstance(res, dict) else None

    def mark_inflight(self, op_id: str, rec: Mapping[str, Any]) -> None:
        with self._lock:
            self.data["inflight_ops"][op_id] = dict(rec)
            self._save_unlocked()

    def mark_completed(self, op_id: str, result: Mapping[str, Any], *, now: float) -> None:
        with self._lock:
            self.data["inflight_ops"].pop(op_id, None)
            saved = dict(result)
            saved["_done_at"] = round(now, 3)
            self.data["completed_ops"][op_id] = saved
            self._save_unlocked()

    def inflight_items(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [(k, dict(v)) for k, v in self.data["inflight_ops"].items()]

    def note_managed_session(self, session_name: str, info: Mapping[str, Any]) -> None:
        with self._lock:
            cur = dict(self.data["managed_sessions"].get(session_name) or {})
            cur.update(info)
            self.data["managed_sessions"][session_name] = cur
            self._save_unlocked()

    def drop_managed_session(self, session_name: str) -> None:
        with self._lock:
            if session_name in self.data["managed_sessions"]:
                self.data["managed_sessions"].pop(session_name, None)
                self._save_unlocked()

    def managed_sessions(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self.data["managed_sessions"].items()}


# ==============================================================================
# 多看板出站 HTTPS 切流传输层（复接看板内网/公网双入口与 409 standby 切主）
# ==============================================================================

class BoardTransport:
    """供给侧出站 HTTPS 客户端：仅带 lmcp_ 令牌、自动绕过代理直连内网并支持多看板入口切流。"""

    def __init__(
        self,
        urls: Sequence[str],
        token: str,
        *,
        ca: str | None = None,
        requester: HttpRequester | None = None,
    ) -> None:
        clean_urls = [str(u).strip().rstrip("/") for u in urls if str(u).strip()]
        if not clean_urls:
            raise ValueError("至少需要一个看板地址 --url")
        self.urls = clean_urls
        self.token = str(token).strip()
        self.ca = ca
        self._idx = 0
        self._requester = requester

    def _ssl_ctx(self, url: str) -> ssl.SSLContext | None:
        if not url.startswith("https://"):
            return None
        if self.ca and Path(self.ca).is_file():
            return ssl.create_default_context(cafile=self.ca)
        return ssl.create_default_context()

    def _http_once(self, base: str, method: str, path: str, body: Mapping[str, Any] | None, timeout: float) -> tuple[int, dict[str, Any]]:
        if self._requester is not None:
            return self._requester(base, method, path, body, timeout)
        url = base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": f"labmon-colab-host/{HOST_VERSION}",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = CL.opener(self._ssl_ctx(url))
        try:
            with opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            try:
                raw = (exc.read() or b"").decode("utf-8", errors="replace")
                parsed = json.loads(raw) if raw.strip() else {}
            except ValueError:
                parsed = {"error": str(exc)}
            finally:
                try:
                    exc.close()
                except Exception:
                    pass
            return int(exc.code), parsed if isinstance(parsed, dict) else {"error": str(exc)}
        except (OSError, urllib.error.URLError) as exc:
            return 0, {"error": str(exc)}

    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None, *, timeout: float = 30.0) -> tuple[int, dict[str, Any]]:
        """向当前主入口发请求；网络不可达、503 重启或 409 standby 时自动轮换切换下一看板入口。"""
        n = len(self.urls)
        last_code = 0
        last_body: dict[str, Any] = {"error": "无可用看板入口"}
        for step in range(n):
            idx = (self._idx + step) % n
            code, data = self._http_once(self.urls[idx], method, path, body, timeout)
            last_code, last_body = code, data
            if code == 200:
                self._idx = idx
                return code, data
            if code in (401, 403, 400, 404):
                return code, data
            if code == 409 and data.get("standby"):
                continue
            if code in (0, 502, 503, 504):
                continue
            return code, data
        return last_code, last_body


# ==============================================================================
# 供给侧本机常驻守护核心（重连对账、领单闭环、用量/Drive 同步、低频保活、两阶段停卡）
# ==============================================================================

class ColabHostDaemon:
    """Colab 池供给侧本机常驻守护。支持离线合成 Runner + HttpRequester + 确定性时钟单测。"""

    def __init__(
        self,
        *,
        pool_id: str,
        urls: Sequence[str],
        token: str,
        ca: str | None = None,
        colab_bin: str | None = None,
        colab_config: str | None = None,
        drive_remote: str | None = None,
        pool_root: str | None = None,
        state_path: Path | None = None,
        poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
        usage_sync_s: float = DEFAULT_USAGE_SYNC_S,
        keepalive_s: float = DEFAULT_KEEPALIVE_S,
        runner: CR.Runner | None = None,
        requester: HttpRequester | None = None,
        drive_auth: CD.DriveAuthProvider | None = None,
        clock: Callable[[], float] = util.now,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.pool_id = CLP.canonical_pool_id(pool_id)
        self.colab_bin = colab_bin or "colab"
        self.colab_config = colab_config
        self.drive_remote = drive_remote
        self.pool_root = pool_root
        self.poll_timeout_s = max(0.0, float(poll_timeout_s))
        self.usage_sync_s = max(60.0, float(usage_sync_s))
        self.keepalive_s = max(60.0, float(keepalive_s))
        self.runner: CR.Runner = CC.transport if runner is None else runner
        self.transport = BoardTransport(urls, token, ca=ca, requester=requester)
        self.state = ProviderLocalState(state_path or default_host_state_path(self.pool_id), self.pool_id)
        self.drive_auth = drive_auth
        self.clock = clock
        self.sleep = sleep
        self.stop_ev = threading.Event()
        self.reconciled = False
        self._last_usage_sync = 0.0
        self._pool_members: list[str] = [CLP.colab_pool_owner(self.pool_id) or ""]

    def _is_owned_locally(self, session_name: str, payload: Mapping[str, Any] | None = None) -> bool:
        """双端红线：仅托管前缀 labmon-pool-*、本地托管表已登记或已明确授权收编的会话允许操作。"""
        if CLP.is_managed_session_name(session_name):
            return True
        if isinstance(payload, Mapping) and payload.get("adopted") is True:
            return True
        managed = self.state.managed_sessions().get(session_name)
        return isinstance(managed, dict) and bool(managed.get("adopted") or managed.get("managed"))

    def _enrich_sessions(self, raw_sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        m_map = self.state.managed_sessions()
        out: list[dict[str, Any]] = []
        for s in raw_sessions:
            item = dict(s)
            loc = m_map.get(item["name"])
            if loc:
                item["adopted"] = bool(loc.get("adopted"))
                item["host_id"] = loc.get("host_id")
                item["instance_id"] = loc.get("instance_id")
                item["remote_pid"] = loc.get("remote_pid")
            else:
                item.setdefault("adopted", False)
            out.append(item)
        return out

    def _collect_usage_and_drive(self, *, force: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        now = self.clock()
        if not force and self._last_usage_sync > 0 and (now - self._last_usage_sync) < self.usage_sync_s:
            return None, None
        usage, _err, _kind = read_colab_usage(self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep)
        self._last_usage_sync = now
        drive_sum: dict[str, Any] | None = None
        if self.drive_remote and self.pool_root:
            try:
                dr = EP.read_drive_quota(
                    self.drive_remote, quiet=True, pool_root=self.pool_root, pool_members=self._pool_members,
                )
                if isinstance(dr, dict):
                    scan = dr.get("scan")
                    if isinstance(scan, dict) and isinstance(scan.get("pool_summary"), dict):
                        drive_sum = dict(scan["pool_summary"])
            except Exception:  # noqa: BLE001 — Drive 统计失败绝不阻断 CU 同步与守护主循环
                pass
        return usage, drive_sum

    def send_heartbeat(self, *, sessions: list[dict[str, Any]] | None = None, include_usage: bool = False) -> tuple[int, dict[str, Any]]:
        if sessions is None:
            raw_s, _err, _kind = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep)
            sessions = self._enrich_sessions(raw_s)
        else:
            sessions = self._enrich_sessions(sessions)
        usage, drive_sum = self._collect_usage_and_drive(force=include_usage)
        body: dict[str, Any] = {
            "version": HOST_VERSION,
            "os": f"{PYPLAT.system().lower()}/{PYPLAT.machine().lower()}",
            "host_label": socket.gethostname()[:60],
            "reconciled": self.reconciled,
            "control_gen": self.state.control_gen(),
            "drive_available": bool(self.drive_auth is not None or self.drive_remote),
            "inflight_ops": [k for k, _ in self.state.inflight_items()],
            "sessions": sessions,
        }
        if usage:
            body["usage"] = usage
        if drive_sum:
            body["drive_summary"] = drive_sum
        code, resp = self.transport.request("POST", "/api/colab/provider/heartbeat", body, timeout=30.0)
        if code == 200 and isinstance(resp.get("pool_members"), list):
            self._pool_members = [str(m) for m in resp["pool_members"] if m]
        return code, resp

    def reconcile_on_startup(self) -> dict[str, Any]:
        """进程启动/重启后先只读核对 `colab sessions`，收敛本地持久化的在途 `op_id` 后才接新单。"""
        sessions, ls_err, ls_kind = list_colab_sessions(
            self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep,
        )
        if ls_err is not None:
            return {"ok": False, "error": ls_err, "error_kind": ls_kind, "reconciled_ops": []}
        by_name = {s["name"]: s for s in sessions}
        reconciled_ops: list[dict[str, Any]] = []
        now = self.clock()
        for op_id, rec in self.state.inflight_items():
            op = str(rec.get("op") or "")
            sname = str(rec.get("session_name") or "")
            if op == "new":
                found = by_name.get(sname)
                if found is not None:
                    self.state.note_managed_session(sname, {"managed": True, "adopted": False, "started_at": now})
                    ack_body: dict[str, Any] = {
                        "op_id": op_id, "op": "new", "ok": True, "reconciled": True,
                        "session_name": sname, "endpoint": found["endpoint"],
                        "accel": found["accel"], "high_mem": found["high_mem"],
                    }
                else:
                    ack_body = {
                        "op_id": op_id, "op": "new", "ok": False, "reconciled": True,
                        "session_name": sname, "error_kind": "lost",
                        "error": f"供给侧重启对账确认会话 {sname} 未在 Colab 服务端创建",
                    }
                self.transport.request("POST", "/api/colab/provider/ack", ack_body, timeout=30.0)
                self.state.mark_completed(op_id, ack_body, now=now)
                reconciled_ops.append(ack_body)
            elif op == "stop":
                if sname not in by_name:
                    self.state.drop_managed_session(sname)
                    ack_body = {
                        "op_id": op_id, "op": "stop", "ok": True, "confirmed": True, "reconciled": True,
                        "session_name": sname, "host_id": rec.get("host_id"), "instance_id": rec.get("instance_id"),
                    }
                elif self._is_owned_locally(sname, rec):
                    res = stop_colab_session(self.runner, self.colab_bin, sname, colab_config=self.colab_config, wait=self.sleep)
                    if res.get("confirmed"):
                        self.state.drop_managed_session(sname)
                    ack_body = {
                        "op_id": op_id, "op": "stop", "reconciled": True,
                        "host_id": rec.get("host_id"), "instance_id": rec.get("instance_id"), **res,
                    }
                else:
                    ack_body = {
                        "op_id": op_id, "op": "stop", "ok": False, "confirmed": False, "reconciled": True,
                        "session_name": sname, "error_kind": "forbidden", "error": "拒绝停止非托管且未收编的个人手工会话",
                    }
                self.transport.request("POST", "/api/colab/provider/ack", ack_body, timeout=30.0)
                self.state.mark_completed(op_id, ack_body, now=now)
                reconciled_ops.append(ack_body)

        self.reconciled = True
        self.send_heartbeat(sessions=sessions, include_usage=True)
        return {"ok": True, "sessions": sessions, "reconciled_ops": reconciled_ops}

    def _exec_new(self, op_id: str, payload: Mapping[str, Any], control_gen: int | None) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        accel = str(payload.get("accel") or "T4").strip()
        high_mem = bool(payload.get("high_mem"))
        if not sname or not CLP.is_managed_session_name(sname):
            return {"op_id": op_id, "op": "new", "ok": False, "error_kind": "forbidden", "error": "新建托管会话名必须带 labmon-pool- 前缀"}
        now = self.clock()
        self.state.mark_inflight(op_id, {
            "op": "new", "session_name": sname, "accel": accel, "high_mem": high_mem,
            "started_at": round(now, 3), "control_gen": control_gen,
        })
        argv = build_colab_new_argv(self.colab_bin, sname, accel=accel, high_mem=high_mem, colab_config=self.colab_config)
        try:
            rc, out, err = CC.colab(self.runner, argv, DEFAULT_NEW_TIMEOUT_S, wait=self.sleep, idempotent=False)
        except (OSError, subprocess.SubprocessError) as exc:
            detail = str(exc)
            kind = CC.classify_error(detail, command="new")
            return {"op_id": op_id, "op": "new", "ok": False, "session_name": sname, "error": detail, "error_kind": kind}
        combined = CC.strip_update_notice("\n".join(x for x in (out, err) if x))
        if rc != 0:
            kind = CC.classify_error(combined, command="new")
            code_map = {"capacity": 412, "limited": 429, "ineligible": 400}
            return {
                "op_id": op_id, "op": "new", "ok": False, "session_name": sname,
                "error": combined or f"colab new 退出码 {rc}", "error_kind": kind,
                **({"http_code": code_map[kind]} if kind in code_map else {}),
            }
        # 分配成功：记本地托管表、查真实 sessions 信息并顺带同步 usage
        self.state.note_managed_session(sname, {"managed": True, "adopted": False, "accel": accel, "high_mem": high_mem, "started_at": round(now, 3)})
        sessions, _err, _k = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep)
        found = next((s for s in sessions if s["name"] == sname), None)
        res = {
            "op_id": op_id, "op": "new", "ok": True, "session_name": sname,
            "endpoint": found["endpoint"] if found else "",
            "accel": found["accel"] if found else accel,
            "high_mem": found["high_mem"] if found else high_mem,
        }
        self._collect_usage_and_drive(force=True)
        return res

    def _exec_launch_worker(self, op_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        if not sname or not self._is_owned_locally(sname, payload):
            return {"op_id": op_id, "op": "launch_worker", "ok": False, "error_kind": "forbidden",
                    "error": f"拒绝向未纳管个人手工会话 {sname!r} 下发 worker"}
        hid = str(payload.get("host_id") or "").strip()
        iid = str(payload.get("instance_id") or "").strip()
        proj = str(payload.get("project") or "").strip()
        env: dict[str, str] = {}
        if payload.get("agent_token"):
            env["LABMON_AGENT_TOKEN"] = str(payload["agent_token"])
        if payload.get("board_url"):
            env["LABMON_URL"] = str(payload["board_url"])
        env["LABMON_MANAGED_RELEASE"] = "1"
        if payload.get("attempt_id"):
            env["LABMON_ATTEMPT_ID"] = str(payload["attempt_id"])
        argv_remote = ["ephemeral", "--project", proj, "--host-id", hid]
        if iid:
            argv_remote.extend(["--instance-id", iid])
        if payload.get("root"):
            argv_remote.extend(["--root", str(payload["root"])])
        if payload.get("jobs"):
            argv_remote.extend(["--jobs", str(payload["jobs"])])
        remote_args: dict[str, Any] = {
            "argv": argv_remote,
            "env": env,
            "cwd": str(payload.get("cwd") or "/content"),
            "log": f"{LE.LAUNCH_DIR}/{hid or sname}.log",
            "zipapp_path": f"{LE.LAUNCH_DIR}/labmon_colab.pyz",
            "zipapp_b64": base64.b64encode(W.worker_zipapp_bytes()).decode("ascii"),
        }
        try:
            started = CR.exec_remote(
                self.runner, self.colab_bin, "launch_detached", remote_args,
                colab_config=self.colab_config, server=sname, timeout=CLN.SPAWN_TIMEOUT_S, wait=self.sleep,
            )
        except CR.ProbeError as exc:
            return {"op_id": op_id, "op": "launch_worker", "ok": False, "session_name": sname, "error": str(exc), "error_kind": exc.kind}
        if started.get("error"):
            return {"op_id": op_id, "op": "launch_worker", "ok": False, "session_name": sname, "error": str(started["error"]), "error_kind": "other"}
        pid = int(started.get("pid") or 0)
        self.state.note_managed_session(sname, {
            "managed": CLP.is_managed_session_name(sname),
            "adopted": bool(payload.get("adopted")),
            "host_id": hid or None,
            "instance_id": iid or None,
            "remote_pid": pid or None,
            "last_keepalive_at": round(self.clock(), 3),
        })
        return {"op_id": op_id, "op": "launch_worker", "ok": True, "session_name": sname, "host_id": hid, "instance_id": iid, "pid": pid}

    def _exec_stop(self, op_id: str, payload: Mapping[str, Any], control_gen: int | None) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        hid = payload.get("host_id")
        iid = payload.get("instance_id")
        if not sname or not self._is_owned_locally(sname, payload):
            return {
                "op_id": op_id, "op": "stop", "ok": False, "confirmed": False, "session_name": sname,
                "error_kind": "forbidden", "error": f"拒绝停止外部未纳管个人手工会话 {sname!r}",
            }
        self.state.mark_inflight(op_id, {
            "op": "stop", "session_name": sname, "host_id": hid, "instance_id": iid,
            "adopted": bool(payload.get("adopted")), "started_at": round(self.clock(), 3), "control_gen": control_gen,
        })
        res = stop_colab_session(self.runner, self.colab_bin, sname, colab_config=self.colab_config, wait=self.sleep)
        if res.get("confirmed"):
            self.state.drop_managed_session(sname)
            self._collect_usage_and_drive(force=True)
        return {"op_id": op_id, "op": "stop", "host_id": hid, "instance_id": iid, **res}

    def _exec_drive_sync(self, op_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        action = str(payload.get("action") or "").strip()
        if not sname or not self._is_owned_locally(sname, payload):
            return {"op_id": op_id, "op": "drive_sync", "ok": False, "error_kind": "forbidden", "error": "拒绝操作未纳管个人会话"}
        provider = self.drive_auth or CD.DriveAuthProvider(remote=self.drive_remote, clock=self.clock, sleep=self.sleep)
        try:
            res = CD.run_remote_drive_action(
                action,
                dict(payload.get("args") or {}),
                auth_provider=provider,
                colab_bin=self.colab_bin,
                colab_config=self.colab_config,
                server=sname,
                runner=self.runner,
                wait=self.sleep,
            )
            return {"op_id": op_id, "op": "drive_sync", "ok": True, "session_name": sname, "result": res}
        except Exception as exc:  # noqa: BLE001 — Drive 同步失败结构化回传，不泄露 OAuth 凭据
            return {"op_id": op_id, "op": "drive_sync", "ok": False, "session_name": sname, "error": provider.redact(str(exc)), "error_kind": "other"}

    def handle_command(self, cmd: Mapping[str, Any]) -> dict[str, Any]:
        """执行单条受限白名单指令并回传结构化 ack（幂等去重 + control_gen 校验 + 白名单校验）。"""
        op_id = str(cmd.get("op_id") or "").strip()
        op = str(cmd.get("op") or "").strip()
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), Mapping) else {}
        cgen = cmd.get("control_gen")
        gen_int = int(cgen) if isinstance(cgen, int) and not isinstance(cgen, bool) else None

        if op not in AG.PROVIDER_ALLOWED_OPS:
            ack = {"op_id": op_id, "op": op, "ok": False, "error_kind": "forbidden", "error": f"操作 {op!r} 不在供给侧白名单内"}
            self.transport.request("POST", "/api/colab/provider/ack", ack, timeout=30.0)
            return ack

        prev = self.state.completed_result(op_id)
        if prev is not None:
            prev.pop("_done_at", None)
            self.transport.request("POST", "/api/colab/provider/ack", prev, timeout=30.0)
            return prev

        if not self.state.accept_control_gen(gen_int):
            ack = {"op_id": op_id, "op": op, "ok": False, "error_kind": "stale_gen", "error": "拒绝旧控制代次指令重放"}
            self.transport.request("POST", "/api/colab/provider/ack", ack, timeout=30.0)
            return ack

        if op == "ping":
            ack = {"op_id": op_id, "op": "ping", "ok": True, "version": HOST_VERSION}
        elif op == "sessions":
            sessions, err, kind = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep)
            ack = {"op_id": op_id, "op": "sessions", "ok": err is None, "sessions": self._enrich_sessions(sessions),
                   **({"error": err, "error_kind": kind} if err else {})}
        elif op == "usage":
            usage, err, kind = read_colab_usage(self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep)
            ack = {"op_id": op_id, "op": "usage", "ok": err is None, "usage": usage,
                   **({"error": err, "error_kind": kind} if err else {})}
        elif op == "new":
            ack = self._exec_new(op_id, payload, gen_int)
        elif op == "launch_worker":
            ack = self._exec_launch_worker(op_id, payload)
        elif op == "stop":
            ack = self._exec_stop(op_id, payload, gen_int)
        elif op == "drive_sync":
            ack = self._exec_drive_sync(op_id, payload)
        elif op == "keepalive":
            ack = self._keepalive_one(op_id, payload)
        elif op == "adopt_check":
            sessions, err, kind = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config, wait=self.sleep)
            sname = str(payload.get("session_name") or "").strip()
            found = next((s for s in sessions if s["name"] == sname), None)
            ack = {"op_id": op_id, "op": "adopt_check", "ok": err is None and found is not None, "session": found,
                   **({"error": err or f"找不到会话 {sname}", "error_kind": kind or "not_found"} if (err or not found) else {})}
        else:
            ack = {"op_id": op_id, "op": op, "ok": False, "error_kind": "forbidden", "error": f"不支持的操作：{op}"}

        self.state.mark_completed(op_id, ack, now=self.clock())
        self.transport.request("POST", "/api/colab/provider/ack", ack, timeout=30.0)
        return ack

    def _keepalive_one(self, op_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        pid = payload.get("remote_pid")
        if not sname or not self._is_owned_locally(sname, payload):
            return {"op_id": op_id, "op": "keepalive", "ok": False, "error_kind": "forbidden", "error": "拒绝保活未纳管个人会话"}
        check: dict[str, Any] = {"pid": int(pid) if isinstance(pid, int) and pid > 0 else 1, "starttime": None}
        try:
            res = CR.exec_remote(
                self.runner, self.colab_bin, "launch_check", check,
                colab_config=self.colab_config, server=sname, timeout=CLN.CHECK_TIMEOUT_S, wait=self.sleep,
            )
        except CR.ProbeError as exc:
            return {"op_id": op_id, "op": "keepalive", "ok": False, "session_name": sname, "error": str(exc), "error_kind": exc.kind}
        self.state.note_managed_session(sname, {"last_keepalive_at": round(self.clock(), 3)})
        return {"op_id": op_id, "op": "keepalive", "ok": True, "session_name": sname, "alive": bool(res.get("alive"))}

    def keepalive_due_sessions(self) -> list[dict[str, Any]]:
        """对本守护纳管的在线会话按 keepalive_s 周期发低频短 exec 保活，绝不触碰外部未纳管会话。"""
        now = self.clock()
        out: list[dict[str, Any]] = []
        for sname, info in self.state.managed_sessions().items():
            if not self._is_owned_locally(sname, info):
                continue
            last_k = float(info.get("last_keepalive_at") or 0)
            if (now - last_k) < self.keepalive_s:
                continue
            rpid = info.get("remote_pid")
            res = self._keepalive_one(f"ka-{sname}", {"session_name": sname, "remote_pid": rpid, "adopted": bool(info.get("adopted"))})
            out.append(res)
        return out

    def poll_once(self) -> list[dict[str, Any]]:
        """单轮拉取并执行挂起指令。"""
        if not self.reconciled:
            rec = self.reconcile_on_startup()
            if not rec.get("ok"):
                return []
        path = f"/api/colab/provider/poll?timeout={self.poll_timeout_s:g}"
        code, data = self.transport.request("GET", path, None, timeout=self.poll_timeout_s + 15.0)
        if code != 200:
            return []
        cmds = data.get("commands") if isinstance(data.get("commands"), list) else []
        results = [self.handle_command(c) for c in cmds if isinstance(c, Mapping)]
        return results

    def run_forever(self, *, once: bool = False) -> int:
        """前台主循环：先重启对账，再持续长轮询 + 定期心跳/usage 同步 + 低频 kernel 保活。"""
        def _on_sig(signum: int, _frame: Any) -> None:
            self.stop_ev.set()

        is_main = threading.current_thread() is threading.main_thread()
        prev = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) if is_main else None
        if is_main:
            signal.signal(signal.SIGTERM, _on_sig)
            signal.signal(signal.SIGINT, _on_sig)
        last_hb = 0.0
        try:
            while not self.stop_ev.is_set():
                if not self.reconciled:
                    rec = self.reconcile_on_startup()
                    if not rec.get("ok"):
                        if once:
                            return 3
                        self.sleep(5.0)
                        continue
                    last_hb = self.clock()
                self.poll_once()
                now = self.clock()
                self.keepalive_due_sessions()
                if (now - last_hb) >= DEFAULT_HEARTBEAT_S:
                    self.send_heartbeat()
                    last_hb = now
                if once:
                    return 0
            return 0
        finally:
            if prev is not None:
                signal.signal(signal.SIGTERM, prev[0])
                signal.signal(signal.SIGINT, prev[1])


# ==============================================================================
# 本机常驻服务托管（macOS launchd + caffeinate / Linux systemd --user）与 CLI
# ==============================================================================

def host_service_paths(pool_id: str, *, manager: str | None = None) -> dict[str, Any]:
    """返回供给侧本机常驻守护的服务名、配置文件路径与日志路径（唯一实现）。"""
    mgr = manager or SV.MANAGER
    slug = _pool_slug(pool_id)
    label = f"com.labmon.colab-host.{slug}"
    unit = f"labmon-colab-host-{slug}.service"
    plist = Path(f"~/Library/LaunchAgents/{label}.plist").expanduser()
    unit_file = Path(f"~/.config/systemd/user/{unit}").expanduser()
    log_path = (
        Path(f"~/Library/Logs/labmon-colab-host-{slug}.log").expanduser()
        if mgr == "launchd"
        else state_root() / f"colab-host-{slug}.log"
    )
    return {"manager": mgr, "label": label, "unit": unit, "plist": plist, "unit_file": unit_file, "log": log_path}


def build_host_run_args(
    *,
    pool_id: str,
    urls: Sequence[str],
    token_file: Path,
    colab_bin: str | None = None,
    colab_config: str | None = None,
    drive_remote: str | None = None,
    pool_root: str | None = None,
    ca: str | None = None,
    python_exe: str | None = None,
    with_caffeinate: bool = False,
) -> list[str]:
    """构造常驻启动参数（明文令牌绝不进命令行，仅传 0600 权限的 --token-file）。"""
    args = [python_exe or sys.executable, "-u", "-m", "labmon", "colab", "host", "run",
            "--pool", CLP.canonical_pool_id(pool_id), "--token-file", str(token_file)]
    for u in urls:
        args.extend(["--url", str(u).strip()])
    if ca:
        args.extend(["--ca", str(ca)])
    if colab_bin:
        args.extend(["--colab-bin", str(colab_bin)])
    if colab_config:
        args.extend(["--colab-config", str(colab_config)])
    if drive_remote:
        args.extend(["--drive-remote", str(drive_remote)])
    if pool_root:
        args.extend(["--pool-root", str(pool_root)])
    if with_caffeinate:
        return ["/usr/bin/caffeinate", "-s", *args]
    return args


def build_launchd_plist(pool_id: str, args: Sequence[str], log_path: Path) -> bytes:
    """生成 macOS launchd plist（配合 /usr/bin/caffeinate -s 防休眠，明文令牌不进 plist）。"""
    info = host_service_paths(pool_id, manager="launchd")
    return plistlib.dumps({
        "Label": info["label"],
        "ProgramArguments": list(args),
        "WorkingDirectory": str(Path.home()),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 15,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
        "EnvironmentVariables": {
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:" + str(Path.home() / ".local" / "bin"),
            "PYTHONUNBUFFERED": "1",
            "PYTHONUTF8": "1",
        },
    })


def build_systemd_unit(pool_id: str, args: Sequence[str], log_path: Path) -> str:
    """生成 Linux/WSL systemd --user 单元（开机自启依赖 linger，明文令牌不进 unit）。"""
    exec_line = " ".join(SV._sd_arg(a) for a in args)
    return (
        f"[Unit]\nDescription=labmon Colab 池供给侧守护 ({pool_id})\nAfter=network-online.target\n\n"
        f"[Service]\nExecStart={exec_line}\nWorkingDirectory={Path.home()}\n"
        "Environment=PYTHONUNBUFFERED=1\nEnvironment=PYTHONUTF8=1\n"
        f"Environment=PATH={Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin\n"
        f"Restart=always\nRestartSec=15\nStandardOutput=append:{log_path}\nStandardError=append:{log_path}\n\n"
        "[Install]\nWantedBy=default.target\n"
    )


def _resolve_urls_and_ca(explicit_urls: Sequence[str] | None, explicit_ca: str | None) -> tuple[list[str], str | None]:
    urls = [u.strip() for u in (explicit_urls or ()) if u and u.strip()]
    ca = explicit_ca
    if not urls:
        try:
            srvs = CL.servers()
            urls = [str(s["url"]) for s in srvs if s.get("url")]
            if not ca:
                ca = next((str(s["ca"]) for s in srvs if s.get("ca")), None)
        except Exception:  # noqa: BLE001
            urls = []
    return urls, ca


def _read_provider_token(token_arg: str | None, token_file: Path | None) -> str:
    tok = (token_arg or os.environ.get("LABMON_COLAB_HOST_TOKEN") or "").strip()
    if not tok and token_file is not None and token_file.is_file():
        tok = token_file.read_text(encoding="utf-8").strip()
    return tok


def install_service(
    *,
    pool_id: str,
    urls: Sequence[str],
    token: str,
    ca: str | None = None,
    colab_bin: str | None = None,
    colab_config: str | None = None,
    drive_remote: str | None = None,
    pool_root: str | None = None,
    manager: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """将 `labmon colab host` 安装为 macOS launchd(+caffeinate) 或 Linux systemd --user 常驻服务。"""
    pid = CLP.canonical_pool_id(pool_id)
    if not token.startswith(AG.PROVIDER_TOKEN_PREFIX):
        raise ValueError("供给侧令牌格式不对（需 lmcp_ 前缀）")
    info = host_service_paths(pid, manager=manager)
    tok_path = default_host_token_path(pid)
    tok_path.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(tok_path, token.strip() + "\n", mode=0o600)
    info["log"].parent.mkdir(parents=True, exist_ok=True)
    mgr = info["manager"]
    args = build_host_run_args(
        pool_id=pid, urls=urls, token_file=tok_path, colab_bin=colab_bin,
        colab_config=colab_config, drive_remote=drive_remote, pool_root=pool_root,
        ca=ca, with_caffeinate=(mgr == "launchd"),
    )
    exec_fn = run_cmd or (lambda argv: subprocess.run(argv, capture_output=True, text=True))
    if mgr == "launchd":
        plist_p: Path = info["plist"]
        plist_p.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(plist_p, build_launchd_plist(pid, args, info["log"]), mode=0o644)
        dom = SV._domain()
        exec_fn(["launchctl", "bootout", f"{dom}/{info['label']}"])
        r = exec_fn(["launchctl", "bootstrap", dom, str(plist_p)])
        if r.returncode != 0:
            raise RuntimeError(f"launchctl bootstrap 失败：{r.stderr.strip()}")
        return {"ok": True, "manager": mgr, "config_path": str(plist_p), "token_file": str(tok_path), "log": str(info["log"])}
    unit_p: Path = info["unit_file"]
    unit_p.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(unit_p, build_systemd_unit(pid, args, info["log"]), mode=0o644)
    for step in (["systemctl", "--user", "daemon-reload"],
                 ["systemctl", "--user", "enable", info["unit"]],
                 ["systemctl", "--user", "restart", info["unit"]]):
        r = exec_fn(step)
        if r.returncode != 0:
            raise RuntimeError(f"{' '.join(step)} 失败：{r.stderr.strip()}")
    return {"ok": True, "manager": mgr, "config_path": str(unit_p), "token_file": str(tok_path), "log": str(info["log"])}


def uninstall_service(
    pool_id: str,
    *,
    manager: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """停止并移除 `labmon colab host` 的系统常驻托管配置。"""
    pid = CLP.canonical_pool_id(pool_id)
    info = host_service_paths(pid, manager=manager)
    mgr = info["manager"]
    exec_fn = run_cmd or (lambda argv: subprocess.run(argv, capture_output=True, text=True))
    if mgr == "launchd":
        exec_fn(["launchctl", "bootout", f"{SV._domain()}/{info['label']}"])
        info["plist"].unlink(missing_ok=True)
        cfg_p = info["plist"]
    else:
        exec_fn(["systemctl", "--user", "disable", "--now", info["unit"]])
        info["unit_file"].unlink(missing_ok=True)
        exec_fn(["systemctl", "--user", "daemon-reload"])
        cfg_p = info["unit_file"]
    return {"ok": True, "manager": mgr, "removed": str(cfg_p)}


def service_status(
    pool_id: str,
    *,
    manager: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """查看本机供给侧常驻守护安装、运行状态与本地对账状态。"""
    pid = CLP.canonical_pool_id(pool_id)
    info = host_service_paths(pid, manager=manager)
    mgr = info["manager"]
    cfg_p: Path = info["plist"] if mgr == "launchd" else info["unit_file"]
    installed = cfg_p.exists()
    state_p = default_host_state_path(pid)
    lstate = ProviderLocalState(state_p, pid)
    running = False
    detail = "未安装"
    if installed:
        exec_fn = run_cmd or (lambda argv: subprocess.run(argv, capture_output=True, text=True))
        if mgr == "launchd":
            r = exec_fn(["launchctl", "print", f"{SV._domain()}/{info['label']}"])
            running = "state = running" in (r.stdout or "")
            detail = "running" if running else "stopped"
        else:
            r = exec_fn(["systemctl", "--user", "is-active", info["unit"]])
            detail = (r.stdout or "").strip() or "inactive"
            running = detail == "active"
    return {
        "pool_id": pid,
        "manager": mgr,
        "installed": installed,
        "running": running,
        "state": detail,
        "config_path": str(cfg_p),
        "log": str(info["log"]),
        "control_gen": lstate.control_gen(),
        "inflight_ops": len(lstate.inflight_items()),
        "managed_sessions": list(lstate.managed_sessions().keys()),
    }


def host_cli(argv: list[str]) -> int:
    """`labmon colab host {run,install,uninstall,status,token}` CLI 入口。"""
    ap = argparse.ArgumentParser(
        prog="labmon colab host",
        description="Colab 池供给侧本机常驻守护（Google OAuth 凭据永不离本机，出站 HTTPS 长轮询免公网暴露）",
    )
    sub = ap.add_subparsers(dest="sub", required=True)

    def _add_common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")
        p.add_argument("--url", action="append", default=None, help="看板根地址（可重复传多个用于主备切流；缺省读 client.toml）")
        p.add_argument("--ca", default=None, help="内网私有 CA 证书路径（缺省读 client.toml）")
        p.add_argument("--colab-bin", default=None, help="google-colab-cli 路径（默认自动查找）")
        p.add_argument("--colab-config", default=None, help="透传给 `colab --config <PATH>`")
        p.add_argument("--drive-remote", default=None, help="本机 rclone Drive 远端名（可选，仅本机刷短时 token 与查池空间）")
        p.add_argument("--pool-root", default=None, help="共享池 Drive 根目录（如 labmon_pool）")

    p_run = sub.add_parser("run", help="前台运行供给侧守护（先只读对账再接新单）")
    _add_common(p_run)
    p_run.add_argument("--token", default=None, help="Provider 令牌（推荐用 --token-file 或 LABMON_COLAB_HOST_TOKEN）")
    p_run.add_argument("--token-file", default=None, help="存放 Provider 令牌的文件（0600 权限）")
    p_run.add_argument("--once", action="store_true", help="对账并执行一轮轮询后退出（调试用）")

    p_inst = sub.add_parser("install", help="安装为本机常驻守护（macOS launchd+caffeinate / Linux systemd --user）")
    _add_common(p_inst)
    p_inst.add_argument("--token", default=None, help="Provider 令牌（缺省读 LABMON_COLAB_HOST_TOKEN 或已有 token 文件）")
    p_inst.add_argument("--token-file", default=None, help="从文件读取 Provider 令牌")

    p_un = sub.add_parser("uninstall", help="卸载本机常驻守护")
    p_un.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")

    p_st = sub.add_parser("status", help="查看本机常驻守护状态与本地对账记录")
    p_st.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")
    p_st.add_argument("--json", action="store_true", help="输出 JSON")

    p_tok = sub.add_parser("token", help="向看板颁发、轮换或撤销 Colab 池供给侧受限令牌（仅池主）")
    p_tok.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")
    p_tok.add_argument("--rotate", action="store_true", help="轮换现有令牌")
    p_tok.add_argument("--revoke", action="store_true", help="撤销现有令牌")
    p_tok.add_argument("--save", action="store_true", help="颁发后将明文令牌以 0600 权限保存到本机默认 token 文件")

    a = ap.parse_args(argv)
    try:
        pid = CLP.canonical_pool_id(a.pool)
    except CLP.ColabPoolError as exc:
        print(f"[labmon] {exc.msg}", file=sys.stderr)
        return 2

    if a.sub == "uninstall":
        res = uninstall_service(pid)
        print(f"[labmon] 已卸载 Colab 供给侧守护（{res['manager']}：{res['removed']}）")
        return 0
    if a.sub == "status":
        st = service_status(pid)
        if a.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print(
                f"[labmon] Colab 供给侧守护 {pid}：{st['state']}（{st['manager']}，已安装={st['installed']}，"
                f"control_gen={st['control_gen']}，在途操作={st['inflight_ops']}，托管会话={len(st['managed_sessions'])}）；日志 {st['log']}"
            )
        return 0 if st["running"] else 1
    if a.sub == "token":
        body: dict[str, Any] = {"action": "revoke" if a.revoke else "issue", "rotate": bool(a.rotate)}
        try:
            resp = CL.call("POST", f"/api/colab/pools/{pid}/provider/token", body, timeout=30)
        except (CL.Failed, CL.Unreachable) as exc:
            print(f"[labmon] 供给侧令牌操作失败：{exc}", file=sys.stderr)
            return 3
        if a.revoke:
            print(f"[labmon] 已撤销 {pid} 的供给侧令牌")
            return 0
        raw_tok = str(resp.get("token") or "")
        if a.save and raw_tok:
            tf = default_host_token_path(pid)
            tf.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(tf, raw_tok + "\n", mode=0o600)
            print(f"[labmon] 已为 {pid} 颁发供给侧令牌并保存至 {tf}（0600）")
        else:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0

    urls, ca = _resolve_urls_and_ca(a.url, a.ca)
    if not urls:
        print("[labmon] 未找到看板地址：请先 `labmon login` 或传 `--url <看板地址>`", file=sys.stderr)
        return 2
    tf = Path(a.token_file).expanduser() if a.token_file else default_host_token_path(pid)
    tok = _read_provider_token(a.token, tf)
    if not tok:
        print(f"[labmon] 缺少供给侧令牌：请先运行 `labmon colab host token --pool {pid} --save`，或设置 LABMON_COLAB_HOST_TOKEN", file=sys.stderr)
        return 2
    if a.sub == "install":
        try:
            res = install_service(
                pool_id=pid, urls=urls, token=tok, ca=ca,
                colab_bin=a.colab_bin, colab_config=a.colab_config,
                drive_remote=a.drive_remote, pool_root=a.pool_root,
            )
        except (ValueError, RuntimeError, OSError) as exc:
            print(f"[labmon] 安装供给侧守护失败：{exc}", file=sys.stderr)
            return 3
        print(f"[labmon] 已安装并启动 Colab 供给侧守护（{res['manager']}：{res['config_path']}；日志 {res['log']}）")
        return 0

    try:
        exe = EP.find_colab_bin(a.colab_bin)
    except FileNotFoundError as exc:
        print(f"[labmon] {exc}", file=sys.stderr)
        return 3
    daemon = ColabHostDaemon(
        pool_id=pid, urls=urls, token=tok, ca=ca,
        colab_bin=exe, colab_config=a.colab_config,
        drive_remote=a.drive_remote, pool_root=a.pool_root,
    )
    return daemon.run_forever(once=bool(a.once))
