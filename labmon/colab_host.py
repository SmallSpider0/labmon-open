"""Colab 池供给侧本机常驻守护 `labmon colab host`（唯一实现，#1170）。

核心架构红线：
- Google OAuth 凭据（`colab usage` 与 Google Drive `refresh_token`）永不离开供给侧池主本机；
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
import contextlib
import json
import os
import platform as PYPLAT
import queue
import plistlib
import re
import secrets
import shlex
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
from typing import Any, Callable, Mapping, Sequence, TYPE_CHECKING

from . import agent as AG
from . import client as CL
from . import colab_cli as CC
from . import colab_kernel_ledger as ledger
from .colab_auto_sync import AutoSync, error_summary
from . import colab_host_acks as ACK, colab_sync_receipts as SR
from .colab_vm_guard import PREPARE_CANCEL_PROTOCOL, IDENTITY, RECOVERY_PROTOCOL, RECOVERY_REQUEST, RECOVERY_CANCEL_PROTOCOL
from . import colab_host_guard as HG
from . import colab_host_win as HW
from .colab_pool import guard, sharing
from .colab_pool.provider import launch_unstarted, launch_action, launch_ack_matches, launch_probe_delay, LAUNCH_PROBE_GRACE_S
from .colab_drive_setup import DriveSetup
from .colab_pool.model import (
    GRAB_LAUNCH_GRACE_S, COLAB_ACCEL_SPECS, LIVE_SESSION_STATUSES, SINGLE_SHAPE_ACCELS, _sessions_snapshot_trustworthy, adopted_binding,
    conflicting_anonymous_sessions,
    idle_session, missing_identity, session_conflict, session_index, session_key, stop_kind, unnamed_session_count, valid_endpoint, web_binding, web_session_key,
)
from . import colab_drive as CD
from . import colab_launch as CLN
from . import colab_relay as CR
from . import colabpool as CLP
from . import ephemeral as EP
from . import labmon_ephemeral as LE
from . import service as SV
from . import config, dist, util
from .worker import osutil
from . import workerctl as W
from .state import load_json_strict, state_root, write_atomic

if TYPE_CHECKING:
    HttpRequester = Callable[[str, str, str, Mapping[str, Any] | None, float], tuple[int, dict[str, Any]]]

HOST_VERSION = "1.0"
DEFAULT_POLL_TIMEOUT_S = 20.0
DEFAULT_HEARTBEAT_S = 30.0
UPDATE_ESCAPE_GRACE_S = 300.0
DEFAULT_USAGE_SYNC_S = float(EP.COLAB_SYNC_EVERY_S)  # 15 分钟
DEFAULT_KEEPALIVE_S = float(CLN.DEFAULT_KEEPALIVE_S)  # 5 分钟
DEFAULT_CLI_VERSION_CHECK_S = 6 * 3600.0  # 6 小时低频巡检 google-colab-cli 版本
DEFAULT_STOP_DEADLINE_S = 90.0
DEFAULT_NEW_TIMEOUT_S = 90.0
NEW_CHECK_TIMEOUT_S = 5.0
DEFAULT_NEW_REQUEST_TIMEOUT_S = "60"
DEFAULT_FAIL_BACKOFF_BASE_S = 2.0
DEFAULT_FAIL_BACKOFF_CAP_S = 30.0
DELIVERY_PROBE_BACKOFF_S = (30.0, 60.0, 120.0, 300.0)
AUTO_DELIVERY_SKIP_S = 120.0
DEFAULT_STATS_BACKOFF_BASE_S = 60.0
DEFAULT_STATS_BACKOFF_CAP_S = 120.0
MAX_COMPLETED_OPS = 200
GPU_ACCELS = frozenset(k.upper() for k, spec in COLAB_ACCEL_SPECS.items() if spec["type"] == "GPU")
TPU_ACCELS = frozenset(k.upper() for k, spec in COLAB_ACCEL_SPECS.items() if spec["type"] == "TPU")

_SESSION_LINE_RE = re.compile(
    r"^\s*\[(?P<name>[^\]]+)\]\s+(?P<endpoint>\S+)\s*\|\s*Hardware:\s*(?P<hw>[^|\n]+?)"
    r"(?:\s*\|\s*Shape:\s*(?P<shape>[^|\n]+?))?"
    r"(?:\s*\|\s*Variant:\s*(?P<variant>[^|\n]+?))?"
    r"(?:\s*\|\s*Status:\s*(?P<status>[^|\n]+?))?\s*$",
    re.M,
)


def _valid_remote_pid(raw: object) -> int | None:
    """仅当远端 Agent PID 为明确大于 1 的正整数时有效；绝不允许用 PID 1（容器 init）充当未知进程判活（Codex R2-P2）。"""
    if isinstance(raw, int) and not isinstance(raw, bool) and raw > 1:
        return int(raw)
    return None


def _has_session_fields(record: Mapping[str, Any]) -> bool:
    """仅排除空行和纯回执。其他字段（含显式 adopted=False）仍须参与冲突检查。"""
    return bool(record.keys() - {"sync_receipt", "slot_receipts"})


def _has_adoption(local: Mapping[str, Any], incoming: Mapping[str, Any]) -> bool:
    return local.get("adopted") is True or incoming.get("adopted") is True


def _launch_identity(op_id, rec):
    return dict(op_id=op_id, op="launch_worker", launch_retry=rec.get("launch_retry", 0),
                launch_probe_seq=rec.get("launch_probe_seq", 0),
                **{k: rec.get(k) for k in ("pool_id", "session_name", "endpoint", "host_id", "instance_id")})


def _bound_launch(pool_id, rec):
    return (rec.get("op") == "launch_worker" and rec.get("pool_id") == pool_id
            and valid_endpoint(rec.get("endpoint")) and rec.get("session_name")
            and rec.get("instance_id") and rec.get("host_id"))


def _readonly_launch(pool_id, rec):
    """已从执行返回且落盘等待复核。正在启动、身份不全的记录仍拦截维护。"""
    return _bound_launch(pool_id, rec) and rec.get("launch_probe_next_at") is not None


def _probe_wait(error, now):
    return max(0, getattr(error, "next_retry_at", 0) - now)


def _inflight_remote_proc(
    loc: Mapping[str, Any] | None,
    rec: Mapping[str, Any] | None,
    instance_id: str,
) -> tuple[int | None, Any]:
    """提取与当前 instance_id 匹配的远端有效 (pid > 1, starttime)，防缺失 PID 退回 1 或复用热卡串用旧实例 PID。"""
    rec_pid = _valid_remote_pid(rec.get("remote_pid")) if isinstance(rec, Mapping) else None
    loc_matches = bool(
        isinstance(loc, Mapping)
        and (not instance_id or not loc.get("instance_id") or str(loc.get("instance_id")) == instance_id)
    )
    loc_pid = _valid_remote_pid(loc.get("remote_pid")) if loc_matches and isinstance(loc, Mapping) else None
    eff_pid = rec_pid or loc_pid
    eff_st = (
        (rec.get("remote_starttime") if isinstance(rec, Mapping) and rec.get("remote_starttime") is not None else None)
        or (loc.get("remote_starttime") if loc_matches and isinstance(loc, Mapping) else None)
    )
    return eff_pid, eff_st


def _host_log(msg: str) -> None:
    """供给侧守护结构化时间戳日志（实时刷新，供系统托管排障，严禁打印凭据）。"""
    ts = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        print(f"[{ts}] [colab-host] {msg}", file=sys.stderr, flush=True)
    except OSError:
        pass


def _has_ambiguous_sessions(sessions: Sequence[Mapping[str, Any]]) -> bool:
    return not _sessions_snapshot_trustworthy(True, sessions)[0]


# ==============================================================================
# google-colab-cli 0.8.0+ 参数构造、输出解析与瞬断重试封装
# ==============================================================================

_SESSION_PRUNED_RE = re.compile(r"(?:\[colab\] )?Pruned [0-9]+ stale local session\(s\)\.", re.I)
_SESSION_ERR_RE = re.compile(
    r"traceback|error:|exception|proxyerror|sslerror|unauthorized|forbidden|\b(?:401|403|429|500|502|503|504)\b|"
    r"timed?\s*out|connection\s*(?:refused|reset|aborted)|not\s+authenticated|login\s+required|token\s+expired",
    re.I,
)


def parse_colab_sessions(output: str, *, rc: int = 0) -> tuple[list[dict[str, Any]], str | None]:
    """严格解析 `colab sessions`（仅对未匹配会话行的残余行做错误检测，防误杀 `[job-500]`；拒绝无提示空输出/配置文件缺失/错误混排，P0-03/P2-R03）。"""
    clean = CC.strip_traceback_frames(output)
    non_empty_lines = [ln.strip() for ln in clean.splitlines() if ln.strip()]
    if not non_empty_lines:
        return [], (clean[:240] or f"colab sessions 退出码 {rc}") if rc != 0 else "colab sessions 返回空输出（缺少无会话确认提示）"

    sessions: list[dict[str, Any]] = []
    residual: list[str] = []
    for ln in non_empty_lines:
        m = _SESSION_LINE_RE.match(ln)
        if m:
            if not valid_endpoint(m.group("endpoint")):
                return [], "会话端点格式无效"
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
                "orphan": name == "?",
            })
        elif not _SESSION_PRUNED_RE.fullmatch(ln):
            residual.append(ln)

    # 仅扫描未匹配会话行的残余文本，避免合法会话名含 500/401 等数字被误判为 HTTP 错误（P2-R03）
    for ln in residual:
        if _SESSION_ERR_RE.search(ln):
            return [], ln[:240]
        if not CC.NO_SESSIONS_RE.match(ln):
            return [], f"无法解析 colab sessions 输出行：{ln[:160]}"

    if rc != 0:
        # rc != 0 仅在完全是明确无会话提示且无错误行时按空列表放行（兼容 colab 0.8.0）
        if not sessions and residual and all(CC.NO_SESSIONS_RE.match(ln) for ln in residual):
            return [], None
        return [], clean[:240] or f"colab sessions 退出码 {rc}"

    if sessions and residual:
        return [], "会话列表与无会话提示矛盾"
    if sessions:
        return sessions, None
    if residual and all(CC.NO_SESSIONS_RE.match(ln) for ln in residual):
        return [], None
    return [], f"无法解析 colab sessions 输出：{clean[:200]}"


def build_colab_new_argv(
    colab_bin: str,
    session_name: str,
    *,
    accel: str = "T4",
    high_mem: bool = False,
    colab_config: str | None = None,
    colab_auth: str | None = None,
) -> list[str]:
    """按 google-colab-cli 0.8.0 参数规范构造 `colab [--config P] [--auth A] new -s <name> [--gpu|--tpu] [--high-mem]`。"""
    extra: list[str] = []
    acc_clean = str(accel or "CPU").strip()
    acc_up = acc_clean.upper()
    if acc_up in GPU_ACCELS:
        extra.extend(["--gpu", acc_up])
    elif acc_up in TPU_ACCELS:
        extra.extend(["--tpu", acc_up])
    if high_mem and acc_up not in SINGLE_SHAPE_ACCELS:
        extra.append("--high-mem")
    return CR.build_colab_argv(colab_bin, "new", colab_config=colab_config, colab_auth=colab_auth,
                               server=session_name, extra_args=extra)


def list_colab_sessions(
    runner: CR.Runner,
    colab_bin: str,
    *,
    colab_config: str | None = None,
    colab_auth: str | None = None,
    retry: bool = True,
    timeout: float = 30.0,
    deadline: float | None = None,
    wait: Callable[[float], None] = time.sleep,
    on_notice: Callable[[str | None, str | None], None] | None = None,
) -> tuple[list[dict[str, Any]], str | None, str]:
    """只读列出本账号全部活跃 Colab 会话（默认在 deadline 内有界重试，开卡快查只读一次）。
    返回 (sessions, error_or_none, error_kind)。"""
    argv = CR.build_colab_argv(colab_bin, "sessions", colab_config=colab_config, colab_auth=colab_auth)
    if runner is CC.transport and (python := CC.assignment_python(colab_bin)):
        runner = CC.endpoint_runner(runner, "", python=python)
    eff_deadline = deadline if deadline is not None else (time.monotonic() + CC.READ_DEADLINE_S)
    try:
        rc, out, err = CC.colab(runner, argv, timeout, wait=wait, deadline=eff_deadline, idempotent=retry)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        kind = CC.classify_error(detail, command="sessions")
        return [], CC.failure_summary(detail, kind), kind
    combined = "\n".join(x for x in (out, err) if x)
    if on_notice is not None:
        cur_v, lat_v = CC.extract_update_notice(combined)
        if cur_v or lat_v:
            on_notice(cur_v, lat_v)
    sessions, parse_err = parse_colab_sessions(combined, rc=rc)
    if parse_err is None:
        return sessions, None, ""
    kind = CC.classify_error(combined, command="sessions")
    return [], CC.failure_summary(combined, kind), kind


def read_colab_usage(
    runner: CR.Runner,
    colab_bin: str,
    *,
    colab_config: str | None = None,
    colab_auth: str | None = None,
    timeout: float = 30.0,
    deadline: float | None = None,
    wait: Callable[[float], None] = time.sleep,
    on_notice: Callable[[str | None, str | None], None] | None = None,
) -> tuple[dict[str, Any] | None, str | None, str]:
    """只读调用 `colab usage` 并解析 CU 余额/速率/活跃数（剥离 0.8.0 更新提示并支持 transient 有界重试）。"""
    argv = CR.build_colab_argv(colab_bin, "usage", colab_config=colab_config, colab_auth=colab_auth)
    eff_deadline = deadline if deadline is not None else (time.monotonic() + CC.READ_DEADLINE_S)
    try:
        rc, out, err = CC.colab(runner, argv, timeout, wait=wait, deadline=eff_deadline, idempotent=True)
    except (OSError, subprocess.SubprocessError) as exc:
        detail = str(exc)
        kind = CC.classify_error(detail, command="usage")
        return None, CC.failure_summary(detail, kind), kind
    raw_combined = "\n".join(x for x in (out, err) if x)
    if on_notice is not None:
        cur_v, lat_v = CC.extract_update_notice(raw_combined)
        if cur_v or lat_v:
            on_notice(cur_v, lat_v)
    combined = CC.strip_traceback_frames(raw_combined)
    if rc != 0:
        kind = CC.classify_error(combined, command="usage")
        return None, CC.failure_summary(combined, kind), kind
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
    colab_auth: str | None = None,
    timeout: float = 60.0,
    deadline: float | None = None,
    wait: Callable[[float], None] = time.sleep,
    verify_sessions: bool = True,
    expected_endpoint: str | None = None,
    attach_by: str = "name",
    adopted: bool = False,
    verified_managed_endpoint: bool = False,
    on_notice: Callable[[str | None, str | None], None] | None = None,
) -> dict[str, Any]:
    """两阶段幂等 `colab stop`：在 deadline 预算内对 SSLError 等瞬断做有界重试，随后复查 sessions 确权消失。"""
    if session_name.strip() in ("", "?") or not (adopted or CLP.is_managed_session_name(session_name)):
        return {"ok": False, "confirmed": False, "error_kind": "forbidden", "session_name": session_name}
    web = attach_by == "endpoint"
    if web and not web_binding(session_name, dict(adopted=adopted, endpoint=expected_endpoint, attach_by=attach_by)):
        return dict(ok=False, confirmed=False, error_kind="forbidden", session_name=session_name)
    if verified_managed_endpoint and not valid_endpoint(expected_endpoint):
        return dict(ok=False, confirmed=False, error_kind="forbidden", session_name=session_name)
    return _stop_and_verify(runner, colab_bin, session_name, colab_config, colab_auth, timeout, deadline,
                            wait, verify_sessions, expected_endpoint, web or verified_managed_endpoint, on_notice)


def _stop_and_verify(runner, colab_bin, session_name, colab_config, colab_auth, timeout, deadline,
                     wait, verify_sessions, expected_endpoint, by_endpoint, on_notice):
    """调用方已核对托管权或手工停卡授权。按端点释放时禁止回退到同名会话。"""
    eff_deadline = deadline if deadline is not None else (time.monotonic() + DEFAULT_STOP_DEADLINE_S)
    # 给第二阶段留出复核窗口，两阶段各自的锁等待、子进程与退避都计入总预算。
    left = max(0.0, eff_deadline - time.monotonic())
    stop_deadline = eff_deadline - min(30.0, left / 3) if verify_sessions else eff_deadline
    argv = CR.build_colab_argv(colab_bin, "stop", colab_config=colab_config, colab_auth=colab_auth, server=session_name)
    try:
        rc, out, err = CC.colab(runner, argv, timeout, wait=wait, deadline=stop_deadline, idempotent=True,
                                endpoint=expected_endpoint if by_endpoint else None)
    except (OSError, subprocess.SubprocessError) as exc:
        rc, out, err = -1, "", str(exc)
    raw_combined = "\n".join(x for x in (out, err) if x)
    if on_notice is not None:
        cur_v, lat_v = CC.extract_update_notice(raw_combined)
        if cur_v or lat_v:
            on_notice(cur_v, lat_v)
    combined = CC.strip_traceback_frames(raw_combined)
    if rc != 0 and not CC.NO_SESSIONS_RE.fullmatch(combined) and not (by_endpoint and CC.summary_kind(combined) == "reclaimed"):
        kind = CC.classify_error(combined, command="stop")
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "error": CC.failure_summary(combined, kind), "error_kind": kind,
        }
    if not verify_sessions:
        return {"ok": True, "confirmed": False, "session_name": session_name}
    sessions, ls_err, ls_kind = list_colab_sessions(
        runner, colab_bin, colab_config=colab_config, colab_auth=colab_auth, timeout=min(30.0, timeout), deadline=eff_deadline, wait=wait,
        on_notice=on_notice,
    )
    if ls_err is not None:
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "status": "probe_error", "error": f"stop 执行后复核 sessions 失败：{ls_err}", "error_kind": ls_kind or "transient",
        }
    # 只有停前核实过的端点也已消失，才可排除停后丢名。
    if (_has_ambiguous_sessions(sessions) or (unnamed_session_count(sessions) and not expected_endpoint)
            or (not by_endpoint and any(expected_endpoint and s.get("endpoint") == expected_endpoint and s["name"] != session_name for s in sessions))):
        return {
            "ok": False, "confirmed": False, "session_name": session_name,
            "status": "probe_error", "error": f"停卡后会话身份仍有歧义，无法确认 {session_name} 已释卡",
            "error_kind": "ambiguous",
        }
    still_there = any((s["endpoint"] == expected_endpoint if by_endpoint else s["name"] == session_name) for s in sessions)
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
        probe = self.data["drive_probe"]
        if probe.get("latest"):
            probe["latest"] = sharing.host_report(probe["latest"])

    def _blank(self) -> dict[str, Any]:
        return {
            "schema": 1,
            "pool_id": self.pool_id,
            "control_gen": 0,
            "sample_seq": 0,
            "drive_attempts": {}, "drive_probe": {}, "colab_cli": {},
            "inflight_ops": {}, "pending_creates": {},
            "pending_acks": {}, "escape_attempts": {},
            "completed_ops": {},
            "managed_sessions": {}, "web_bindings": {}, "guard_events": {}, "outage": {},
        }

    def _load(self) -> dict[str, Any]:
        st = self._blank()
        if not self.path.exists():
            return st
        # 清单 9（P1-V05）：本地状态文件已存在但读错/格式损坏时显式抛错停机，绝不按空状态覆盖 inflight_ops/control_gen
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Provider 本地状态文件格式损坏（顶层非对象）：{self.path}")
        raw_gen = raw.get("control_gen", 0)
        if not isinstance(raw_gen, int) or isinstance(raw_gen, bool) or raw_gen < 0:
            raise ValueError(f"Provider 本地状态 control_gen 损坏：{self.path}")
        raw_sseq = raw.get("sample_seq", 0)
        if not isinstance(raw_sseq, int) or isinstance(raw_sseq, bool) or raw_sseq < 0:
            raise ValueError(f"Provider 本地状态 sample_seq 损坏：{self.path}")
        st["control_gen"] = int(raw_gen)
        st["sample_seq"] = int(raw_sseq)
        if raw.get("pool_id", self.pool_id) != self.pool_id:
            raise ValueError("供给端状态不属于本池")
        for field in ("drive_attempts", "drive_probe", "colab_cli", "inflight_ops", "pending_creates", "pending_acks",
                      "completed_ops", "managed_sessions", "web_bindings", "guard_events", "outage", "escape_attempts"):
            if field not in raw:
                continue
            val = raw[field]
            if not isinstance(val, dict):
                raise ValueError(f"Provider 本地状态字段 {field} 损坏（非对象）：{self.path}")
            parsed_map: dict[str, dict[str, Any]] = {}
            for k, v in val.items():
                if field == "escape_attempts" and (not config.COMMIT_RE.fullmatch(k) or v != {}):
                    raise ValueError("供给端逃生热更新记录损坏")
                if not isinstance(v, dict):
                    raise ValueError(f"Provider 本地状态字段 {field}[{k!r}] 损坏（非对象）：{self.path}")
                if field == "pending_creates" and (v.get("op") != "new" or not v.get("session_name")
                                                    or not isinstance(v.get("ack"), dict) or v["ack"].get("op_id") != k):
                    raise ValueError("供给端未决开卡记录损坏")
                if field == "inflight_ops":
                    op_v = v.get("op")
                    if not isinstance(op_v, str) or not op_v.strip():
                        raise ValueError(f"Provider 本地状态 inflight_ops[{k!r}] 缺少合法 op：{self.path}")
                    # 旧在途操作沿用状态文件已核实的池归属。
                    if op_v in ("launch_worker", "stop"):
                        v.setdefault("pool_id", self.pool_id)
                parsed_map[str(k)] = dict(v)
            st[field] = parsed_map
        # 旧版 CLI 成功即记托管，缺端点时只保留原操作的成功凭证，避免把匿名卡当成丢名热卡。
        # 旧申请结清且备份过期后可删。
        for oid, rec in st["inflight_ops"].items():
            name = rec.get("session_name")
            if rec["op"] != "new" or not name:
                continue
            local = st["managed_sessions"].get(name) or {}
            if (local.get("origin_op_id") == oid and local.get("managed") and not local.get("adopted")
                    and not local.get("endpoint") and not local.get("instance_id") and not local.get("launch_op_id")):
                rec["cli_succeeded"] = True
                del st["managed_sessions"][name]
        return st

    def escape_attempted(self, commit: str) -> bool:
        with self._lock:
            return commit in self.data["escape_attempts"]

    def record_escape(self, commit: str | None) -> None:
        """按目标去重，直到完整对账成功才清空。"""
        with self._lock:
            attempts = self.data["escape_attempts"]
            if commit is not None:
                attempts[commit] = {}
            elif attempts:
                attempts.clear()
            else:
                return
            self._save_unlocked()

    def adoption_bindings(self, bindings=None):
        """只缓存核对用的托管键和端点，防止重启时把待命卡当作未决申请。"""
        with self._lock:
            if bindings is not None:
                clean = {name: dict(attach_by=card["attach_by"], adopted=True, endpoint=card["endpoint"])
                         for name, card in bindings.items() if card.get("pool_id", self.pool_id) == self.pool_id and card.get("attach_by") and adopted_binding(name, card)}
                if clean != self.data["web_bindings"]:
                    self.data["web_bindings"] = clean
                    self._save_unlocked()
            return dict(self.data["web_bindings"])

    def sample_seq(self) -> int:
        with self._lock:
            return int(self.data.get("sample_seq") or 0)

    def next_sample_seq(self) -> int:
        """持久化跨进程重启单调递增的采样序号（清单 3 / P1-V02）。"""
        with self._lock:
            nxt = int(self.data.get("sample_seq") or 0) + 1
            self.data["sample_seq"] = nxt
            self._save_unlocked()
            return nxt

    def _save_unlocked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        comp = self.data["completed_ops"]
        if len(comp) > MAX_COMPLETED_OPS:
            keys = sorted(comp.keys(), key=lambda k: float(comp[k].get("_done_at") or 0))
            for old_k in keys[: len(comp) - MAX_COMPLETED_OPS]:
                comp.pop(old_k, None)
        write_atomic(self.path, json.dumps(self.data, ensure_ascii=False, indent=1), mode=0o600)

    def drive_attempt(self, oid, fid=None):
        with self._lock:
            attempts = self.data["drive_attempts"]
            if fid:
                attempts[oid] = {"folder": fid}
                self._save_unlocked()
            return attempts.get(oid, {}).get("folder", "")

    def drive_probe(self, report=None):
        with self._lock:
            if report is not None:
                self.data["drive_probe"]["latest"] = sharing.host_report(report)
                self._save_unlocked()
            return dict(self.data["drive_probe"].get("latest", {}))

    def colab_cli(self, info: Mapping[str, Any] | None = None, *, colab_bin: str | None = None) -> dict[str, Any] | None:
        with self._lock:
            changed = False
            if info is not None:
                norm = CC.normalize_colab_cli_info(info)
                if norm is not None:
                    self.data["colab_cli"]["latest"] = norm
                    changed = True
            if isinstance(colab_bin, str) and os.path.isabs(colab_bin.strip()):
                self.data["colab_cli"]["meta"] = {"colab_bin": colab_bin.strip()}
                changed = True
            if changed:
                self._save_unlocked()
            return CC.normalize_colab_cli_info(self.data["colab_cli"].get("latest"))

    def colab_bin(self) -> str | None:
        with self._lock:
            raw = (self.data["colab_cli"].get("meta") or {}).get("colab_bin")
            if isinstance(raw, str) and os.path.isabs(raw.strip()):
                return raw.strip()
            return None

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

    def completed_result(self, op_id: str, *, include_pending: bool = False) -> dict[str, Any] | None:
        with self._lock:
            res = self.data["completed_ops"].get(op_id)
            if include_pending and res is None:
                res = self.data["pending_creates"].get(op_id, {}).get("ack")
            return dict(res) if isinstance(res, dict) else None

    def mark_inflight(self, op_id: str, rec: Mapping[str, Any]) -> None:
        with self._lock:
            if rec.get("op") == "launch_worker":
                self.data["completed_ops"].pop(op_id, None)
            self.data["inflight_ops"][op_id] = dict(rec)
            self._save_unlocked()

    def mark_completed(self, op_id: str, result: Mapping[str, Any], *, now: float) -> None:
        with self._lock:
            self.data["inflight_ops"].pop(op_id, None)
            self._complete_unlocked(op_id, result, now)
            self._save_unlocked()

    def _complete_unlocked(self, op_id, result, now):
        self.data["completed_ops"][op_id] = dict(result, _done_at=round(now, 3))

    def restore_guard(self, name, local, binding, now):
        """仅合并同一物理启动的已核实身份，迟到心跳不能复活已清除的托管记录。"""
        with self._lock:
            current = self.data["managed_sessions"].get(name) or {}
            if current != local:
                return
            op = binding["launch_op_id"]
            rec = self.data["inflight_ops"].get(op)
            if rec:
                if (rec.get("op") != "launch_worker" or rec.get("session_name") != name
                        or rec.get("instance_id") != binding["instance_id"] or rec.get("endpoint") != binding["endpoint"]):
                    return
                self.data["inflight_ops"].pop(op)
                self._complete_unlocked(op, dict(_launch_identity(op, rec), ok=True), now)
            elif not _has_session_fields(current):
                return
            self.data["managed_sessions"][name] = {**current, **binding}
            self._save_unlocked()

    def queue_pending_ack(
        self,
        op_id: str,
        ack_body: Mapping[str, Any],
        *,
        now: float,
        record_completed: bool = True,
        keep_inflight: bool = False,
    ) -> None:
        """持久化待确认回执（仅在收到看板确认后才清除；probe_error 等不确定态传 keep_inflight=True 保留在途记录防重投二次启动，P1-04/P1-Q04）。"""
        with self._lock:
            rec = None if keep_inflight else self.data["inflight_ops"].pop(op_id, None)
            payload = dict(ack_body)
            payload.pop("_done_at", None)
            self.data["pending_acks"][op_id] = payload
            if keep_inflight and payload.get("op") == "launch_worker" and payload.get("error_kind") == "probe_error":
                current = self.data["inflight_ops"].get(op_id)
                if current and current.get("instance_id") == payload.get("instance_id"):
                    seq = payload.get("launch_probe_seq", 0)
                    delay = launch_probe_delay(seq, payload.get("probe_wait_s"))
                    current.update(launch_probe_seq=seq, launch_probe_next_at=now + delay)
                    if payload.get("env_removed") is True:
                        current["env_removed"] = True
                    current.setdefault("launch_probe_until", (current.get("started_at") or now)
                                       + GRAB_LAUNCH_GRACE_S + LAUNCH_PROBE_GRACE_S)
            if (rec and rec["op"] == "new" and not payload.get("ok")
                    and not CC.new_refused(payload.get("error_kind", ""))):
                # 和待发回执一次落盘，网络确认只清回执，不能丢创建意图。
                self.data["pending_creates"][op_id] = dict(rec, ack=payload)
            elif record_completed:
                self.data["drive_attempts"].pop(op_id, None)
                self._complete_unlocked(op_id, payload, now)
            self._save_unlocked()

    def pending_creates(self, *, include_inflight=False):
        with self._lock:
            records = dict(self.data["pending_creates"])
            if include_inflight:
                records.update((oid, rec) for oid, rec in self.data["inflight_ops"].items() if rec["op"] == "new")
            return {oid: dict(rec) for oid, rec in records.items()}

    def bind_created(self, oid, intent, item, *, before=None):
        """仅接受成功创建或本次快查核实的唯一新端点。"""
        with self._lock:
            rec = self.data["pending_creates"].get(oid) or self.data["inflight_ops"].get(oid)
            name, ep = item["name"], item.get("endpoint")
            if not rec or rec["op"] != "new" or name != rec["session_name"] or not valid_endpoint(ep):
                return
            managed = self.data["managed_sessions"]
            recovered = (before is not None and ep not in before and item["status"].upper() in LIVE_SESSION_STATUSES
                         and item["accel"].lower() == rec["accel"].lower())
            if name in managed or not (recovered or intent.get("cli_succeeded") is True):
                return
            if any(c.get("endpoint") == ep for c in (*managed.values(), *self.data["web_bindings"].values())):
                return
            managed[name] = dict(managed=True, adopted=False, origin_op_id=oid, endpoint=ep,
                                 started_at=rec.get("started_at"), accel=item["accel"], high_mem=item["high_mem"])
            self._save_unlocked()

    def get_inflight(self, op_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self.data["inflight_ops"].get(op_id)
            return dict(rec) if isinstance(rec, dict) else None

    def clear_pending_ack(self, op_id: str | None = None, *, resolved=(), now=0.0) -> None:
        """心跳和只读回执都可带回原操作结论。只清已结案的意图，保留回执防重投。"""
        with self._lock:
            changed = op_id is not None and self.data["pending_acks"].pop(op_id, None) is not None
            for oid in resolved:
                rec = self.data["pending_creates"].pop(oid, None)
                if rec:
                    self._complete_unlocked(oid, rec["ack"], now)
                    changed = True
            if changed:
                self._save_unlocked()

    def pending_ack_items(self, *, drive=False) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [(k, dict(v)) for k, v in self.data["pending_acks"].items() if (v.get("op") in sharing.OPS) == drive]

    def inflight_items(self) -> list[tuple[str, dict[str, Any]]]:
        with self._lock:
            return [(k, dict(v)) for k, v in self.data["inflight_ops"].items()]

    def note_managed_session(self, session_name: str, info: Mapping[str, Any]) -> None:
        with self._lock:
            cur = dict(self.data["managed_sessions"].get(session_name) or {})
            cur.update(info)
            if self.data["managed_sessions"].get(session_name) == cur:
                return
            sessions = self.data["managed_sessions"]
            previous = sessions.get(session_name)
            sessions[session_name] = cur
            try:
                self._save_unlocked()
            except (OSError, ValueError, TypeError):
                if previous is None:
                    sessions.pop(session_name)
                else:
                    sessions[session_name] = previous
                raise

    def drop_managed_session(self, session_name: str) -> None:
        with self._lock:
            changed = self.data["managed_sessions"].pop(session_name, None) is not None
            changed |= self.data["web_bindings"].pop(session_name, None) is not None
            # 停卡可能早于首次启动对账。撤销收编凭证，仍保留在途记录防止重投再次启动。
            for rec in self.data["inflight_ops"].values():
                if rec.get("op") == "launch_worker" and rec.get("session_name") == session_name and rec.get("adopted"):
                    del rec["adopted"]
                    changed = True
            if changed:
                self._save_unlocked()

    def guard_events(self, *, add=None, accepted=()):
        with self._lock:
            pending = self.data["guard_events"]
            if add:
                pending[add["event_id"]] = add
            for eid in accepted:
                pending.pop(eid, None)
            if add or accepted:
                self._save_unlocked()
            return list(pending.values())[:16]

    def save_outage(self, elapsed):
        with self._lock:
            outage = {"board": {"elapsed": int(elapsed)}} if elapsed else {}
            if self.data["outage"] != outage:
                self.data["outage"] = outage
                self._save_unlocked()

    def managed_sessions(self, *, identities_only: bool = False) -> dict[str, dict[str, Any]]:
        with self._lock:
            return {k: dict(v) for k, v in self.data["managed_sessions"].items()
                    if not identities_only or _has_session_fields(v)}

    @staticmethod
    def missing_sessions(before, sessions, generation, sample_id):
        """同名或同端点仍在就保留。只发送身份摘要，不上传本地托管记录。"""
        names = {s["name"] for s in sessions}
        endpoints = {s.get("endpoint") for s in sessions if s.get("endpoint")}
        return {name: missing_identity(card, generation, card.get("missing_sample") or sample_id)
                for name, card in before.items() if _has_session_fields(card)
                and name not in names and card.get("endpoint") not in endpoints}

    def _prune_barriers(self):
        names, endpoints, pending, probes = set(), set(), set(), {}
        for field in ("inflight_ops", "pending_creates", "pending_acks"):
            for oid, rec in self.data[field].items():
                if field == "inflight_ops" and _readonly_launch(self.pool_id, rec):
                    probes[oid] = rec
                    continue
                pending.add(oid)
                names.add(rec.get("session_name"))
                if rec.get("endpoint"):
                    endpoints.add(rec["endpoint"])
        return names, endpoints, pending, probes

    def _finish_missing_probe(self, name, card, probes, pending):
        related = [(oid, rec) for oid, rec in probes.items()
                   if rec["session_name"] == name or rec["endpoint"] == card.get("endpoint")
                   or oid == card.get("launch_op_id")]
        if not related:
            return True
        oid, rec = related[0]
        if (len(related) != 1 or oid in pending or rec["session_name"] != name or rec["endpoint"] != card.get("endpoint")
                or card.get("instance_id") not in (None, rec["instance_id"]) or card.get("launch_op_id") not in (None, oid)):
            return False
        self.data["inflight_ops"].pop(oid)
        self._complete_unlocked(oid, dict(_launch_identity(oid, rec), ok=False, error_kind="reclaimed"), util.now())
        return True

    def prune_managed_sessions(self, before, body, confirmed):
        """只在同代次第二次缺失且看板明确确认后清理。采样期间更新的记录留到下一轮。"""
        missing = body["missing_sessions"]
        with self._lock:
            if self.data["control_gen"] != body["control_gen"] or self.data["sample_seq"] != body["sample_seq"]:
                return
            managed = self.data["managed_sessions"]
            names, endpoints, pending, probes = self._prune_barriers()
            changed = False
            for name, card in before.items():
                if managed.get(name) != card:
                    continue
                if name not in missing:
                    if managed[name].pop("missing_sample", None):
                        changed = True
                    continue
                if card.get("sync_receipt") or card.get("slot_receipts"):
                    continue
                if not card.get("missing_sample"):
                    managed[name]["missing_sample"] = body["sample_id"]
                    changed = True
                    continue
                if not isinstance(confirmed, dict) or confirmed.get(name) != missing[name]:
                    continue
                if (name in names or card.get("endpoint") in endpoints
                        or card.get("origin_op_id") in pending or card.get("launch_op_id") in pending):
                    continue
                if not self._finish_missing_probe(name, card, probes, pending):
                    continue
                del managed[name]
                changed = True
            if changed:
                self._save_unlocked()


# ==============================================================================
# 多看板出站 HTTPS 切流传输层（复接看板内网/公网双入口与 409 standby 切主）
# ==============================================================================

class BoardTransport:
    """供给侧出站 HTTPS 客户端：仅带 lmcp_ 令牌、自动绕过代理直连内网、支持 client.servers() 的 {url, ctx} 切流与总超时预算（P2-06）。"""

    def __init__(
        self,
        urls: Sequence[str],
        token: str,
        *,
        ca: str | None = None,
        servers: Sequence[Mapping[str, Any]] | None = None,
        requester: HttpRequester | None = None,
        mono: Callable[[], float] = time.monotonic,
    ) -> None:
        entries: list[dict[str, Any]] = []
        if servers:
            for item in servers:
                if not isinstance(item, Mapping):
                    continue
                u = str(item.get("url") or "").strip().rstrip("/")
                if u:
                    entries.append({"url": u, "ctx": item.get("ctx")})
        for u in urls:
            cu = str(u).strip().rstrip("/")
            if cu and not any(e["url"] == cu for e in entries):
                entries.append({"url": cu, "ctx": None})
        if not entries:
            raise ValueError("至少需要一个看板地址 --url")
        self.servers = entries
        self.urls = [e["url"] for e in entries]
        self.token = str(token).strip()
        self.ca = ca
        self._idx = 0
        self._requester = requester
        self._mono = mono
        self.poll = HG.PollConnection()
        self.on_result = None

    def update_servers(self):
        """只用守护已配置的入口和对应证书，先试刚成功的入口。"""
        start = self._idx
        for step in range(len(self.urls)):
            idx = (start + step) % len(self.urls)
            url = self.urls[idx]
            yield {"url": url, "ctx": self._ssl_ctx(idx, url)}

    def cancel_poll(self, *, generation):
        self.poll.cancel(generation)

    def active_url(self) -> str:
        return self.urls[self._idx]

    def _ssl_ctx(self, idx: int, url: str) -> ssl.SSLContext | None:
        if not url.startswith("https://"):
            return None
        preset = self.servers[idx].get("ctx")
        if isinstance(preset, ssl.SSLContext):
            return preset
        if self.ca and Path(self.ca).is_file():
            return ssl.create_default_context(cafile=self.ca)
        return ssl.create_default_context()

    def _http_once(
        self,
        idx: int,
        base: str,
        method: str,
        path: str,
        body: Mapping[str, Any] | None,
        timeout: float,
        poll_generation: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        if self._requester is not None:
            return self._requester(base, method, path, body, timeout)
        url = base + path
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {
            CL.HEADER: dist.version(),
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
            "User-Agent": f"labmon-colab-host/{HOST_VERSION}",
        }
        if data is not None:
            headers["Content-Type"] = "application/json"
        if poll_generation is not None:
            return self.poll.request(url, headers, self._ssl_ctx(idx, url), timeout, poll_generation)
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        opener = CL.opener(self._ssl_ctx(idx, url), CL._NoRedirect())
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

    def request(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        *,
        timeout: float = 30.0,
        min_hop_timeout: float | None = None,
        poll_generation: int | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """向当前主入口发请求：短请求按剩余入口均分预算；长轮询保证单跳至少 min_hop_timeout 不被砍半误超时（P1-R05/P2-06）。"""
        n = len(self.urls)
        min_hop = float(min_hop_timeout) if min_hop_timeout is not None else 0.0
        budget = max(1.0, float(timeout), min_hop * n if min_hop > 0 else 0.0)
        deadline = self._mono() + budget
        last_code = 0
        last_body: dict[str, Any] = {"error": "无可用看板入口"}
        start_idx = self._idx
        for step in range(n):
            rem = deadline - self._mono()
            if step > 0 and rem <= 0.1:
                break
            idx = (start_idx + step) % n
            left = n - step
            if min_hop > 0:
                hop_to = max(min_hop, rem / left) if rem > 0 else min_hop
            else:
                hop_to = max(0.5, min(budget, rem / left)) if rem > 0 else 0.5
            if poll_generation is not None and poll_generation <= self.poll.cancelled:
                return 0, {}
            code, data = self._http_once(idx, self.urls[idx], method, path, body, hop_to, poll_generation)
            if poll_generation is not None and poll_generation <= self.poll.cancelled:
                return 0, {}
            last_code, last_body = code, data
            if code == 200:
                self._idx = idx
                break
            if (code == 409 and data.get("standby")) or code in (0, 502, 503, 504):
                self._idx = (idx + 1) % n
                continue
            break
        # 入口间切流仍是同一次请求，逐跳上报会把成功的对账判成断线重连并作废本代采样。
        if self.on_result:
            self.on_result(last_code, bool(last_code == 200 and isinstance(last_body, dict) and last_body.get("ok") is True))
        return last_code, last_body


# ==============================================================================
# 供给侧本机常驻守护核心（重连对账、领单闭环、用量/Drive 同步、低频保活、两阶段停卡）
# ==============================================================================

def _instance_lock(path: Path):
    # 独立锁文件不随状态 JSON 原子替换。文件描述符默认不可继承，exec 成功时内核关锁。
    return osutil.file_lock(path.with_suffix(".lock"), nonblocking=True)


def _session_runner(host, name, binding):
    runner = getattr(host, "runner", None)
    managed = getattr(getattr(host, "state", None), "managed_sessions", None)
    local = (managed().get(name) or {}) if managed else {}
    if local.get("endpoint") and binding.get("endpoint") and local["endpoint"] != binding["endpoint"]:
        raise CR.ProbeError("托管实例身份不符", "stop_endpoint")
    target = local if local.get("attach_by") == "endpoint" else binding
    if target.get("attach_by") != "endpoint":
        endpoint = local.get("endpoint") or binding.get("endpoint")
        if endpoint and getattr(host, "_recovered_endpoints", {}).get(name) == endpoint:
            return CC.endpoint_runner(runner, endpoint)
        if endpoint and runner is CC.transport:
            return CC.endpoint_runner(runner, endpoint, exec_only=True)
        return runner
    if not web_binding(name, target):
        raise CR.ProbeError("网页实例身份不符", "stop_endpoint")
    return CC.endpoint_runner(runner, target["endpoint"])


def _stop_protected(host, name, local, payload, cancel, offline=False):
    if offline and (local.get("cancel_hold") or host.auto_sync.blocks_delivery_check(name)):
        return True
    if name in vars(host).get("_recovering", ()):
        return True
    if cancel:
        return not payload.get("guard_version") or host.auto_sync.blocks_delivery_check(name)
    return "cancel_identity" in payload or HG.recovery_protected(local, payload)


def _claim_stop(host, name, current, status, payload, options, cancel):
    if cancel:
        options["cancel_identity"] = payload["cancel_identity"]
    state = host._vm_status(name, {**current, **status}, claim=True, **options)
    if cancel:
        if not state.get("release_claimed") or state.get("recovery_keep") or not HG.cancel_matches(state, payload["cancel_identity"]):
            return {}
        if any(state.get(k) != status.get(k) for k in ("lease_gen", "attempt_id", "lease_id")):
            return {}
        host.state.note_managed_session(name, dict(recovery_keep=False))
    return state


class ColabHostDaemon:
    """Colab 池供给侧本机常驻守护。支持离线合成 Runner + HttpRequester + 确定性时钟单测。"""

    def __init__(
        self,
        *,
        pool_id: str,
        urls: Sequence[str],
        token: str,
        ca: str | None = None,
        servers: Sequence[Mapping[str, Any]] | None = None,
        colab_bin: str | None = None,
        colab_config: str | None = None,
        colab_auth: str | None = None,
        pool_root: str | None = None,
        state_path: Path | None = None,
        poll_timeout_s: float = DEFAULT_POLL_TIMEOUT_S,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        usage_sync_s: float = DEFAULT_USAGE_SYNC_S,
        keepalive_s: float = DEFAULT_KEEPALIVE_S,
        cli_version_check_s: float = DEFAULT_CLI_VERSION_CHECK_S,
        offline_stop_s: float = HG.OFFLINE_STOP_S,
        runner: CR.Runner | None = None,
        requester: HttpRequester | None = None,
        drive_auth: CD.DriveAuthProvider | None = None,
        clock: Callable[[], float] = util.now,
        mono_ns: Callable[[], int] = time.monotonic_ns,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.pool_id = CLP.canonical_pool_id(pool_id)
        self.colab_bin = colab_bin or "colab"
        self.colab_config = colab_config
        self.colab_auth = CR.normalize_colab_auth(colab_auth)
        self.pool_root = pool_root
        self.poll_timeout_s = max(0.0, float(poll_timeout_s))
        self.heartbeat_s = max(0.05, float(heartbeat_s))
        self.usage_sync_s = max(60.0, float(usage_sync_s))
        self.keepalive_s = max(60.0, float(keepalive_s))
        self.cli_version_check_s = max(60.0, float(cli_version_check_s))
        self.runner: CR.Runner = CC.transport if runner is None else runner
        self.transport = BoardTransport(urls, token, ca=ca, servers=servers, requester=requester)
        self._provider_epoch: int | None = None
        self.state = ProviderLocalState(state_path or default_host_state_path(self.pool_id), self.pool_id)
        self._receipt_lock = threading.Lock()
        self._probe_receipts: dict[str, dict] = {}
        self._recovering: set[str] = set()
        self.recovery = HG.RecoveryMonitor(self.transport.cancel_poll)
        self.inhibitor = HG.SleepInhibitor()
        self.watchdog = HG.ProviderWatchdog(offline_stop_s)
        self.idle_release_s = None
        self.transport.on_result = self._observe_board
        self.drive_auth = drive_auth
        self.sharing = DriveSetup(self.pool_id, root=pool_root, provider=drive_auth, previous=self.state.drive_probe())
        self.auto_sync = AutoSync(self)
        self._drive_queue = queue.Queue(maxsize=1)
        self._drive_busy = threading.Lock()
        self._public_thread: threading.Thread | None = None
        self._reload = False
        self._instance: contextlib.ExitStack | None = None
        self._work_gate = threading.Lock()
        self._background_jobs = 0
        self._poll_busy = False
        self._unreconciled_since: float | None = None
        self._retry_update_at = 0.0
        self._update_thread: threading.Thread | None = None
        self._update_ready: tuple[str, bool, dist.Installed] | None = None
        self.clock = clock
        self.mono_ns = mono_ns
        self.sleep = sleep
        self.stop_ev = threading.Event()
        self.reconciled = False
        self._last_usage_sync = 0.0
        self._drive_targets: dict[str, list[str]] = {}
        self._targets_at = 0.0
        self._pending_usage: dict[str, Any] | None = None
        self._pending_usage_at: float | None = None
        self._pending_usage_gen = 0
        self._pending_drive_summary: dict[str, Any] | None = None
        self._pending_drive_gen = 0
        self._fail_streak = 0
        self._boot_id = secrets.token_hex(4)
        self._last_observed_at = 0.0
        self._recovered_endpoints: dict[str, str] = {}
        self._live_names: set[str] | None = None
        self._offline_check: threading.Thread | None = None
        self._sample_lock = threading.Lock()
        self._seen_complete_endpoints: set[str] | None = None
        self._endpoint_births: dict[str, float] = {}
        self._complete_seq = -1
        self._hb_lock = threading.Lock()
        self._stats_lock = threading.Lock()
        self._stats_wake = threading.Event()
        self._delivery_lock = threading.Lock()
        self._delivery_check_state: dict[str, tuple[tuple[Any, ...], int, float]] = {}
        self._stats_force = False
        self._stats_health = {}
        self._stats_proxy = None
        self._stats_fail_streak = 0
        self._stats_next_due = 0.0
        self._cli_version_info: dict[str, Any] | None = self.state.colab_cli()
        self._last_cli_version_check = 0.0
        self._pool_members: list[str] = [CLP.colab_pool_owner(self.pool_id) or ""]

    @contextlib.contextmanager
    def _background(self):
        """后台各链路并发工作，只在登记、注销和空闲换版时互斥。"""
        with self._work_gate:
            self._background_jobs += 1
        try:
            yield not self.stop_ev.is_set()
        finally:
            with self._work_gate:
                self._background_jobs -= 1

    def _only_launch_probes(self):
        return all(_readonly_launch(self.pool_id, rec) for _, rec in self.state.inflight_items())

    def _update_idle(self, *, sync_locked: bool = False, allow_unreconciled: bool = False) -> bool:
        return ((self.reconciled or allow_unreconciled) and not self.stop_ev.is_set() and not self.recovery.pending.is_set()
                and not self._background_jobs and not self._drive_busy.locked() and self._drive_queue.empty()
                and not (self._offline_check and self._offline_check.is_alive())
                and not (self._public_thread and self._public_thread.is_alive())
                and not self.auto_sync.has_pending_work(locked=sync_locked)
                and self._only_launch_probes()
                and not self.state.pending_ack_items() and not self.state.pending_ack_items(drive=True))

    def _update_failed(self, commit: str, stage: str, exc: Exception) -> None:
        # 安装器已登记安装失败。网络与切换错误只记类别，不把入口或凭据写入冷却文件。
        reason = f"供给端{stage}失败（{type(exc).__name__}）"
        try:
            if not dist.failed_wait(commit):
                dist.note_failure(commit, dist.Unavailable(reason))
        except OSError:
            _host_log("自动升级冷却记录不可写，按进程内间隔重试")
        _host_log(f"labmon {dist.short(commit)} {reason}，冷却后重试")

    def _install_update(self, commit: str, escape: bool) -> None:
        """独立安装，不占用心跳、保活与保护巡检的锁。只有主循环能切换进程。"""
        try:
            if self.stop_ev.is_set() or dist.failed_wait(commit):
                return
            source = self.transport.token, self.transport.update_servers()
            got, inst = CL.install_update(commit, auto=True, source=source)
            if inst is not None and not self.stop_ev.is_set():
                self._update_ready = got, escape, inst
        except Exception as exc:
            self._update_failed(commit, "下载或安装", exc)

    def _update_after_heartbeat(self, code, response, complete, check_update):
        """后台心跳也跟踪恢复，只有主循环能发起安装和切换。"""
        escape = not (self.reconciled and complete)
        reachable = code == 200 and response.get("ok") is True
        if reachable and not response.get("stale_sample") and type(response.get("idle_release_s")) is int:
            self.idle_release_s = response["idle_release_s"]
        if escape:
            if self._unreconciled_since is None:
                self._unreconciled_since = util.monotonic()
        elif (reachable and response.get("reconcile_accepted", True)
              and not response.get("duplicate_sample") and not response.get("stale_sample")):
            self._unreconciled_since = None
            self.state.record_escape(None)
        else:
            return
        if check_update and reachable:
            self._try_update(response, escape=escape)

    def _update_allowed(self, commit: str, escape: bool, *, sync_locked: bool = False) -> bool:
        since = self._unreconciled_since
        if escape != (since is not None):
            return False
        if since is not None and (util.monotonic() - since < UPDATE_ESCAPE_GRACE_S
                                  or self.state.escape_attempted(commit) or self.state.pending_creates()):
            return False
        return (not dist.failed_wait(commit)
                and self._update_idle(sync_locked=sync_locked, allow_unreconciled=escape))

    def _try_update(self, response: Mapping[str, Any], *, escape: bool) -> None:
        commit = response.get("commit")
        if (self._instance is None
                or response.get("client_status") not in ("outdated", "below_minimum")
                or not isinstance(commit, str) or not config.COMMIT_RE.fullmatch(commit)
                or not dist.installed() or commit == dist.version() or not self._update_allowed(commit, escape)
                or (self._update_thread and self._update_thread.is_alive())):
            return
        if self._update_ready is None or self._update_ready[:2] != (commit, escape):
            if util.monotonic() < self._retry_update_at:
                return
            self._retry_update_at = util.monotonic() + CL.UPDATE_RETRY_S
            self._update_ready = None
            thread = threading.Thread(target=self._install_update, args=(commit, escape), name="colab-update", daemon=True)
            try:
                thread.start()
                self._update_thread = thread
            except RuntimeError as exc:
                self._update_failed(commit, "启动安装线程", exc)
            return

        # 安装期间照常接单。只在目标仍匹配、且没有新工作时封住入口切换。
        try:
            with self._work_gate, self.auto_sync.lock:
                if not self._update_allowed(commit, escape, sync_locked=True):
                    return
                _, _, inst = self._update_ready
                self._update_ready = None
                executable = dist.updated_executable(inst, commit)
                self.inhibitor.close()
                _host_log(f"已安装 labmon {dist.short(commit)}，正在切换供给端")
                if not self.stop_ev.is_set():
                    if escape:
                        self.state.record_escape(commit)
                        _host_log("对账长期未完成，执行逃生热更新")
                    self._restart(inst, executable, self._instance)
        except Exception as exc:
            self._update_failed(commit, "切换入口", exc)

    def _restart(self, inst: dist.Installed, executable: Path, instance: contextlib.ExitStack) -> None:
        args = list(sys.argv[1:])
        env = dict(os.environ)
        # 前台显式传入的令牌仅经环境交接，服务安装的 --token-file 原样保留。
        for i in reversed(range(len(args))):
            if args[i] == "--token" or args[i].startswith("--token="):
                env["LABMON_COLAB_HOST_TOKEN"] = self.transport.token
                del args[i:i + (2 if args[i] == "--token" else 1)]
        if not dist._is_win():
            os.execve(executable, [str(inst.fixed), *args], env)
            return
        if os.environ.get(HW.SUPERVISED) == "1":
            # 启动器等待本进程完整退出。清理线程期间仍持有版本锁与本池锁。
            self._reload = True
            self.stop_ev.set()
            return
        dist.release_version()
        instance.close()
        try:
            subprocess.Popen([str(executable), *args], env=env, close_fds=True, **osutil.no_window_kwargs())
        except Exception:
            dist.hold_version()
            try:
                instance.enter_context(_instance_lock(self.state.path))
            except OSError:
                self.stop_ev.set()
                _host_log("无法重新取得本池单实例锁，停止接单")
            raise
        self.stop_ev.set()

    def _observe_board(self, code, valid):
        self.watchdog.observe_board(ok=valid, mono=time.monotonic())
        self.recovery.note_board_result(code, valid=valid)
        if self.recovery.pending.is_set():
            self.reconciled = False
        if valid and self.state.data["outage"]:
            self.state.save_outage(0)

    def _next_sample_meta(self) -> tuple[str, int, float]:
        """铁律 1 + 清单 3（P0-R01/P0-Q01/P1-V02）：持久化跨重启单调递增 sample_seq，在采样完成瞬间固化 (sample_id, sample_seq, observed_at)。"""
        with self._sample_lock:
            seq = self.state.next_sample_seq()
            obs = round(float(self.clock()), 6)
            if obs < self._last_observed_at - 10:
                self._boot_id = secrets.token_hex(4)
                self._last_observed_at = obs
            if obs > self._last_observed_at:
                self._last_observed_at = obs
            return f"s-{self._boot_id}-{seq}", seq, obs

    def _sample_sessions(self) -> tuple[list[dict[str, Any]], str | None, str, str, int, float]:
        """采集一次 `colab sessions` 并在采集瞬间固化 (sample_id, sample_seq, observed_at)（清单 3 / P0-V03）。"""
        # 仅使用采样开始前已返回成功的申请，防止并行心跳拿旧列表补写归属。
        creates = self.state.pending_creates(include_inflight=True)
        raw_s, ls_err, ls_kind = list_colab_sessions(
            self.runner, self.colab_bin, colab_config=self.colab_config, colab_auth=self.colab_auth, wait=self.sleep,
            on_notice=self._note_cli_update_notice,
        )
        ok = ls_err is None and not _has_ambiguous_sessions(raw_s)
        mono = time.monotonic()
        self.watchdog.observe_google(ok=ok, mono=mono)
        if ok:
            if creates:
                named = {s["name"]: s for s in raw_s if s["name"] != "?"}
                for oid, rec in creates.items():
                    if rec.get("session_name") in named:
                        self.state.bind_created(oid, rec, named[rec["session_name"]])
            self._observe_sessions(raw_s)
        if ok and self.watchdog.offline_since is None:
            elapsed = self.state.data["outage"].get("board", {}).get("elapsed")
            if elapsed:
                self.watchdog.offline_since = mono - elapsed
        sid, sseq, obs_at = self._next_sample_meta()
        return raw_s, ls_err, ls_kind, sid, sseq, obs_at

    def _observe_sessions(self, sessions):
        cards = self._session_cards()
        indexed = session_index(sessions, cards)
        self._live_names = set(indexed or {})
        if indexed is None or len(indexed) < len(sessions):
            self._live_names.add("?")
        for key, item in (indexed or {}).items():
            if item["name"] == "?":
                self._remember_endpoint(key, item["endpoint"], cards)

    def _session_cards(self):
        # 未启动的收编卡只需识别，不据此赋予本地停卡权。启动未回执时沿用在途证明。
        cards = self.state.managed_sessions(identities_only=True)
        for _, rec in self.state.inflight_items():
            name = rec.get("session_name")
            if rec.get("op") in ("launch_worker", "stop") and valid_endpoint(rec.get("endpoint")) and (
                    adopted_binding(name, rec) or CLP.is_managed_session_name(name, owner=CLP.colab_pool_owner(self.pool_id))):
                cards.setdefault(name, rec)
        return {**self.state.adoption_bindings(), **cards}

    def _remember_endpoint(self, name, endpoint, cards):
        # 只切通信通道，不授予收编或停卡权。重启由首次完整快照重建。
        if name != "?" and not web_binding(name, cards.get(name, {})) and session_key(
                {"name": "?", "endpoint": endpoint}, cards) == name:
            self._recovered_endpoints[name] = endpoint

    def _verify_reclaimed_via_sessions(self, sname, endpoint, *, sessions=None):
        """仅完整列表确认原端点消失才认回收。启动对账直接复用本轮采样。"""
        if sessions is None:
            sessions, err, _ = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                   colab_auth=self.colab_auth, wait=self.sleep)
            if err is not None:
                return False
        cards = self._session_cards()
        if not valid_endpoint(endpoint) or (cards.get(sname, {}).get("endpoint") or endpoint) != endpoint:
            return False
        if not _sessions_snapshot_trustworthy(True, sessions, grab={"warm_cards": cards})[0]:
            return False
        for item in sessions:
            if item.get("endpoint") == endpoint:
                self._remember_endpoint(sname, endpoint, cards)
                return False
        return not any(s.get("name") == sname or not s.get("endpoint") for s in sessions)

    def _local_ambiguous(self, sessions: Sequence[Mapping[str, Any]]) -> bool:
        pending = self.state.inflight_items() + self.state.pending_ack_items()
        cards = self._session_cards()
        if any(card.get("identity_conflict") for card in cards.values()):
            return True
        # 未决创建的同名冲突由看板逐笔处理，不能给替换端点补上原操作号。
        creating = self.state.pending_creates()
        for item in sessions:
            name = item.get("name")
            local = cards.get(name, {})
            if local.get("origin_op_id") in creating and not local.get("instance_id") and session_conflict(local, item):
                cards.pop(name)
        return not _sessions_snapshot_trustworthy(
            True, sessions, grab={"warm_cards": cards},
            inflight=any(r.get("op") in ("new", "stop", "launch_worker")
                         and (r.get("op") == "new" or not valid_endpoint(r.get("endpoint"))) for _, r in pending)
        )[0]

    def _idle_predecessor(self, name, local, incoming):
        """仅准备、冷启和原启动只读复探可沿用同端点的空绑定。"""
        if not (web_binding(name, local) and web_binding(name, incoming) and incoming.get("pool_id") == self.pool_id
                and incoming.get("instance_id") and local.get("instance_id") and local["instance_id"] == incoming.get("prev_instance_id")):
            return False
        if any(local.get(k) for k in ("launch_op_id", "lease_id", "lease_gen", "guard_version", "recovery_keep",
                                      "local_busy", "guard_state", "cancel_hold", "control_active", "active_slots")):
            return False
        return idle_session(incoming, dict(local, local_busy=False, guard_state=local.get("last_guard_state")))

    def _is_owned_locally(self, session_name: str, payload: Mapping[str, Any] | None = None, cold=False) -> bool:
        if session_name.strip() in ("", "?"):
            return False
        local = self.state.managed_sessions(identities_only=True).get(session_name) or {}
        incoming = payload or {}
        if any(rec.get("pool_id", self.pool_id) != self.pool_id for rec in (incoming, local)):
            return False
        if cold and self._idle_predecessor(session_name, local, incoming):
            local = dict(local, instance_id=incoming["instance_id"])
        if session_conflict(local, incoming) or local.get("identity_conflict") or local.get("missing_sample"):
            return False
        if _has_adoption(local, incoming):
            # 缓存只找回原键。首次操作须由本池指令携带收编证明，后续仍核对本机落盘的端点。
            proof = local if local.get("adopted") else incoming
            if not adopted_binding(session_name, proof):
                return False
            if local and (not local.get("adopted") or incoming.get("adopted", True) is not True):
                return False
            if not local and (incoming.get("pool_id") != self.pool_id or not incoming.get("instance_id")
                              or not incoming.get("attach_by")):
                return False
            cached = self.state.adoption_bindings().get(session_name, {})
            return all(not rec.get("attach_by") or rec["attach_by"] == proof.get("attach_by", "name")
                       for rec in (incoming, local, cached)) and not session_conflict(cached, proof)
        if incoming.get("attach_by") == "endpoint":
            return False
        return bool(CLP.is_managed_session_name(session_name, owner=CLP.colab_pool_owner(self.pool_id))
                    and (local.get("origin_op_id") or (local.get("instance_id") and local.get("launch_op_id"))))

    def _restore_guard_bindings(self, bindings, sessions):
        cards = self._session_cards()
        indexed = session_index(sessions, cards) or {}
        local = self.state.managed_sessions()
        for item in bindings:
            name = item.get("session_name")
            here = local.get(name, {})
            op = item.get("vm_launch_op_id")
            if (here.get("guard_version") or item.get("guard_version") != 1 or not op or not item.get("instance_id")
                    or not item.get("endpoint") or indexed.get(name, {}).get("endpoint") != item["endpoint"]):
                continue
            pending = self.state.get_inflight(op) or {}
            if not self._is_owned_locally(name, {**pending, **item}):
                continue
            if not pending and not (
                (here.get("launch_op_id") == op and here.get("instance_id") == item["instance_id"])
                or (here.get("origin_op_id") and here["origin_op_id"] == item.get("origin_op_id")
                    and here.get("endpoint") == item["endpoint"])
            ):
                continue
            if here.get("launch_op_id") and here["launch_op_id"] != op:
                continue
            self.state.restore_guard(name, here, dict(guard_version=1, launch_op_id=op, instance_id=item["instance_id"],
                                     endpoint=item["endpoint"], attach_by=pending.get("attach_by") or here.get("attach_by"), host_id=item.get("host_id"), adopted=_has_adoption(here, pending)), self.clock())

    def _add_observed_births(self, sessions: list[dict[str, Any]], seq: int, observed_at: float) -> None:
        """完整快照首轮只建基线，后续仅为新端点补记首次观测时间。"""
        with self._sample_lock:
            # 巡检回执和心跳可能交错，迟到的快照不能回滚端点集合。
            if seq < self._complete_seq:
                return
            current = {s["endpoint"] for s in sessions if s.get("endpoint")}
            if len(current) != len(sessions):
                return
            previous = self._seen_complete_endpoints
            self._seen_complete_endpoints = current
            self._complete_seq = seq
            if previous is None:
                return
            for endpoint in previous - current:
                self._endpoint_births.pop(endpoint, None)
            for item in sessions:
                if item.get("born_at") or item.get("started_at"):
                    continue
                endpoint = item["endpoint"]
                if endpoint not in previous:
                    self._endpoint_births[endpoint] = observed_at
                if endpoint in self._endpoint_births:
                    item["born_at"] = self._endpoint_births[endpoint]

    @staticmethod
    def _session_actions(key, endpoint, pending):
        return {oid: rec for oid, rec in pending if rec.get("session_name") == key
                or (endpoint and rec.get("endpoint") == endpoint)}

    def _session_activity(self, key, item, loc, binding, pending):
        """纯回执不授予身份。只有本池唯一绑定才可为首次收编提供空闲采样。"""
        endpoint = item.get("endpoint")
        actions = self._session_actions(key, endpoint, pending)
        quiet = self._launch_quiet(key, loc, sampling=True)
        if actions or not quiet:
            item["local_busy"] = True
        if not self._activity_binding(key, binding, endpoint):
            return
        if quiet and not actions:
            item["local_busy"] = False
        if quiet and not loc.get("launch_op_id") and len(actions) == 1:
            oid, rec = next(iter(actions.items()))
            if _bound_launch(self.pool_id, rec) and rec["session_name"] == key and rec["endpoint"] == endpoint:
                item["local_launch_op_id"] = oid

    def _activity_binding(self, key, binding, endpoint):
        if not valid_endpoint(endpoint) or binding.get("endpoint") != endpoint or binding.get("pool_id", self.pool_id) != self.pool_id:
            return False
        if adopted_binding(key, binding):
            return True
        return bool(binding.get("origin_op_id") and CLP.is_managed_session_name(key, owner=CLP.colab_pool_owner(self.pool_id)))

    @staticmethod
    def _managed_fields(item, loc, key, creates):
        if session_conflict(loc, item) or (loc.get("endpoint") and not item.get("endpoint")):
            item["local_busy"] = True
            return
        if not loc.get("endpoint") or loc.get("identity_conflict") or loc.get("missing_sample"):
            item["local_busy"] = True
            item.pop("local_launch_op_id", None)
        item["adopted"] = bool(loc.get("adopted"))
        item.update({k: loc.get(k) for k in ("host_id", "instance_id", "remote_pid", "lease_gen", "attempt_id")})
        if loc.get("endpoint"):
            # 收编后的进程启动时间不能代表 VM 出生时间。
            if not loc.get("adopted"):
                item.setdefault("started_at", loc.get("started_at"))
            item["origin_op_id"] = loc.get("origin_op_id")
            if item["name"] == "?" and key != "?" and item["origin_op_id"] in creates:
                item["name"] = key
        item["guard_state"] = loc.get("last_guard_state") or ""

    def _enrich_sessions(self, raw_sessions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        managed = self.state.managed_sessions(identities_only=True)
        m_map = self._session_cards()
        creates = self.state.pending_creates()
        pending = self.state.inflight_items() + self.state.pending_ack_items()
        indexed = session_index(raw_sessions, m_map) or {}
        out: list[dict[str, Any]] = []
        for s in raw_sessions:
            item = dict(s)
            key = session_key(item, m_map)
            loc = managed.get(key)
            if indexed.get(key) is s:
                self._session_activity(key, item, loc or {}, m_map.get(key, {}), pending)
            if loc:
                self._managed_fields(item, loc, key, creates)
            else:
                # 名称前缀只标记候选，不能替代本机托管凭证。
                if any(rec["session_name"] == key for rec in creates.values()):
                    item["managed"] = False
                item.setdefault("adopted", False)
            out.append(item)
        return out

    def _cli_version_snapshot(self) -> dict[str, Any] | None:
        with self._stats_lock:
            return dict(self._cli_version_info) if self._cli_version_info else None

    def _update_cli_version(
        self,
        *,
        version: str | None = None,
        latest: str | None = None,
        checked: bool = False,
    ) -> dict[str, Any] | None:
        now = round(float(self.clock()), 3)
        to_persist: dict[str, Any] | None = None
        with self._stats_lock:
            prev = dict(self._cli_version_info) if self._cli_version_info else {}
            eff_ver = version or prev.get("version")
            eff_lat = latest or prev.get("latest")
            if latest and prev.get("latest"):
                p_new = CC.parse_colab_cli_version(latest)
                p_old = CC.parse_colab_cli_version(prev.get("latest"))
                if p_new and p_old and p_old[1] > p_new[1]:
                    eff_lat = p_old[0]
            eff_chk = now if checked else (prev.get("checked_at") or now)
            merged = CC.colab_cli_status(eff_ver, latest=eff_lat, checked_at=eff_chk)
            if merged is not None:
                prev_sig = (prev.get("version"), prev.get("latest"), prev.get("outdated"), prev.get("update_available"))
                new_sig = (merged["version"], merged["latest"], merged["outdated"], merged["update_available"])
                if new_sig != prev_sig or (checked and not prev.get("checked_at")):
                    self._cli_version_info = merged
                    to_persist = dict(merged)
                elif checked:
                    self._cli_version_info = merged
        if to_persist is not None:
            self.state.colab_cli(to_persist, colab_bin=self.colab_bin)
        return self._cli_version_snapshot()

    def _note_cli_update_notice(self, cur: str | None, lat: str | None) -> None:
        if cur or lat:
            self._update_cli_version(version=cur, latest=lat, checked=False)

    def _refresh_cli_version(self, *, force: bool = False, allow_exec: bool = True) -> dict[str, Any] | None:
        """低频检测本机 google-colab-cli 版本（恢复对账仅读零子进程元数据，常规低频统计允许回退 version）。"""
        now = self.clock()
        with self._stats_lock:
            due = force or self._last_cli_version_check <= 0 or (now - self._last_cli_version_check) >= self.cli_version_check_s
        if not due:
            return self._cli_version_snapshot()
        ver, lat = CC.probe_colab_cli_version(self.colab_bin, runner=self.runner, allow_exec=allow_exec)
        if allow_exec or ver or lat:
            with self._stats_lock:
                self._last_cli_version_check = now
        if ver or lat:
            return self._update_cli_version(version=ver, latest=lat, checked=True)
        return self._cli_version_snapshot()

    def _request_stats_refresh(self) -> None:
        """标记强制异步刷新 usage 与 Drive 配额并清零失败退避，立即唤醒独立统计线程。"""
        with self._stats_lock:
            self._stats_force = True
            self._stats_fail_streak = 0
            self._stats_next_due = 0.0
        self._stats_wake.set()

    def _stats_due_unlocked(self, now: float) -> bool:
        """判断统计采集是否到期（调用方须持 _stats_lock）。"""
        if self._stats_force:
            return True
        if self._stats_next_due > 0.0:
            return now >= self._stats_next_due
        return self._last_usage_sync <= 0 or (now - self._last_usage_sync) >= self.usage_sync_s

    def _stats_wait_timeout(self) -> float:
        """计算 _stats_loop 下一轮等待时长：有强制刷新且已对账时立即执行，失败退避期内按剩余退避等待。"""
        base_wake_s = max(1.0, min(self.usage_sync_s, 60.0))
        with self._stats_lock:
            if self.reconciled and self._stats_force:
                return 0.0
            if self._stats_next_due > 0.0:
                rem = self._stats_next_due - self.clock()
                if rem > 0.0:
                    return min(CC.PROXY_TTL, max(0.05, rem))
                return 0.0 if self.reconciled else base_wake_s
        return base_wake_s

    def _stats_ready(self, force, usage_only):
        # 只在采集线程或显式刷新中检查，探测期间不占心跳读取缓存的锁。
        fingerprint = CC.proxy_fingerprint() if CC.uses_transport(self.runner) else None
        with self._stats_lock:
            previous = self._stats_proxy
            self._stats_proxy = fingerprint
            if self._stats_next_due and previous and fingerprint and (
                previous[0] != fingerprint[0] or (fingerprint[1] and not previous[1])
            ):
                self._stats_next_due = 0.0
                self._stats_fail_streak = 0
                force = True
            if not force and not self._stats_due_unlocked(self.clock()):
                return False
            if not usage_only:
                self._stats_force = False
            return True

    def _record_stats(self, key, ok, kind):
        with self._stats_lock:
            at = round(self.clock(), 3)
            sample = guard.stats_sample(self._stats_health.get(key), at, ok=ok, kind=kind)
            self._stats_health[key] = sample
        if not ok:
            _host_log(f"{key} 统计刷新失败，类别={sample['error_kind']}，连续失败={sample['fail_streak']}")
        return sample

    def _sample_usage(self):
        usage, err, kind = read_colab_usage(
            self.runner, self.colab_bin, colab_config=self.colab_config, colab_auth=self.colab_auth, wait=self.sleep,
            on_notice=self._note_cli_update_notice,
        )
        ok = bool(usage) and not err
        sample = self._record_stats("usage", ok, kind)
        return usage if ok else None, sample

    def _drive_summary(self, binding, root):
        with self._stats_lock:
            members = list(self._pool_members)
            targets = self._drive_targets
        if not binding and self.sharing.path.exists():
            binding = load_json_strict(self.sharing.path, {})
            if not binding or binding.get("pool_id") != self.pool_id:
                raise ValueError("供给端目录绑定不匹配")
        dr = EP.read_drive_quota(
            quiet=True, raise_errors=True, auth_provider=self.drive_auth, pool_root=root, pool_members=members,
            drive_targets=targets, binding=binding,
        )
        return self._fit_drive_summary(dr)

    def _fit_drive_summary(self, dr):
        if not isinstance(dr, dict):
            return None
        scan = dr.get("scan")
        if dr.get("total_gb") is None and not (isinstance(scan, dict) and isinstance(scan.get("pool_summary"), dict)):
            return None
        # 同一采样带回个人配额与池摘要，避免仅守护同步时缺少趋势。
        fitted = CD.fit_colab_payload_budget({"drive": dr}, owner=CLP.colab_pool_owner(self.pool_id))["drive"]
        detail = dict(fitted.get("scan") or {})
        summary = dict(detail.pop("pool_summary", {}))
        if fitted.get("total_gb") is not None:
            quota = {k: v for k, v in fitted.items() if k != "scan"}
            if detail or fitted.get("scan") is None:
                quota["scan"] = detail or None
            summary["_quota"] = quota
        return summary

    def _sample_drive(self):
        runtime = self.sharing.runtime
        binding = runtime[1] if runtime else None
        root = self.pool_root or (binding and binding["pool_root"])
        if not root or (self.drive_auth is None and not CD.has_local_drive_auth()):
            return None, True
        kind = "other"
        try:
            summary = self._drive_summary(binding, root)
        except Exception as exc:  # noqa: BLE001 — Drive 失败不阻断 CU 同步
            summary = None
            code = getattr(exc, "code", None) or getattr(exc, "kind", None)
            kind = {"login_required": "auth", "token_expired": "auth", "auth": "auth",
                    "network": "transient", "timeout": "transient", "rate_limit": "limited"}.get(code)
            kind = kind or CC.classify_error(str(exc), command="usage")
        ok = summary is not None
        self._record_stats("drive", ok, kind)
        return summary, ok

    def _refresh_usage_and_drive_cache(self, *, force=False, usage_only=False):
        """统计结果按代次交给心跳，合并退避只控制采集节拍。"""
        self._refresh_cli_version(force=False, allow_exec=not usage_only)
        if not self._stats_ready(force, usage_only):
            return self._read_cached_usage_and_drive()
        usage, sample = self._sample_usage()
        drive_sum, drive_ok = (None, True) if usage_only else self._sample_drive()
        with self._stats_lock:
            if usage:
                self._pending_usage = dict(usage)
                self._pending_usage_at = sample["last_attempt_at"]
                self._pending_usage_gen += 1
            if not usage_only:
                self._pending_drive_summary = dict(drive_sum) if drive_sum else None
                self._pending_drive_gen += 1
            if usage and drive_ok:
                self._stats_fail_streak = 0
                self._stats_next_due = 0.0
            elif not self._stats_force:
                self._stats_fail_streak += 1
                delay = DEFAULT_STATS_BACKOFF_BASE_S * (2 ** min(self._stats_fail_streak - 1, 4))
                self._stats_next_due = self.clock() + min(DEFAULT_STATS_BACKOFF_CAP_S, delay)
        return self._read_cached_usage_and_drive()

    def _read_cached_usage_and_drive_with_gen(
        self,
    ) -> tuple[dict[str, Any] | None, int, float | None, dict[str, Any] | None, int]:
        """亚毫秒读取内存统计缓存、采样时间及对应单调版本号，供心跳 CAS 清理防误删新采样（Codex R3-P2）。"""
        with self._stats_lock:
            return (
                dict(self._pending_usage) if self._pending_usage else None,
                self._pending_usage_gen,
                self._pending_usage_at,
                dict(self._pending_drive_summary) if self._pending_drive_summary else None,
                self._pending_drive_gen,
            )

    def _read_cached_usage_and_drive(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """亚毫秒读取内存统计缓存，供常规心跳无阻塞捎带（P1-N04）。"""
        u, _ug, _uat, d, _dg = self._read_cached_usage_and_drive_with_gen()
        return u, d

    def _collect_usage_and_drive(self, *, force: bool = False) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """兼容入口：force=True 同步刷新缓存，常规调用走缓存并在到期时异步唤醒统计线程。"""
        if force:
            return self._refresh_usage_and_drive_cache(force=True)
        with self._stats_lock:
            due = self._stats_due_unlocked(self.clock())
        if due:
            self._stats_wake.set()
        return self._read_cached_usage_and_drive()

    def _deliver_ack(
        self,
        op_id: str,
        ack: Mapping[str, Any],
        *,
        record_completed: bool = True,
        keep_inflight: bool = False,
    ) -> tuple[int, dict[str, Any]]:
        """先落盘 pending_acks 再向看板发送 ACK；仅 200 或 400/403 不可重试错才清理，断网/503 自动留盘补发（P1-04/P1-Q04）。"""
        clean_ack = dict(ack)
        clean_ack.pop("_done_at", None)
        op = clean_ack.get("op")
        if op == "launch_worker" and not clean_ack.get("ok"):
            clean_ack.update(CC.probe_fields(clean_ack))
        if not clean_ack.get("ok") and op in ("new", "stop", "launch_worker", "sessions"):
            kind = str(clean_ack.get("error_kind") or "other")
            cmd_name = str(op) if op in ("new", "stop", "sessions") else ""
            clean_ack["error"] = CC.failure_summary(str(clean_ack.get("error") or ""), kind, command=cmd_name)
            phase = "reconcile " if clean_ack.get("reconciled") or op == "sessions" else ""
            _host_log(f"{phase}{op} 失败 error_kind={kind}，{clean_ack['error']}")
        if str(clean_ack.get("op") or "") != "sessions":
            clean_ack.setdefault("provider_boot_id", self._boot_id)
            cur_sseq = self.state.sample_seq()
            if cur_sseq > 0:
                clean_ack.setdefault("provider_sample_seq", cur_sseq)
            eff_obs_t = max(float(self._last_observed_at or 0.0), float(self.clock() or 0.0))
            if eff_obs_t > 0.0:
                clean_ack.setdefault("provider_observed_at", round(eff_obs_t, 6))
        if op_id:
            self.state.queue_pending_ack(
                op_id, clean_ack, now=self.clock(), record_completed=record_completed, keep_inflight=keep_inflight,
            )
            if ACK.waiting_before(self.state.pending_ack_items(drive=op in sharing.OPS), op_id, clean_ack):
                return 0, {}
        code, resp = self.transport.request("POST", "/api/colab/provider/ack", clean_ack, timeout=30.0)
        if op_id and (code == 200 or code in (400, 403)):
            self._accept_ack(op_id, clean_ack, code, resp)
        elif code != 200:
            _host_log(f"ACK 投递暂未成功（op={clean_ack.get('op')} op_id={op_id} code={code}），已保留待重发")
        return code, resp

    def _accept_ack(self, op_id, ack, code, resp):
        detail = resp.get("detail") if code == 200 and ack.get("op") == "sessions" else None
        resolved = detail.get("resolved_create_ids", ()) if isinstance(detail, Mapping) else ()
        attempt = ack.get("attempt_op_id")
        self.state.clear_pending_ack(op_id, resolved=[attempt] if attempt and attempt in resolved else (), now=self.clock())

    def _flush_pending_acks(self, *, drive=False) -> int:
        return ACK.flush(self, drive)

    def _publish_next(self, job):
        """心跳锁内只启动一个后台任务，慢复制不阻塞心跳和目录撤权。"""
        from .colab_public import publish

        drive = self.sharing.client
        if not job or not drive or not self.sharing.public or (self._public_thread and self._public_thread.is_alive()):
            return

        def post(body):
            code, result = self.transport.request("POST", "/api/colab/provider/public", body, timeout=30.0)
            if 400 <= code < 500:
                raise CLP.ColabPoolError(code, "未取得发布许可")
            if code != 200 or not result.get("ok"):
                raise CD.DriveAuthError("未取得发布许可")
            return result

        def work():
            with self._background() as running:
                if running:
                    try:
                        publish(drive, post, job["resource"], job["user"])
                    except Exception:
                        _host_log("公共资源未确认发布，请查看提交状态")

        self._public_thread = threading.Thread(target=work, name="colab-public", daemon=True)
        self._public_thread.start()

    def _apply_sync_reply(self, response, sessions, sent, *, complete, generation):
        """周期心跳和启动对账共用。传输成功、会话对账和同步交换分别确认。"""
        jobs = response.get("sync_assignments")
        deferred = response.get("sync_deferred", [])
        required = (*IDENTITY, "job_id", "session_name", "vm_launch_op_id", "drive_stage")
        trusted = (complete and self.reconciled and generation == self.recovery.generation
                   and response.get("ok") is True and response.get("reconcile_accepted") is True
                   and response.get("sync_exchange_ok") is True
                   and not response.get("duplicate_sample") and not response.get("stale_sample")
                   and isinstance(deferred, list) and all(isinstance(aid, str) for aid in deferred)
                   and isinstance(jobs, list) and all(
                       isinstance(job, dict) and job.get("pool_id") == self.pool_id and job.get("mode") == "auto"
                       and all(job.get(k) is not None for k in required) for job in jobs))
        confirmed = SR.acknowledged(sent, response.get("sync_ack_indices"))
        self.auto_sync.reconcile(jobs if trusted else None, sessions, sent=confirmed, deferred=deferred)

    def _recovery_report(self):
        with self._receipt_lock:
            return dict(recovery_protocol=RECOVERY_PROTOCOL, recovery_cancel_protocol=RECOVERY_CANCEL_PROTOCOL, recovery_receipts=list(self._probe_receipts.values()))

    def _recovery_reply(self, body, response, code):
        jobs = response.pop("recovery_assignments", [])
        if (code != 200 or not response.get("reconcile_accepted") or not body["sessions_complete"]
                or type(response.get("recovery_protocol")) is not int or response["recovery_protocol"] != RECOVERY_PROTOCOL
                or not self.reconciled or response.get("stale_sample") or response.get("duplicate_sample")
                or body["recovery_gen"] != self.recovery.generation):
            return
        accepted = response.get("recovery_ack_ids", [])
        with self._receipt_lock:
            for name, item in list(self._probe_receipts.items()):
                if item["receipt_id"] in accepted:
                    del self._probe_receipts[name]
        self._schedule_assignments(jobs, response, body)

    def _schedule_assignments(self, jobs, response, body):
        for job in jobs:
            if isinstance(job, dict) and job.get("phase") == "cancel_probe" and response.get("recovery_cancel_protocol") != RECOVERY_CANCEL_PROTOCOL:
                continue
            self._schedule_recovery(job, body["recovery_gen"])

    def _schedule_recovery(self, job, generation):
        if not isinstance(job, dict) or job.get("pool_id") != self.pool_id or not all(job.get(k) for k in RECOVERY_REQUEST):
            return
        if job.get("phase") == "cancel_probe":
            if not job.get("cancel_probe_id") or "recovery_token" in job:
                return
        elif job.get("phase") not in ("probe_pending", "agent_pending"):
            return
        name = job["session_name"]
        if not self._is_owned_locally(name, job):
            return
        with self._receipt_lock:
            if name in self._recovering:
                return
            self._recovering.add(name)
        threading.Thread(target=self._recover_agent, args=(job, generation), daemon=True).start()

    def _recovery_bound(self, name, job, deadline):
        local = self.state.managed_sessions().get(name, {})
        if job["phase"] == "cancel_probe" and not HG.same_recovery(local, job):
            return False
        if (not self._is_owned_locally(name, job) or local.get("launch_op_id") != job["vm_launch_op_id"]
                or any(local.get(k) != job[k] for k in ("instance_id", "host_id", "endpoint"))
                or not self._needs_delivery_check(name, local)):
            return False
        sessions, error, _ = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                colab_auth=self.colab_auth, wait=self.sleep, deadline=deadline)
        cards = self._session_cards()
        remote = (session_index(sessions, cards) or {}).get(name, {})
        if error or remote.get("endpoint") != job["endpoint"] or remote.get("status", "").upper() not in LIVE_SESSION_STATUSES:
            return False
        if remote.get("name") == "?":
            self._remember_endpoint(name, job["endpoint"], cards)
        return True

    def _recover_agent(self, job, generation):
        name = job["session_name"]
        deadline = time.monotonic()+65
        try:
            with CC.session_guard(self.colab_config, name, deadline=deadline):
                if not self._recovery_bound(name, job, deadline) or not self._can_recover(generation):
                    return
                self.state.note_managed_session(name, dict(recovery_keep=job["attempt_id"]))
                if job["phase"] == "agent_pending":
                    job["board_url"] = job.get("board_url") or self.transport.active_url()
                result = CR.exec_recovery(CC.endpoint_runner(self.runner, job["endpoint"]), self.colab_bin, job,
                                          colab_config=self.colab_config, colab_auth=self.colab_auth, deadline=deadline)
                if job["phase"] in ("probe_pending", "cancel_probe"):
                    self._save_probe(job, result)
                elif result.get("started") is True and _valid_remote_pid(result.get("pid")) and type(result.get("starttime")) is int:
                    self.state.note_managed_session(name, dict(remote_pid=result["pid"], remote_starttime=result["starttime"]))
        except (CR.ProbeError, OSError, ValueError):
            # 不记录异常文本、请求、响应。超时由控制面退避并重新探测。
            pass
        finally:
            with self._receipt_lock:
                self._recovering.discard(name)

    def _can_recover(self, generation):
        return self.reconciled and not self.stop_ev.is_set() and not self.recovery.pending.is_set() and generation == self.recovery.generation

    def _save_probe(self, job, result):
        fields = ("agent_absent", "single_slot", "compute_state", "terminal", "gpu_clear", "result_state",
                  "guard_version", "recovery_protocol", "release_claimed")
        receipt = {key: job[key] for key in RECOVERY_REQUEST}
        if job["phase"] == "cancel_probe":
            receipt["cancel_probe_id"] = job["cancel_probe_id"]
            receipt["recovery_cancel_protocol"] = result.get("recovery_cancel_protocol", 0)
            fields += ("isolated_gen", "result_held", "sync_mode")
        if all(type(result.get(k)) is type(v) and result[k] == v for k, v in receipt.items()):
            receipt.update({key: result[key] for key in fields if type(result.get(key)) in (bool, int, str)})
        if job["phase"] == "cancel_probe" and receipt.get("compute_state") == "ended":
            self.state.note_managed_session(job["session_name"], dict(last_guard_state=result.get("guard_state")))
        receipt["receipt_id"] = secrets.token_hex(16)
        with self._receipt_lock:
            self._probe_receipts[job["session_name"]] = receipt

    def send_heartbeat(
        self, *,
        sessions: list[dict[str, Any]] | None = None, sessions_ok: bool = True, sessions_error: str | None = None,
        include_usage: bool = False, reconciling: bool = False, check_update: bool = False,
        sample_id: str | None = None, sample_seq: int | None = None, observed_at: float | None = None,
        managed_before: dict[str, dict[str, Any]] | None = None,
        sync_receipts: list[dict[str, Any]] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        # Codex R3-P2：慢统计采集（colab usage / Drive 空间扫描）绝不在 _hb_lock 临界区内执行，防止阻塞独立周期心跳保在线
        if include_usage:
            self._refresh_usage_and_drive_cache(force=True, usage_only=reconciling)
        else:
            with self._stats_lock:
                usage_due = self._stats_due_unlocked(self.clock())
            if usage_due:
                self._stats_wake.set()
        with self._hb_lock:
            check_update = check_update and self._update_idle(allow_unreconciled=True)
            eff_ok, eff_err = sessions_ok, sessions_error
            eff_sid, eff_sseq, eff_obs = sample_id, sample_seq, observed_at
            pending_before = self.state.pending_creates()
            if sessions is None:
                managed_before = self.state.managed_sessions()
                raw_s, ls_err, _kind, eff_sid, eff_sseq, eff_obs = self._sample_sessions()
                if ls_err is not None:
                    eff_ok, eff_err, sessions = False, ls_err, []
                else:
                    eff_ok = True
                    sessions = self._enrich_sessions(raw_s)
            else:
                if eff_sid is None or eff_sseq is None or eff_obs is None:
                    if managed_before is None:
                        managed_before = self.state.managed_sessions()
                    auto_sid, auto_sseq, auto_obs = self._next_sample_meta()
                    eff_sid = eff_sid or auto_sid
                    eff_sseq = auto_sseq if eff_sseq is None else eff_sseq
                    eff_obs = auto_obs if eff_obs is None else eff_obs
                sessions = self._enrich_sessions(sessions)
            usage, sent_u_gen, usage_sampled_at, drive_sum, sent_d_gen = self._read_cached_usage_and_drive_with_gen()
            ambiguous = self._local_ambiguous(sessions)
            if eff_ok and not ambiguous:
                self._add_observed_births(sessions, eff_sseq, eff_obs)
            # 采样中途才退出 CLI 的申请仍按在途上报，这份快照不能证明它未开卡。
            inflight = {oid for oid, _ in self.state.inflight_items()}
            pending_now = self.state.pending_creates()
            inflight.update(pending_now.keys() - pending_before.keys())
            body: dict[str, Any] = {
                "version": HOST_VERSION, "os": f"{PYPLAT.system().lower()}/{PYPLAT.machine().lower()}",
                "host_label": socket.gethostname()[:60], "boot_id": self._boot_id,
                "reconciled": self.reconciled or reconciling,
                "guard_version": 1, "recovery_gen": self.recovery.generation,
                "guard_events": self.state.guard_events(), **self._recovery_report(),
                "sessions_complete": bool(eff_ok and not ambiguous), "control_gen": self.state.control_gen(),
                **self.sharing.report, **sharing.HOST_PROTOCOLS, "isolation_protocol": 1,
                "public_binding": self.sharing.public,
                "owner_folder_id": self.sharing.runtime[1]["owner_id"] if self.sharing.runtime else None,
                "prepare_cancel_protocol": PREPARE_CANCEL_PROTOCOL, "cancel_errors": self.auto_sync.cancel_errors(),
                "sync_receipts": self.auto_sync.receipts() if sync_receipts is None else sync_receipts,
                "drive_available": bool(self.drive_auth is not None or self.sharing.runtime is not None or CD.has_local_drive_auth()),
                "inflight_ops": sorted(inflight), "pending_create_ids": list(pending_now),
                "sessions_ok": eff_ok, "sessions_ambiguous": ambiguous,
                "unnamed_session_count": unnamed_session_count(sessions, self._session_cards()),
                "sample_id": eff_sid, "sample_seq": eff_sseq, "observed_at": eff_obs,
                "sessions": sessions,
            }
            with self._stats_lock:
                if self._stats_health:
                    body["stats_health"] = dict(self._stats_health)
            body["missing_sessions"] = self.state.missing_sessions(
                managed_before or {}, sessions, body["control_gen"], eff_sid) if body["sessions_complete"] else {}
            if self._provider_epoch is not None:
                body["provider_epoch"] = self._provider_epoch
            if self.sharing.runtime and (not self._targets_at or self.clock() - self._targets_at >= self.usage_sync_s):
                body["want_drive_targets"] = True
            if eff_err:
                body["sessions_error"] = str(eff_err)[:240]
            if usage:
                body["usage"] = usage
                if usage_sampled_at is not None:
                    body["usage_sampled_at"] = usage_sampled_at
            if drive_sum:
                if "_quota" in drive_sum:
                    body["drive"] = drive_sum["_quota"]
                summary = {k: v for k, v in drive_sum.items() if k != "_quota"}
                if summary:
                    body["drive_summary"] = summary
            cli_info = self._cli_version_snapshot()
            if cli_info:
                body["colab_cli"] = cli_info
            try:
                code, resp = self.transport.request("POST", "/api/colab/provider/heartbeat", body, timeout=30.0)
            except (OSError, ValueError):
                self.auto_sync.reconcile(None, [])
                raise
            if not isinstance(resp, dict):
                resp = {}
            if code == 200:
                epoch = resp.get("provider_epoch")
                if self._provider_epoch is not None and epoch is not None and epoch != self._provider_epoch:
                    resp = {"stale_sample": True, "reconcile_accepted": False}
                if not (resp.get("duplicate_sample") or resp.get("stale_sample")):
                    if resp.get("ok") and type(epoch) is int:
                        self._provider_epoch = epoch
                    if (resp.get("ok") and eff_ok and "web_bindings" in resp
                            and body["recovery_gen"] == self.recovery.generation):
                        recovered = resp["web_bindings"]
                        if not resp.get("reconcile_accepted"):
                            recovered = {**self.state.adoption_bindings(), **recovered}
                        self.state.adoption_bindings(recovered)
                        with self._sample_lock:
                            if eff_sseq == self.state.sample_seq():
                                self._observe_sessions(sessions)
                    if (resp.get("ok") and body["sessions_complete"] and resp.get("reconcile_accepted")
                            and body["recovery_gen"] == self.recovery.generation):
                        if resolved := resp.get("resolved_create_ids"):
                            self.state.clear_pending_ack(resolved=pending_now.keys() & resolved, now=self.clock())
                        if managed_before:
                            self.state.prune_managed_sessions(managed_before, body, resp.get("confirmed_gone"))
                        if resp.get("guard_bindings"):
                            self._restore_guard_bindings(resp["guard_bindings"], sessions)
                    self._publish_next(resp.get("public_assignment"))
                self.state.guard_events(accepted=resp.get("accepted_guard_event_ids") or ())
                # P2-1 + Codex R3-P2：仅在服务端显式返回 True 且缓存版本仍匹配本次发送快照时才清除，防误删并发新采样
                u_ok = resp.get("usage_saved") is True
                d_ok = resp.get("drive_saved") is True
                with self._stats_lock:
                    if usage and u_ok:
                        if self._pending_usage_gen == sent_u_gen:
                            self._pending_usage = None
                            self._pending_usage_at = None
                        self._last_usage_sync = self.clock()
                    elif include_usage and not usage and not resp.get("duplicate_sample") and not resp.get("stale_sample"):
                        self._last_usage_sync = self.clock()
                    if drive_sum and d_ok:
                        if self._pending_drive_gen == sent_d_gen:
                            self._pending_drive_summary = None
                    if isinstance(resp.get("drive_targets"), dict):
                        self._drive_targets = resp["drive_targets"]
                        self._targets_at = self.clock()
                    if isinstance(resp.get("pool_members"), list):
                        self._pool_members = [str(m) for m in resp["pool_members"] if m]
            self._recovery_reply(body, resp, code)
            if not reconciling:
                self._apply_sync_reply(resp, sessions, body["sync_receipts"], complete=code == 200 and body["sessions_complete"],
                                       generation=body["recovery_gen"])
                self._update_after_heartbeat(code, resp, body["sessions_complete"], check_update)
        return code, resp

    def _cleanup_kernels(self, wait=0):
        if self.runner is CC.transport:
            CC.cleanup_due(self.colab_bin, self.colab_config, self.colab_auth, wait=wait)

    def reconcile_on_startup(self, *, check_update: bool = False) -> dict[str, Any]:
        """进程启动/重启后先冲刷未送达 ACK，再只读核对 `colab sessions`（采样时刻即刻固化，执行过停卡等变更则强制重采新快照，P0-V03/P1-V10）。"""
        self.reconciled = False
        check_update = check_update and self._update_idle(allow_unreconciled=True)
        self.auto_sync.reconcile(None, [])
        self._cleanup_kernels()
        generation, reason = self.recovery.begin_reconcile()
        self._flush_pending_acks()
        managed_before = self.state.managed_sessions()
        sessions, ls_err, ls_kind, init_sid, init_sseq, init_obs = self._sample_sessions()
        if ls_err is not None:
            _host_log(f"reconcile 供给端对账失败（{reason}）error_kind={ls_kind}，{CC.failure_summary(ls_err, ls_kind)}")
            self.send_heartbeat(sessions=[], sessions_ok=False, sessions_error=ls_err, check_update=check_update,
                                sample_id=init_sid, sample_seq=init_sseq, observed_at=init_obs)
            return {"ok": False, "error": ls_err, "error_kind": ls_kind, "reconciled_ops": []}
        cards = self._session_cards()
        by_name = session_index(sessions, cards) or {}
        has_amb = self._local_ambiguous(sessions)
        reconciled_ops: list[dict[str, Any]] = []
        mutated_sessions = False
        for op_id, rec in self.state.inflight_items():
            op = str(rec.get("op") or "")
            if ACK.blocked(self.state.pending_ack_items(), rec):
                continue
            sname = str(rec.get("session_name") or "")
            if has_amb and not (op == "new" and not _has_ambiguous_sessions(sessions)):
                # 有未决匿名端点时只能探测已绑定的原进程，不能据此停卡或证明消失。
                if op != "launch_worker" or not rec.get("endpoint") or by_name.get(sname, {}).get("endpoint") != rec["endpoint"]:
                    continue
            if op == "new":
                ack_body = dict(self._new_result(op_id, sname, by_name.get(sname)), reconciled=True)
                self._deliver_ack(op_id, ack_body)
                reconciled_ops.append(ack_body)
            elif op == "launch_worker":
                # 重启与同编号重投共用只读复核，同批较早的停卡可能已撤销收编。
                current = self.state.get_inflight(op_id)
                if not current:
                    continue
                if not self._launch_probe_due(current):
                    continue
                ack_body = self._run_launch_probe(op_id, current, sessions=sessions)
                reconciled_ops.append(ack_body)
            elif op == "stop":
                if (sname not in by_name and sname not in managed_before
                        and not any(rec.get("endpoint") and row.get("endpoint") == rec["endpoint"] for row in sessions)):
                    # 已清理本地身份、只差补发停卡回执。
                    ack_body = dict(op_id=op_id, op="stop", reconciled=True, ok=True, confirmed=True,
                                    session_name=sname, host_id=rec.get("host_id"), instance_id=rec.get("instance_id"))
                elif sname in by_name and not self._is_owned_locally(sname, rec):
                    ack_body = {
                        "op_id": op_id, "op": "stop", "ok": False, "confirmed": False, "reconciled": True,
                        "session_name": sname, "error_kind": "forbidden", "error": "拒绝停止非托管且未收编的个人手工会话",
                    }
                elif sname not in by_name or stop_kind(rec) != "manual":
                    # 重启前可能还未执行停卡。单次缺失和旧自动决定都须由看板重新核对。
                    ack_body = dict(op_id=op_id, op="stop", reconciled=True, ok=False, confirmed=False,
                                    session_name=sname, host_id=rec.get("host_id"), instance_id=rec.get("instance_id"),
                                    error_kind="stop_revalidate")
                else:
                    res = self._verified_stop(sname, rec)
                    mutated_sessions = True
                    if res.get("confirmed"):
                        self.state.drop_managed_session(sname)
                    ack_body = {
                        "op_id": op_id, "op": "stop", "reconciled": True,
                        "host_id": rec.get("host_id"), "instance_id": rec.get("instance_id"), **res,
                    }
                if ack_body.get("status") != "probe_error":
                    self._deliver_ack(op_id, ack_body, record_completed=True)
                reconciled_ops.append(ack_body)

        hb_sessions = sessions
        hb_ok = True
        hb_err: str | None = None
        hb_sid, hb_sseq, hb_obs = init_sid, init_sseq, init_obs
        if mutated_sessions:
            # 清单 3（P1-V10）：对账期间若执行过停卡等变更，必须重新采样最新会话快照，绝不将停卡前旧快照发给服务端复活已停会话
            fresh_s, fresh_err, _fresh_kind, hb_sid, hb_sseq, hb_obs = self._sample_sessions()
            if fresh_err is None:
                hb_sessions = sessions = fresh_s
            else:
                hb_sessions, hb_ok, hb_err = [], False, fresh_err
                _host_log(f"reconcile 停卡后复核失败 error_kind={_fresh_kind}，{fresh_err}")
        sent = self.auto_sync.receipts()
        code, response = self.send_heartbeat(
            sessions=hb_sessions, reconciling=True, sync_receipts=sent, managed_before=managed_before,
            sessions_ok=hb_ok, sessions_error=hb_err, include_usage=True,
            sample_id=hb_sid, sample_seq=hb_sseq, observed_at=hb_obs,
        )
        blocked = []
        if code != 200 or not response.get("ok"):
            blocked.append(f"心跳失败 code={code}")
        elif response.get("duplicate_sample"):
            blocked.append("重复采样")
        elif response.get("stale_sample"):
            blocked.append("迟到采样")
        elif not response.get("reconcile_accepted", True):
            blocked.append("看板未接受快照")
        complete = hb_ok and not self._local_ambiguous(hb_sessions)
        if not complete:
            blocked.append("会话列表不完整")
        if ACK.pool_barrier(pending := self.state.pending_ack_items()):
            blocked.append(f"待补发回执={len(pending)}")
        if generation != self.recovery.generation or self.recovery.pending.is_set():
            blocked.append(f"恢复代次变化 {generation}→{self.recovery.generation}")
        self.reconciled = not blocked
        outcome = "未完成，" + "，".join(blocked) if blocked else "完成"
        _host_log(f"reconcile 供给端对账{outcome}（{reason} sessions={len(hb_sessions)} unnamed={unnamed_session_count(hb_sessions, self._session_cards())} "
                  f"reconciled_ops={len(reconciled_ops)}）")
        if self.reconciled:
            self._apply_sync_reply(response, hb_sessions, sent, complete=True, generation=generation)
        self._update_after_heartbeat(code, response, complete, check_update)
        return {"ok": self.reconciled, "sessions": sessions, "reconciled_ops": reconciled_ops}

    def _new_result(self, op_id, name, found):
        local = self.state.managed_sessions().get(name) or {}
        base = dict(op_id=op_id, op="new", session_name=name)
        if (found and local.get("origin_op_id") == op_id and valid_endpoint(local.get("endpoint"))
                and local["endpoint"] == found.get("endpoint")):
            return dict(base, ok=True, endpoint=found["endpoint"], accel=found["accel"], high_mem=found["high_mem"])
        return dict(base, ok=False, error_kind="unverified")

    def _check_unavailable(self, op_id, intent, before):
        """代理返回 503 时只查一次。沿用申请前的端点基线，不能把匿名卡或旧端点当成开卡凭证。"""
        # 未决回执以 CLI 退出时为基线，随后快查的样本必须严格晚于该基线。
        baseline = dict(provider_sample_seq=self.state.sample_seq(), provider_observed_at=self.clock())
        rows, err, _ = list_colab_sessions(
            self.runner, self.colab_bin, colab_config=self.colab_config, colab_auth=self.colab_auth,
            timeout=NEW_CHECK_TIMEOUT_S, deadline=time.monotonic() + NEW_CHECK_TIMEOUT_S, retry=False,
        )
        if err:
            return None
        name = intent["session_name"]
        cards = self._session_cards()
        matches = session_index(rows, cards)
        found = (matches or {}).get(name)
        if matches is not None:
            self._observe_sessions(rows)
        if found and found["name"] == name and name not in cards:
            self.state.bind_created(op_id, intent, found, before=before)
        elif not any(row["name"] == name for row in rows) and not any(conflicting_anonymous_sessions(
                rows, cards, target_accel=intent["accel"], baseline_endpoints=before)):
            return None
        # 无法确权的实例也立即回传，让看板保留原申请占位，禁止再开第二张。
        result = self._new_result(op_id, name, found)
        if not result["ok"]:
            result.update(baseline)
        return dict(result, _sample=(rows, *self._next_sample_meta()))

    def _failed_new(self, op_id, intent, before, combined, assign_ms):
        kind = CC.classify_error(combined, command="new")
        if kind == "unavailable":
            recovered = self._check_unavailable(op_id, intent, before)
            if recovered:
                return recovered
        code_map = {"session_cap": 412, "capacity": 412, "limited": 429, "ineligible": 400, "unavailable": 503}
        return {
            "op_id": op_id, "op": "new", "ok": False, "session_name": intent["session_name"],
            "error": CC.failure_summary(combined, kind, command="new"), "error_kind": kind,
            **({"assign_ms": assign_ms} if kind == "unavailable" else {}),
            **({"http_code": code_map[kind]} if kind in code_map else {}),
        }

    def _exec_new(self, op_id: str, payload: Mapping[str, Any], control_gen: int | None) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        accel = str(payload.get("accel") or "T4").strip()
        high_mem = bool(payload.get("high_mem"))
        if accel.upper() not in GPU_ACCELS | TPU_ACCELS | {"CPU"}:
            return dict(op_id=op_id, op="new", ok=False, session_name=sname, error_kind="config")
        if self._live_names and "?" in self._live_names:
            return dict(op_id=op_id, op="new", ok=False, session_name=sname, error_kind="preflight")
        if self._live_names is not None and sname in self._live_names:
            return {"op_id": op_id, "op": "new", "ok": False, "error_kind": "forbidden", "error": "已有同名会话，取消申请"}
        if not sname or not CLP.is_managed_session_name(sname, owner=CLP.colab_pool_owner(self.pool_id)):
            return {"op_id": op_id, "op": "new", "ok": False, "error_kind": "forbidden", "error": "新建托管会话名必须带 labmon-pool- 前缀"}
        now = self.clock()
        intent = dict(op="new", session_name=sname, accel=accel, high_mem=high_mem,
                      started_at=round(now, 3), control_gen=control_gen)
        self.state.mark_inflight(op_id, intent)
        _host_log(f"执行抢卡 new：op_id={op_id} accel={accel} high_mem={high_mem}")
        argv = build_colab_new_argv(self.colab_bin, sname, accel=accel, high_mem=high_mem,
                                    colab_config=self.colab_config, colab_auth=self.colab_auth)
        with self._sample_lock:
            before = self._seen_complete_endpoints
        new_env = {"COLAB_CLI_REQUEST_TIMEOUT": os.environ.get("COLAB_CLI_REQUEST_TIMEOUT", DEFAULT_NEW_REQUEST_TIMEOUT_S)}
        started = self.mono_ns()
        try:
            rc, out, err = CC.colab(self.runner, argv, DEFAULT_NEW_TIMEOUT_S, wait=self.sleep, idempotent=False, env=new_env)
        except (FileNotFoundError, PermissionError):
            return dict(op_id=op_id, op="new", ok=False, session_name=sname, error_kind="config")
        except subprocess.TimeoutExpired as exc:
            to_s = f": timed out after {exc.timeout} seconds" if exc.timeout is not None else ""
            rc, out, err = 1, "", f"TimeoutExpired{to_s}"
        except (OSError, subprocess.SubprocessError) as exc:
            rc, out, err = 1, "", str(exc)
        assign_ms = max(0, self.mono_ns() - started) // 1_000_000
        if rc == 0:
            self.state.mark_inflight(op_id, dict(intent, cli_succeeded=True))
        combined = "\n".join(x for x in (out, err) if x)
        cur_v, lat_v = CC.extract_update_notice(combined)
        if cur_v or lat_v:
            self._note_cli_update_notice(cur_v, lat_v)
        if rc != 0:
            return self._failed_new(op_id, intent, before, combined, assign_ms)
        sessions, ls_err, _k, sid, sseq, obs_at = self._sample_sessions()
        if ls_err or _has_ambiguous_sessions(sessions):
            return self._new_result(op_id, sname, None)
        found = next((s for s in sessions if s["name"] == sname), None)
        res = self._new_result(op_id, sname, found)
        if not res["ok"]:
            return res
        # 有未命名会话时先送明确回执，再用原采样上报，避免本次操作被当作未决。
        if unnamed_session_count(sessions, self._session_cards()):
            return dict(res, _sample=(sessions, sid, sseq, obs_at))
        # 分配成功后立即快发会话态心跳，并异步唤醒统计线程刷新 usage 与 Drive 配额（避免阻塞主轮询线程）
        self._request_stats_refresh()
        self.send_heartbeat(
            sessions=sessions if ls_err is None else [],
            sessions_ok=(ls_err is None),
            sessions_error=ls_err,
            include_usage=False,
            sample_id=sid,
            sample_seq=sseq,
            observed_at=obs_at,
        )
        return res

    def _exec_launch_worker(self, op_id, payload):
        name = str(payload.get("session_name") or "")
        deadline = time.monotonic() + float(payload.get("launch_budget_s", CC.READ_DEADLINE_S + CLN.SPAWN_TIMEOUT_S + 5))
        with CC.session_guard(self.colab_config, name, deadline=deadline, required=False) as acquired:
            if not acquired:
                return None
            if not self._is_owned_locally(name, payload, cold=True):
                return dict(op_id=op_id, op="launch_worker", ok=False, error_kind="forbidden", session_name=name,
                            probe_stage="ownership", probe_cause="identity_conflict", exec_state="not_sent")
            local = self.state.managed_sessions().get(name, {})
            if payload.get("guard_version") or local.get("adopted") or payload.get("adopted") or payload.get("endpoint"):
                sessions, err, _ = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                       colab_auth=self.colab_auth, wait=self.sleep,
                                                       deadline=min(deadline, time.monotonic() + CC.READ_DEADLINE_S))
                cards = self._session_cards()
                cards.setdefault(name, payload)
                remote = (session_index(sessions, cards) or {}).get(name, {})
                endpoint = local.get("endpoint") or payload.get("endpoint")
                if err or not endpoint or remote.get("endpoint") != endpoint:
                    return None
                if remote.get("name") == "?":
                    self._remember_endpoint(name, endpoint, cards)
                # 只有同端点实测档位和池卡一致，才交给看门狗作为恢复依据。
                accel = remote.get("accel")
                payload = dict(payload, endpoint=endpoint, guard_accel=accel if accel == payload.get("accel") else None)
            return self._launch_verified(op_id, payload, deadline=deadline)

    def _launch_verified(self, op_id: str, payload: Mapping[str, Any], *, deadline: float) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        hid = str(payload.get("host_id") or "").strip()
        iid = str(payload.get("instance_id") or "").strip()
        proj = str(payload.get("project") or "").strip()
        agent_token = str(payload.get("agent_token") or "").strip()
        board_url = str(payload.get("board_url") or self.transport.active_url() or "").strip()
        if not (hid and proj and agent_token and board_url):
            return {
                "op_id": op_id, "op": "launch_worker", "ok": False, "session_name": sname,
                "error_kind": "config", "error": "缺少启动统一 Agent 所需的 project/host_id/agent_token/board_url",
            }
        default_root = f"/tmp/labmon/{hid}/{iid}" if iid else f"/tmp/labmon/{hid}"
        data_root = str(payload.get("data_root") or default_root).strip()
        worker_home = str(payload.get("worker_home") or f"{data_root}/labmon").strip()
        root_dir = str(payload.get("root") or f"{data_root}/work").strip()
        jobs_name = str(payload.get("jobs_name") or "jobs.txt").strip().lstrip("/")
        jobs_file = str(payload.get("jobs_file") or payload.get("jobs") or f"{root_dir}/{jobs_name}").strip()
        par = int(payload.get("par") or 1)

        env: dict[str, str] = {
            "LABMON_AGENT_TOKEN": agent_token,
            "LABMON_URL": board_url,
            "LABMON_MANAGED_RELEASE": "1",
        }
        work_dir = str(payload.get("work_dir") or root_dir).strip()
        out_dir = str(payload.get("out_dir") or f"{work_dir}/out").strip()
        ckpt_dir = str(payload.get("ckpt_dir") or f"{work_dir}/checkpoints").strip()
        if payload.get("pool_id"):
            from .colab_pool import drive_plan
            env["PIP_CACHE_DIR"] = drive_plan.PIP_CACHE
            if payload.get("public_key"):
                env["LABMON_PREPARED_PUBLIC"] = payload["public_key"]
            env["LABMON_COLAB_POOL"] = str(payload["pool_id"])
            env["LABMON_HIGH_MEM"] = "1" if payload.get("high_mem") else "0"
            if payload.get("submitted_by"):
                env["LABMON_WORKSPACE_OWNER"] = str(payload["submitted_by"])
            env["LABMON_WORK_DIR"] = work_dir
            env["LABMON_OUT_DIR"] = out_dir
            env["LABMON_CKPT_DIR"] = ckpt_dir
        if payload.get("lease_id"):
            env["LABMON_LEASE_ID"] = str(payload["lease_id"])
        if payload.get("attempt_id"):
            env["LABMON_ATTEMPT_ID"] = str(payload["attempt_id"])

        argv_remote = [
            "ephemeral",
            "--project", proj,
            "--host-id", hid,
            "--worker-dir", data_root,
            "--worker-home", worker_home,
            "--root", root_dir,
            "--jobs", jobs_file,
            "--par", str(max(1, par)),
            "--keep-vm",
        ]
        if payload.get("pool_id"):
            argv_remote.extend(["--colab-pool", str(payload["pool_id"])])
            argv_remote.extend(["--work-dir", work_dir, "--out-dir", out_dir])
            if payload.get("lease_dir"):
                argv_remote.extend(["--lease-dir", str(payload["lease_dir"])])
            if payload.get("require_drive_sync"):
                argv_remote.append("--require-drive-sync")
        if payload.get("high_mem"):
            argv_remote.append("--high-mem")
        if self.idle_release_s is not None and payload.get("idle_release_s") is None:
            payload = dict(payload, idle_release_s=self.idle_release_s)
        if payload.get("idle_release_s") is not None:
            argv_remote.extend(["--idle-release-s", str(payload["idle_release_s"])])
        if payload.get("lease_id"):
            argv_remote.extend(["--lease-id", str(payload["lease_id"])])
        if payload.get("attempt_id"):
            argv_remote.extend(["--attempt-id", str(payload["attempt_id"])])
        if isinstance(payload.get("lease_gen"), int) and int(payload["lease_gen"]) > 0:
            argv_remote.extend(["--lease-gen", str(int(payload["lease_gen"]))])
        if isinstance(payload.get("task_deadline_s"), (int, float)) and float(payload["task_deadline_s"]) > 0.0:
            argv_remote.extend(["--task-deadline-s", str(float(payload["task_deadline_s"]))])
        if payload.get("is_cpu_only"):
            argv_remote.append("--is-cpu-only")
        if iid:
            argv_remote.extend(["--instance-id", iid])
        if payload.get("accel"):
            argv_remote.extend(["--accel", str(payload["accel"])])

        seed_files: dict[str, str] = {}
        line = str(payload.get("line") or "").strip()
        if line:
            tm_eff = payload.get("timeout_min")
            if isinstance(tm_eff, (int, float)) and not isinstance(tm_eff, bool) and float(tm_eff) > 0.0:
                from .worker import pure as WP
                line = WP.inject_tail_hint(line, "timeout_min", f"{float(tm_eff):g}")
            seed_files[jobs_file] = line + "\n"
            if payload.get("pool_id") and payload.get("lease_dir"):
                seed_files[re.sub(r"\.txt$", ".env", jobs_file)] = drive_plan.queue_env(work_dir)

        # 安全守卫：绝不让短寿命令牌进入 argv / seed_files / log 等非 env 参数
        public_blob = "\n".join([*argv_remote, *seed_files.keys(), *seed_files.values(), str(payload.get("cwd") or "/content")])
        if agent_token in public_blob:
            return {
                "op_id": op_id, "op": "launch_worker", "ok": False, "session_name": sname,
                "error_kind": "forbidden", "error": "检测到 agent_token 残留在非 env 参数中，已拒绝启动",
            }

        log_path = f"{LE.LAUNCH_DIR}/{hid or sname}-{iid}.log" if iid else f"{LE.LAUNCH_DIR}/{hid or sname}.log"
        remote_args: dict[str, Any] = {
            "argv": argv_remote,
            "env": env,
            "cwd": str(payload.get("cwd") or "/content"),
            "log": log_path,
            "zipapp_path": f"{LE.LAUNCH_DIR}/labmon_colab.pyz",
            "zipapp_b64": base64.b64encode(W.worker_zipapp_bytes()).decode("ascii"),
        }
        if payload.get("guard_version") == 1:
            binding = dict(payload, worker_home=worker_home, ckpt_dir=ckpt_dir, accel=payload.get("guard_accel"))
            remote_args["guard"] = CR.guard_payload(binding, op_id)
        if seed_files:
            remote_args["seed_files"] = seed_files
        # 首次收编先随本次启动落盘，回执丢失时可核验归属，明确失败则随在途记录清除。
        adopted = _has_adoption(self.state.managed_sessions().get(sname, {}), payload)
        self.state.mark_inflight(op_id, {
            "op": "launch_worker", "session_name": sname, "host_id": hid, "instance_id": iid, "pool_id": self.pool_id,
            "log": log_path, "started_at": round(self.clock(), 3), "adopted": adopted,
            "control_gen": payload.get("control_gen"),
            "launch_retry": payload.get("launch_retry", 0),
            "launch_probe_seq": payload.get("launch_probe_seq", 0),
            "launch_probe_until": self.clock() + (deadline - time.monotonic()) + LAUNCH_PROBE_GRACE_S,
            **({"prev_instance_id": payload["prev_instance_id"]} if payload.get("prev_instance_id") and web_binding(sname, payload) else {}),
            **{k: payload.get(k) for k in ("lease_gen", "attempt_id", "lease_id", "guard_version", "endpoint", "attach_by", "sync_mode")},
        })
        _host_log(f"启动远端统一 Agent：op_id={op_id}")
        try:
            started = CR.exec_remote(
                _session_runner(self, sname, payload), self.colab_bin, "launch_detached", remote_args,
                colab_config=self.colab_config, colab_auth=self.colab_auth, server=sname, timeout=CLN.SPAWN_TIMEOUT_S, wait=self.sleep,
                deadline=min(deadline, time.monotonic() + CLN.SPAWN_TIMEOUT_S + 5),
            )
        except CR.ProbeError as exc:
            return {"op_id": op_id, "op": "launch_worker", "ok": False, "session_name": sname, "host_id": hid,
                    "instance_id": iid, "status": "probe_error", "retryable": exc.before_exec,
                    "env_removed": exc.env_removed and not exc.before_exec,
                    **exc.diagnostics("execute"), "probe_wait_s": _probe_wait(exc, self.clock()),
                    "error": CC.failure_summary(str(exc), "probe_error"), "error_kind": "probe_error"}
        if payload.get("guard_version") and not (started.get("guard_version") == 1 and started.get("guard_pid")):
            started["error"] = "远端看门狗未就绪"
        if started.get("error"):
            detail = str(started["error"])
            kind = CC.classify_error(detail, command="exec")
            return {"op_id": op_id, "op": "launch_worker", "ok": False, "session_name": sname, "host_id": hid, "instance_id": iid,
                    "probe_stage": "execute", "probe_cause": "execution_error", "exec_state": "reply_received",
                    "error": CC.failure_summary(detail, kind), "error_kind": kind}
        valid_pid = _valid_remote_pid(started.get("pid"))
        pid = valid_pid or 0
        self.state.note_managed_session(sname, {
            "managed": CLP.is_managed_session_name(sname, owner=CLP.colab_pool_owner(self.pool_id)),
            **{k: payload.get(k) for k in ("lease_gen", "lease_id", "endpoint", "attach_by", "project", "submitted_by", "sync_mode")},
            **{k: started.get(k) for k in ("guard_version", "guard_pid", "guard_starttime")},
            "adopted": adopted,
            "host_id": hid or None,
            "instance_id": iid or None,
            "launch_op_id": op_id,
            "attempt_id": str(payload.get("attempt_id") or "") or None,
            "remote_pid": valid_pid,
            "remote_starttime": started.get("starttime"),
            "log": log_path,
            "last_keepalive_at": round(self.clock(), 3),
        })
        return {"op_id": op_id, "op": "launch_worker", "ok": True, "online": False, "session_name": sname, "host_id": hid, "instance_id": iid, "pid": pid}

    def _vm_status(self, name, local, *, claim=False, limit=False, deadline=None, **control):
        args = {k: local.get(k) for k in ("instance_id", "attempt_id", "lease_id", "lease_gen")}
        if not local.get("launch_op_id") or not local.get("instance_id"):
            raise CR.ProbeError("缺少实例或启动编号", "stop_missing")
        args.update(vm_launch_op_id=local["launch_op_id"], **control)
        if claim or limit:
            args.update(claim=claim, limit=limit)
        if deadline is not None:
            deadline = min(deadline, time.monotonic() + CLN.CHECK_TIMEOUT_S)
        reply = CR.exec_remote(_session_runner(self, name, local), self.colab_bin, "guard_status", args, colab_config=self.colab_config,
                               colab_auth=self.colab_auth, server=name, timeout=CLN.CHECK_TIMEOUT_S, wait=self.sleep, deadline=deadline)
        if not isinstance(reply, dict):
            raise CR.ProbeError("实例回包无效", "guard_reply_invalid")
        if reply.get("error_kind") in ("stop_changed", "stop_identity", "guard_request_invalid", "guard_state_unknown"):
            raise CR.ProbeError("实例控制核验未通过", reply["error_kind"])
        if (reply.get("instance_id") != local.get("instance_id") or not reply.get("instance_id")
                or reply.get("vm_launch_op_id") != local.get("launch_op_id")):
            raise CR.ProbeError("实例或启动身份不匹配", "stop_identity")
        if control.get("probe_launch") and reply.get("guard_missing") is True and not reply.get("error"):
            return reply
        if reply.get("guard_version") != 1:
            raise CR.ProbeError("远端看门狗版本未确认", "stop_guard_version")
        return reply

    def _needs_delivery_check(self, name, local):
        # 热复用后物理会话可能仍记录上一代模式，由 _rescue_slot 按 VM 当前槽位判断。
        if self.auto_sync.blocks_delivery_check(name):
            return False
        # 停卡针对物理启动，重置代次可能领先于本机最后一次采样。
        return not any(rec.get("op") == "stop" and rec.get("session_name") == name
                       and (not rec.get("instance_id") or rec["instance_id"] == local.get("instance_id"))
                       and (not rec.get("vm_launch_op_id") or rec["vm_launch_op_id"] == local.get("launch_op_id"))
                       for _, rec in self.state.inflight_items())

    @staticmethod
    def _delivery_identity(local):
        return tuple(local.get(k) for k in (*IDENTITY, "launch_op_id", "origin_op_id", "endpoint", "sync_mode"))

    @staticmethod
    def _delivery_updates(current, status):
        updates = {k: status[k] for k in ("attempt_id", "lease_gen", "lease_id") if k in status}
        if status.get("recovery_keep") and _valid_remote_pid(status.get("agent_pid")) and type(status.get("agent_starttime")) is int:
            updates.update(remote_pid=status["agent_pid"], remote_starttime=status["agent_starttime"])
        if current.get("recovery_keep") and status.get("attempt_id") and status["attempt_id"] != current["recovery_keep"] and not status.get("recovery_keep"):
            updates["recovery_keep"] = False
        return updates

    def _check_delivery(self, name, local, *, mono: Callable[[], float] = time.monotonic):
        if not self._needs_delivery_check(name, local):
            return
        ident = self._delivery_identity(local)
        now_m = mono()
        with self._delivery_lock:
            prev = self._delivery_check_state.get(name)
            if prev and prev[0] == ident and now_m < prev[2]:
                return
        with CC.session_guard(self.colab_config, name, deadline=mono() + 10):
            current = self.state.managed_sessions().get(name)
            if (not current or any(current.get(k) != local.get(k) for k in (*IDENTITY, "launch_op_id", "origin_op_id", "endpoint"))
                    or not self._needs_delivery_check(name, current)):
                return
            cur_ident = self._delivery_identity(current)
            try:
                status = self._vm_status(name, current)
            except CR.ProbeError:
                now_f = mono()
                with self._delivery_lock:
                    prev = self._delivery_check_state.get(name)
                    fails = (prev[1] + 1) if (prev and prev[0] == cur_ident) else 1
                    delay = DELIVERY_PROBE_BACKOFF_S[min(fails, len(DELIVERY_PROBE_BACKOFF_S)) - 1]
                    self._delivery_check_state[name] = (cur_ident, fails, now_f + delay)
                raise
            if status.get("release_claimed"):
                with self._delivery_lock:
                    self._delivery_check_state.pop(name, None)
                return
            updates = self._delivery_updates(current, status)
            slots = status.get("slots") or [status]
            all_non_rescue = all(s.get("sync_mode") in ("auto", "off") for s in slots)
            with self._delivery_lock:
                if all_non_rescue:
                    saved_ident = self._delivery_identity({**current, **updates})
                    self._delivery_check_state[name] = (saved_ident, 0, mono() + AUTO_DELIVERY_SKIP_S)
                else:
                    self._delivery_check_state.pop(name, None)
            self.state.note_managed_session(name, dict(updates, last_guard_state=status.get("guard_state")))
            for slot in slots:
                if self.auto_sync.has_slot(name, slot.get("attempt_id")):
                    continue
                try:
                    self._rescue_slot(name, local, slot)
                except (OSError, CR.ProbeError, CD.DriveAuthError, CD.CDS.DriveSyncError):
                    if not status.get("slots"):
                        raise

    def _rescue_slot(self, name, local, status):
        if status.get("sync_mode") in ("auto", "off") or status.get("guard_state") != "rescuing" or not self.reconciled:
            return
        with self._stats_lock:
            members = tuple(self._pool_members)
        data = CD.pending_push(self.colab_config, name, status, self.pool_root, members)
        current = {**local, **status}
        if not data:
            self._vm_status(name, current, missing_target=True)
            return
        provider = self.drive_auth or CD.DriveAuthProvider(clock=self.clock, sleep=self.sleep)
        if not self._vm_status(name, current, takeover=True).get("accepted"):
            return
        CD.sync_remote_push_out(**data, auth_provider=provider, colab_config=self.colab_config,
                                colab_auth=self.colab_auth, colab_bin=self.colab_bin, server=name, runner=_session_runner(self, name, local), timeout=90)

    def _stop_identity(self, name, local, payload, endpoint):
        """物理启动编号在复用期间不变。启动回执丢失时，托管表可能只剩开卡凭证。"""
        iid = local.get("instance_id") or payload.get("instance_id")
        op = local.get("launch_op_id") or payload.get("vm_launch_op_id")
        pending = [(key, rec) for key, rec in self.state.inflight_items()
                   if rec.get("op") == "launch_worker" and rec.get("session_name") == name
                   and (not iid or rec.get("instance_id") == iid)]
        if pending:
            key, rec = pending[0]
            if len(pending) != 1 or (op and key != op) or rec.get("endpoint") != endpoint:
                raise CR.ProbeError("在途启动身份不匹配", "stop_identity")
            op, iid = key, rec.get("instance_id")
        if payload.get("vm_launch_op_id") and op != payload["vm_launch_op_id"]:
            raise CR.ProbeError("启动编号不匹配", "stop_identity")
        return dict(local, launch_op_id=op, instance_id=iid, endpoint=endpoint,
                    adopted=_has_adoption(local, payload), attach_by=local.get("attach_by") or payload.get("attach_by"))

    def _stop_needs_review(self, payload):
        kind = stop_kind(payload)
        if kind == "idle":
            seconds = payload.get("idle_release_s")
            return seconds is None or (self.idle_release_s is not None and seconds < self.idle_release_s)
        return kind in ("automatic", "delivery_expired")

    def _unstarted_stop_clear(self, name, local, payload, deadline):
        oid = payload.get("unstarted_op_id")
        if not oid:
            return stop_kind(payload) != "launch_failed"
        ack = self.state.completed_result(oid) or {}
        expected = ack.get("unstarted") or {}
        if (not launch_unstarted(ack, expected) or not self._launch_quiet(name, local)
                or any(ack.get(k) != payload.get(k) for k in ("pool_id", "session_name", "host_id", "endpoint"))):
            return False
        binding = dict(ack, **expected, launch_op_id=oid, attach_by=payload.get("attach_by"))
        try:
            status = self._vm_status(name, binding, probe_launch=True, verify_unstarted=True, deadline=deadline)
        except CR.ProbeError:
            return False
        return not status.get("error_kind") and launch_unstarted(status, expected)

    def _verified_stop(self, sname, payload, *, generation=None):
        def failed(kind, *, retry=False, detail=""):
            error = CC.failure_summary(detail, kind)
            if retry:
                # 不确定态保留原指令，未发回执时也要能从本机日志定位。
                _host_log(f"stop 暂缓 error_kind={kind}，{error}")
            return dict(ok=False, confirmed=False, session_name=sname, error_kind=kind, error=error,
                        **({"status": "probe_error"} if retry else {}))

        deadline = time.monotonic() + DEFAULT_STOP_DEADLINE_S
        with CC.session_guard(self.colab_config, sname, deadline=deadline):
            local = self.state.managed_sessions().get(sname) or {}
            cancel = HG.cancel_stop(local, payload) and generation is None
            if _stop_protected(self, sname, local, payload, cancel, generation is not None):
                return failed("stop_recovered")
            if not self._is_owned_locally(sname, payload):
                return failed("forbidden")
            endpoint = local.get("endpoint") or payload.get("endpoint")
            attach_by = local.get("attach_by") or payload.get("attach_by") or "name"

            def check_session():
                live, err, kind = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                      colab_auth=self.colab_auth, deadline=deadline, wait=self.sleep)
                if err:
                    return failed(kind or "other", retry=True, detail=err)
                cards = self._session_cards()
                if any(row.get("name") == sname and row.get("endpoint") != endpoint for row in live):
                    return failed("stop_endpoint")
                indexed = session_index(live, cards)
                if indexed is None or len(indexed) != len(live):
                    return failed("ambiguous", retry=True)
                found = indexed.get(sname)
                if found and found["name"] == "?":
                    self._remember_endpoint(sname, endpoint, cards)
                if not found:
                    if any(endpoint and s.get("endpoint") == endpoint for s in live):
                        return failed("ambiguous", retry=True)
                    return {"ok": True, "confirmed": True, "session_name": sname, "sessions": live}
                if not endpoint or found.get("endpoint") != endpoint:
                    return failed("stop_endpoint")
                return None

            if result := check_session():
                if local and result.get("confirmed"):
                    # 尚未下发停卡时，首份列表漏行不能当作终态。再次查到原卡就交回看板复核。
                    return check_session() or failed("stop_revalidate")
                return result
            if generation is None and (self._stop_needs_review(payload)
                                       or not self._unstarted_stop_clear(sname, local, payload, deadline)):
                return failed("stop_revalidate")
            if generation is not None and (not local.get("guard_version") or self.auto_sync.blocks_delivery_check(sname)):
                return failed("stop_pending")
            if payload.get("orphan") and (
                (local.get("launch_op_id") and not local.get("guard_version")) or self.state.pending_ack_items()
                or len(self.state.inflight_items()) > 1
            ):
                return failed("stop_pending")
            if generation is not None and not self._still_offline(generation):
                return failed("stop_recovered")
            if payload.get("guard_version") or local.get("guard_version"):
                try:
                    current = local
                    if not local.get("guard_version"):
                        current = self._stop_identity(sname, local, payload, endpoint)
                    elif payload.get("vm_launch_op_id") and payload["vm_launch_op_id"] != local.get("launch_op_id"):
                        return failed("stop_identity")
                    status = self._vm_status(sname, current)
                    keys = ("attempt_id", "lease_gen", "lease_id")
                    if not HG.stop_lease_matches(local, payload, status, keys):
                        return failed("stop_lease")
                    if not local.get("guard_version"):
                        binding = {k: status[k] for k in keys if k in status}
                        binding.update(guard_version=status["guard_version"], endpoint=endpoint, attach_by=attach_by, instance_id=current["instance_id"],
                                       launch_op_id=current["launch_op_id"], adopted=_has_adoption(local, payload))
                        if status.get("guard_pid"):
                            binding["guard_pid"] = status["guard_pid"]
                        self.state.restore_guard(sname, local, binding, self.clock())
                    if generation is not None and not self._still_offline(generation):
                        return failed("stop_recovered")
                    options = {}
                    if generation is None and self._stop_needs_review(payload):
                        return failed("stop_revalidate")
                    if generation is not None:
                        if any(action != "stop" for _, action in self._offline_actions(status, time.monotonic())):
                            return failed("stop_recovered")
                        options["offline_s"] = self.watchdog.threshold
                    state = _claim_stop(self, sname, current, status, payload, options, cancel)
                    if any(state.get(k) != status.get(k) for k in keys):
                        return failed("stop_changed")
                    if not state.get("release_claimed"):
                        return failed("stop_claim")
                except CR.ProbeError as exc:
                    if exc.kind == "reclaimed":
                        # exec 的回收提示不能代替平台列表确权。
                        return check_session() or failed("stop_unconfirmed", retry=True)
                    if exc.kind in ("stop_identity", "stop_missing", "stop_changed", "stop_guard_version"):
                        return failed(exc.kind)
                    return failed("stop_guard", retry=True, detail=str(exc))
            if generation is not None and not self._still_offline(generation):
                return failed("stop_recovered")
            return stop_colab_session(self.runner, self.colab_bin, sname, colab_config=self.colab_config,
                                      verified_managed_endpoint=bool(endpoint and self._recovered_endpoints.get(sname) == endpoint),
                                      colab_auth=self.colab_auth, expected_endpoint=endpoint, attach_by=attach_by, adopted=_has_adoption(local, payload),
                                      deadline=deadline, wait=self.sleep, on_notice=self._note_cli_update_notice)

    def _still_offline(self, generation):
        return (not self.stop_ev.is_set() and self.recovery.generation == generation
                and self.watchdog.due(time.monotonic()))

    def _guard_loop(self):
        last = 0.
        network = None
        while not self.stop_ev.wait(2):
            now = time.monotonic()
            try:
                with self._background() as running:
                    if not running:
                        return
                    if self.recovery.observe_clocks(self.clock(), now):
                        CC.invalidate_proxy_cache()
                    interfaces = tuple(socket.if_nameindex())
                    if network is not None and network != interfaces:
                        self.recovery.request_recovery("网络接口变化")
                        CC.invalidate_proxy_cache()
                    network = interfaces
                    if self.recovery.pending.is_set():
                        self.reconciled = False
                    sessions = self.state.managed_sessions(identities_only=True)
                    if self.runner is CC.transport:
                        active = set(sessions) if self._live_names is None else self._live_names.intersection(sessions)
                        self.inhibitor.update(len(active) + len(self.state.inflight_items()))
                    if self.watchdog.offline_since is not None and now - last >= 15:
                        self.state.save_outage(now - self.watchdog.offline_since)
                        last = now
                        if self.watchdog.due(now) and not (self._offline_check and self._offline_check.is_alive()):
                            self._offline_check = threading.Thread(target=self._autonomous_stop, args=(sessions,),
                                                                   name="colab-offline", daemon=True)
                            self._offline_check.start()
            except (OSError, ValueError, CR.ProbeError):
                _host_log("本机保护巡检未完成，等待下一次复核")

    def _autonomous_stop(self, sessions):
        generation = self.recovery.generation
        for name, local in sessions.items():
            if not self._still_offline(generation) or not local.get("guard_version"):
                continue
            if self._live_names is not None and name not in self._live_names:
                continue
            pending = self.state.inflight_items() + self.state.pending_ack_items()
            if not self._is_owned_locally(name) or any(rec.get("session_name") == name for _, rec in pending):
                continue
            try:
                self._offline_session(name, local, generation)
            except (OSError, CR.ProbeError):
                self.watchdog.observe_google(ok=False, mono=time.monotonic())

    def _offline_actions(self, status, now):
        controls = {k: status.get(k) for k in ("control_age_s", "local_busy", "control_active")}
        return [(slot, self.watchdog.decide(dict(slot, **controls), now=now)) for slot in status.get("slots") or [status]]

    def _offline_session(self, name, local, generation):
        if local.get("cancel_hold") or HG.recovery_protected(local) or local.get("local_busy") or local.get("control_active") or self.auto_sync.blocks_delivery_check(name):
            return
        with CC.session_guard(self.colab_config, name, deadline=time.monotonic() + 10):
            status = self._vm_status(name, local)
            now = time.monotonic()
            self.watchdog.observe_google(ok=True, mono=now)
            actions = self._offline_actions(status, now)
            if not self._still_offline(generation):
                return
            for slot, action in actions:
                if action != "limit":
                    continue
                reply = self._vm_status(name, {**local, **slot}, limit=True)
                if reply.get("accepted"):
                    self.state.guard_events(add={
                        "event_id": f"limit-{slot['instance_id']}-{slot['attempt_id']}-{slot['lease_gen']}", "kind": "runtime_limit",
                        **{k: slot[k] for k in ("instance_id", "attempt_id", "lease_gen")},
                    })
            if any(a != "stop" for _, a in actions):
                return
            res = self._verified_stop(name, status, generation=generation)
            confirmed = bool(res.get("confirmed"))
            self.state.guard_events(add={
                "event_id": f"guard-{status['instance_id']}-{status['lease_gen']}-{int(confirmed)}", "kind": "autonomous_stop",
                "reason": "all_controls_offline", "confirmed": confirmed,
                **{k: status[k] for k in ("instance_id", "attempt_id", "lease_gen")},
            })
            if confirmed:
                self.state.drop_managed_session(name)

    def _exec_manual_stop(self, op_id, payload):
        """未收编实例只走完整端点通道，不登记本地托管权。中断后由发件箱重投并重新核对。"""
        name, ep = payload.get("session_name"), payload.get("endpoint")
        ack = dict(op_id=op_id, op="stop", session_name=name, endpoint=ep, manual_stop=True)
        refused = dict(ack, ok=False, confirmed=False, error_kind="forbidden")
        if (payload.get("manual_stop") is not True or payload.get("pool_id") != self.pool_id
                or not valid_endpoint(ep) or not isinstance(name, str) or name.strip() in ("", "?")
                or payload.get("source") not in ("web", "cli")
                or any(payload.get(k) for k in ("host_id", "instance_id", "adopted", "origin_op_id", "guard_version"))):
            return refused
        web = payload["source"] == "web"
        if web and name != web_session_key(ep):
            return refused
        deadline = time.monotonic() + DEFAULT_STOP_DEADLINE_S
        with CC.session_guard(self.colab_config, name, deadline=deadline):
            live, err, kind = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                  colab_auth=self.colab_auth, deadline=deadline, wait=self.sleep)
            if err:
                return dict(ack, ok=False, confirmed=False, error_kind=kind or "other")
            cards = self._session_cards()
            if (self._local_ambiguous(live) or name in cards or any(c.get("endpoint") == ep for c in cards.values())
                    or any(r.get("session_name") == name or r.get("endpoint") == ep
                           for _, r in self.state.inflight_items() + self.state.pending_ack_items())):
                return refused
            found = next((item for item in live if item.get("endpoint") == ep), None)
            if not found:
                if not web and any(item["name"] == name for item in live):
                    return refused
                result = dict(ok=True, confirmed=True, sessions=live)
            elif found["name"] != ("?" if web else name) or found.get("local_busy"):
                return refused
            else:
                result = _stop_and_verify(self.runner, self.colab_bin, name, self.colab_config, self.colab_auth,
                                          60., deadline, self.sleep, True, ep, True, None)
        if result.get("confirmed"):
            result["_sample"] = (result.pop("sessions"), *self._next_sample_meta())
        return {**ack, **result}

    def _exec_stop(self, op_id: str, payload: Mapping[str, Any], control_gen: int | None) -> dict[str, Any]:
        if payload.get("manual_stop") is True:
            return self._exec_manual_stop(op_id, payload)
        sname = str(payload.get("session_name") or "").strip()
        hid = payload.get("host_id")
        iid = payload.get("instance_id")
        if not sname or not self._is_owned_locally(sname, payload):
            return {
                "op_id": op_id, "op": "stop", "ok": False, "confirmed": False, "session_name": sname,
                "error_kind": "forbidden", "error": f"拒绝停止外部未纳管个人手工会话 {sname!r}",
            }
        kind = stop_kind(payload)
        if self._stop_needs_review(payload):
            return dict(op_id=op_id, op="stop", ok=False, confirmed=False, session_name=sname, error_kind="stop_revalidate")
        self.state.mark_inflight(op_id, {
            "release_kind": kind,
            "op": "stop", "session_name": sname, "host_id": hid, "instance_id": iid, "pool_id": self.pool_id,
            **{k: payload.get(k) for k in ("attempt_id", "lease_gen", "lease_id", "endpoint", "attach_by", "origin_op_id", "orphan", "guard_version", "vm_launch_op_id")},
            **({"cancel_identity": payload["cancel_identity"]} if payload.get("cancel_identity") else {}),
            "adopted": bool(payload.get("adopted")), "started_at": round(self.clock(), 3), "control_gen": control_gen,
        })
        _host_log(f"执行两阶段停卡 stop：op_id={op_id}")
        res = self._verified_stop(sname, payload)
        if res.get("confirmed"):
            sid, sseq, obs_at = self._next_sample_meta()
            self.state.drop_managed_session(sname)
            if unnamed_session_count(res.get("sessions") or [], self._session_cards()):
                return dict(res, op_id=op_id, op="stop", host_id=hid, instance_id=iid,
                            _sample=(res["sessions"], sid, sseq, obs_at))
            # 停卡确认后立即快发会话态心跳，并异步唤醒统计线程刷新 usage 与 Drive 配额（避免阻塞主轮询线程）
            self._request_stats_refresh()
            self.send_heartbeat(
                sessions=res.get("sessions"), sessions_ok=True, include_usage=False,
                sample_id=sid, sample_seq=sseq, observed_at=obs_at,
            )
        return {"op_id": op_id, "op": "stop", "host_id": hid, "instance_id": iid, **res}

    def _exec_drive_sync(self, op_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        sname = str(payload.get("session_name") or "").strip()
        action = str(payload.get("action") or "").strip()
        if not sname or not self._is_owned_locally(sname, payload):
            return {"op_id": op_id, "op": "drive_sync", "ok": False, "error_kind": "forbidden", "error": "拒绝操作未纳管个人会话"}
        local = self.state.managed_sessions().get(sname, {})
        if local.get("guard_version"):
            args = payload.get("args") or {}
            try:
                status = self._vm_status(sname, local)
            except CR.ProbeError:
                return {"op_id": op_id, "op": "drive_sync", "ok": False, "status": "probe_error", "error_kind": "probe_error"}
            if (status.get("release_claimed") or args.get("run_id") != status["instance_id"]
                    or args.get("attempt_id") != status["attempt_id"] or args.get("user") != status.get("submitted_by")
                    or args.get("pool_root") != self.pool_root or args.get("user") not in self._pool_members):
                return {"op_id": op_id, "op": "drive_sync", "ok": False, "error_kind": "forbidden"}
        provider = self.drive_auth or CD.DriveAuthProvider(clock=self.clock, sleep=self.sleep)
        try:
            # 严格对齐 colab_drive.run_remote_drive_action 真实签名（P1-09）
            CD.run_remote_drive_action(
                action,
                dict(payload.get("args") or {}),
                auth_provider=provider,
                colab_bin=self.colab_bin,
                colab_config=self.colab_config,
                colab_auth=self.colab_auth,
                server=sname,
                runner=_session_runner(self, sname, payload),
            )
            return {"op_id": op_id, "op": "drive_sync", "ok": True, "session_name": sname}
        except Exception:  # noqa: BLE001 — 只回传失败类别
            return {"op_id": op_id, "op": "drive_sync", "ok": False, "session_name": sname, "error": "同步失败，等待交付复核", "error_kind": "other"}

    def _launch_probe_due(self, rec):
        return rec.get("launch_probe_next_at", 0) <= self.clock() < rec.get("launch_probe_until", float("inf"))

    def _run_launch_probe(self, oid, rec, *, sessions=None):
        ack, done, keep = self._probe_inflight_launch_worker(oid, rec, sessions=sessions)
        self._deliver_ack(oid, ack, record_completed=done, keep_inflight=keep)
        return ack

    def _probe_due_launches(self):
        """主轮询串行复用同号复核。按最近到期时间缩短长轮询，未送达的回执仍是屏障。"""
        timeout = self.poll_timeout_s
        for oid, rec in self.state.inflight_items():
            if (not _readonly_launch(self.pool_id, rec)
                    or ACK.blocked(self.state.pending_ack_items(), rec)):
                continue
            if self._launch_probe_due(rec):
                if not self.reconciled or self.stop_ev.is_set():
                    break
                self._run_launch_probe(oid, rec)
                rec = self.state.get_inflight(oid)
            if rec and rec.get("launch_probe_next_at", 0) < rec["launch_probe_until"] and self.clock() < rec["launch_probe_until"]:
                timeout = min(timeout, max(1, rec["launch_probe_next_at"] - self.clock()))
        return timeout

    def _launch_command(self, oid, payload, prev):
        rec = self.state.get_inflight(oid)
        if rec:
            if (payload.get("probe_only") or _readonly_launch(self.pool_id, rec)) and (
                    not _bound_launch(self.pool_id, rec) or not launch_ack_matches(payload, rec) or not self._launch_probe_due(rec)):
                return None
            return self._run_launch_probe(oid, rec)
        if payload.get("probe_only"):
            # 已回收的缓存与看板冲突时重读会话，绝不凭旧缓存再确认消失。
            ack = dict(_launch_identity(oid, payload), ok=False, reconciled=True,
                       launch_probe_seq=payload.get("launch_probe_seq", 1))
            if (prev and prev.get("error_kind") == "reclaimed"
                    and launch_ack_matches(payload, prev)
                    and self._verify_reclaimed_via_sessions(payload["session_name"], payload.get("endpoint"))):
                ack.update(error_kind="reclaimed", error="会话已回收或不存在")
            else:
                ack.update(status="probe_error", error_kind="probe_error", error="缺少启动记录",
                           probe_stage="ownership", probe_cause="missing_record", exec_state="not_sent")
            self._deliver_ack(oid, ack, record_completed=False)
            return ack
        return self._exec_launch_worker(oid, payload)

    @staticmethod
    def _replay_completed(prev, op, payload):
        if op != "launch_worker" or prev.get("op") != op:
            return True
        action = launch_action(prev, proved=launch_unstarted(prev, payload))
        if action == "budget_wait":
            return not launch_ack_matches(payload, prev, resume=True)
        if payload.get("probe_only"):
            return prev.get("error_kind") not in ("reclaimed", "probe_error")
        # 确认未启动的回执也要去重，只有看板签发的下一轮才能重新执行。
        return not (action == "launch_retry" and payload.get("launch_retry") == prev.get("launch_retry", 0) + 1
                    and all(payload.get(k) == prev.get(k) for k in ("session_name", "instance_id", "pool_id", "host_id", "endpoint")))

    def handle_command(self, cmd: Mapping[str, Any]) -> dict[str, Any]:
        """执行单条受限白名单指令并持久投递结构化 ack（幂等去重 + control_gen 校验 + 白名单校验 + pending_acks 持久化）。"""
        op_id = str(cmd.get("op_id") or "").strip()
        op = str(cmd.get("op") or "").strip()
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), Mapping) else {}
        cgen = cmd.get("control_gen")
        gen_int = int(cgen) if isinstance(cgen, int) and not isinstance(cgen, bool) else None

        if op not in AG.PROVIDER_ALLOWED_OPS:
            ack = {"op_id": op_id, "op": op, "ok": False, "error_kind": "forbidden", "error": f"操作 {op!r} 不在供给侧白名单内"}
            self._deliver_ack(op_id, ack, record_completed=False)
            return ack

        prev = self.state.completed_result(op_id, include_pending=op == "new")
        if prev is not None and self._replay_completed(prev, op, payload):
            prev.pop("_done_at", None)
            self._deliver_ack(op_id, prev, record_completed=False)
            return prev

        if not self.state.accept_control_gen(gen_int):
            # 清单 9：旧控制代次拒绝时绝不清除本地已有 inflight_ops
            ack = {"op_id": op_id, "op": op, "ok": False, "error_kind": "stale_gen", "error": "拒绝旧控制代次指令重放"}
            self._deliver_ack(op_id, ack, record_completed=False, keep_inflight=True)
            return ack

        if op in sharing.OPS:
            ack = self.sharing.execute(op, payload, self.state, op_id)
        elif op == "ping":
            ack = {"op_id": op_id, "op": "ping", "ok": True, "version": HOST_VERSION}
        elif op == "sessions":
            sessions, err, kind, sid, sseq, obs_at = self._sample_sessions()
            enriched = self._enrich_sessions(sessions) if err is None else []
            ambiguous = self._local_ambiguous(enriched)
            if err is None and not ambiguous:
                self._add_observed_births(enriched, sseq, obs_at)
            ack = {
                "op_id": op_id, "op": "sessions", "ok": err is None,
                "sessions": enriched,
                "sessions_ambiguous": ambiguous,
                "boot_id": self._boot_id,
                "sample_id": sid,
                "sample_seq": sseq,
                "observed_at": obs_at,
                **({"task_id": payload.get("task_id")} if payload.get("task_id") else {}),
                **({"attempt_op_id": payload.get("attempt_op_id")} if payload.get("attempt_op_id") else {}),
                **({"error": err, "error_kind": kind} if err else {}),
            }
        elif op == "usage":
            usage, stats = self._sample_usage()
            ack = {
                "op_id": op_id, "op": "usage", "ok": bool(usage), "usage": usage,
                "sampled_at": stats["last_attempt_at"],
            }
            if self._provider_epoch is not None:
                ack["provider_epoch"] = self._provider_epoch
            if not usage:
                kind = stats["error_kind"]
                ack.update(error_kind=kind, error=CC.failure_summary("", kind))
        elif op == "new":
            if self.state.get_inflight(op_id):
                self.recovery.request_recovery("核对在途申请")
                self.reconciled = False
                return {"ok": False, "op_id": op_id, "op": op, "status": "probe_error", "error_kind": "probe_error"}
            with CC.session_guard(self.colab_config, payload.get("session_name")):
                ack = self._exec_new(op_id, payload, gen_int)
        elif op == "launch_worker":
            ack = self._launch_command(op_id, dict(payload, control_gen=gen_int), prev)
            if ack is None:
                # 复核未到期或启动前身份未核准，等待重投，不写完成回执。
                return dict(_launch_identity(op_id, payload), ok=False, status="probe_error",
                            error_kind="probe_error", error="启动前未能复核会话身份",
                            probe_stage="sessions", probe_cause="unverified", exec_state="not_sent")
            if ack.get("reconciled"):
                return ack
            ack.update(_launch_identity(op_id, payload))
        elif op == "stop":
            ack = self._exec_stop(op_id, payload, gen_int)
        elif op == "drive_sync":
            with CC.session_guard(self.colab_config, payload.get("session_name")):
                ack = self._exec_drive_sync(op_id, payload)
            args = payload.get("args") or {}
            ack.update(action=payload.get("action"), session_name=payload.get("session_name"),
                       instance_id=args.get("run_id"), attempt_id=args.get("attempt_id"))
        elif op == "keepalive":
            ack = self._keepalive_one(op_id, payload)
        elif op == "adopt_check":
            sessions, err, kind = list_colab_sessions(
                self.runner, self.colab_bin, colab_config=self.colab_config, colab_auth=self.colab_auth, wait=self.sleep,
                on_notice=self._note_cli_update_notice,
            )
            sname = str(payload.get("session_name") or "").strip()
            endpoint = payload.get("endpoint")
            found = next((s for s in sessions if (s["endpoint"] == endpoint if endpoint else s["name"] == sname)), None)
            if _has_ambiguous_sessions(sessions):
                found = None
            ack = {"op_id": op_id, "op": "adopt_check", "ok": err is None and found is not None, "session": found,
                   **({"error": err or f"找不到会话 {sname}", "error_kind": kind or "not_found"} if (err or not found) else {})}
        else:
            ack = {"op_id": op_id, "op": op, "ok": False, "error_kind": "forbidden", "error": f"不支持的操作：{op}"}

        if gen_int is not None:
            ack["control_gen"] = gen_int
        if ACK.instance(cmd):
            ack.setdefault("instance_id", ACK.instance(cmd))
        if op in ("launch_worker", "stop", "drive_sync") and ack.get("status") == "probe_error":
            if op == "launch_worker":
                retry = bool(ack.get("retryable"))
                self._deliver_ack(op_id, ack, record_completed=retry, keep_inflight=not retry)
            return ack
        sample = ack.pop("_sample", None)
        self._deliver_ack(op_id, ack, record_completed=True)
        if sample:
            self._request_stats_refresh()
            self.send_heartbeat(sessions=sample[0], sample_id=sample[1], sample_seq=sample[2],
                                observed_at=sample[3], include_usage=False)
        return ack

    def _keepalive_one(self, op_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """严格三态保活：alive / process_dead / reclaimed / probe_error，强制透传 instance_id / launch_op_id / attempt_id（P0-N03/P0-V02）。"""
        sname = str(payload.get("session_name") or "").strip()
        pid = payload.get("remote_pid")
        starttime = payload.get("remote_starttime")
        iid = str(payload.get("instance_id") or "").strip() or None
        lop = str(payload.get("launch_op_id") or "").strip() or None
        aid = str(payload.get("attempt_id") or "").strip() or None
        id_fields: dict[str, Any] = {}
        if iid:
            id_fields["instance_id"] = iid
        if lop:
            id_fields["launch_op_id"] = lop
        if aid:
            id_fields["attempt_id"] = aid
        local = self.state.managed_sessions(identities_only=True).get(sname, {})
        if (not local or not self._is_owned_locally(sname, payload)
                or (lop and local.get("launch_op_id") and lop != local["launch_op_id"])
                or (local.get("adopted") and any(local.get(k) and payload.get(k, local[k]) != local[k]
                    for k in ("launch_op_id", "attempt_id", "lease_id", "lease_gen", "remote_pid", "remote_starttime")))):
            return {"op_id": op_id, "op": "keepalive", "ok": False, "status": "forbidden", "error_kind": "forbidden", "error": "拒绝保活未纳管个人会话", **id_fields}
        valid_pid = _valid_remote_pid(pid)
        if valid_pid is None:
            return {
                "op_id": op_id, "op": "keepalive", "ok": False, "alive": None,
                "status": "probe_error", "session_name": sname,
                "error": "缺少有效远端 Agent PID，跳过保活探测（绝不以 PID 1 判活）",
                "error_kind": "missing_remote_pid", **id_fields,
            }
        check: dict[str, Any] = {"pid": valid_pid, "starttime": starttime or local.get("remote_starttime")}
        try:
            if local.get("adopted") or sname in self._recovered_endpoints:
                live, err, _ = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                   colab_auth=self.colab_auth, wait=self.sleep)
                cards = self._session_cards()
                indexed = None if err else session_index(live, cards)
                if indexed is None or sname not in indexed:
                    # 单次缺失交给心跳确认。
                    raise CR.ProbeError("保活端点待核对", "probe_error")
                if indexed[sname]["name"] == "?":
                    self._remember_endpoint(sname, local["endpoint"], cards)
            res = CR.exec_remote(
                _session_runner(self, sname, payload), self.colab_bin, "launch_check", check,
                colab_config=self.colab_config, colab_auth=self.colab_auth, server=sname, timeout=CLN.CHECK_TIMEOUT_S, wait=self.sleep,
            )
        except CR.ProbeError as exc:
            kind = exc.kind
            if kind == "reclaimed":
                endpoint = self.state.managed_sessions().get(sname, {}).get("endpoint") or payload.get("endpoint")
                if not self._verify_reclaimed_via_sessions(sname, endpoint):
                    kind = "probe_error"
            if kind == "reclaimed":
                return {
                    "op_id": op_id, "op": "keepalive", "ok": False, "alive": False,
                    "status": "reclaimed", "session_name": sname, "error": str(exc), "error_kind": "reclaimed", **id_fields,
                }
            # 网络/代理/API 探测瞬断：明确标 probe_error 且 alive=None，严禁误报死亡停掉训练实例（P0-N03）
            return {
                "op_id": op_id, "op": "keepalive", "ok": False, "alive": None,
                "status": "probe_error", "session_name": sname, "error": CC.failure_summary(str(exc), kind), "error_kind": kind,
                **id_fields,
            }
        self.state.note_managed_session(sname, {"last_keepalive_at": round(self.clock(), 3)})
        is_alive = bool(res.get("alive"))
        return {
            "op_id": op_id, "op": "keepalive", "ok": True, "alive": is_alive,
            "status": "alive" if is_alive else "process_dead", "session_name": sname, **id_fields,
        }

    def keepalive_due_sessions(self) -> list[dict[str, Any]]:
        """对本守护纳管的在线会话按 keepalive_s 周期发低频短 exec 保活；probe_error 仅记录退避，仅 process_dead/reclaimed 附带 instance_id 上报止损（P0-N03/P0-V02）。"""
        now = self.clock()
        out: list[dict[str, Any]] = []
        for sname, info in self.state.managed_sessions().items():
            if not self._is_owned_locally(sname, info):
                continue
            if _valid_remote_pid(info.get("remote_pid")) is None:
                continue
            last_k = float(info.get("last_keepalive_at") or 0)
            if (now - last_k) < self.keepalive_s:
                continue
            ka_id = f"ka-{sname}-{int(now)}"
            res = self._keepalive_one(ka_id, {
                "session_name": sname,
                "remote_pid": info.get("remote_pid"),
                "remote_starttime": info.get("remote_starttime"),
                "instance_id": info.get("instance_id"),
                "launch_op_id": info.get("launch_op_id"),
                "attempt_id": info.get("attempt_id"),
                "adopted": bool(info.get("adopted")),
            })
            out.append(res)
            ka_st = str(res.get("status") or "")
            if ka_st == "probe_error":
                _host_log(f"保活探测瞬断（不触发停卡），error_kind={res.get('error_kind')}")
                self.state.note_managed_session(sname, {"last_keepalive_at": round(now, 3)})
            elif ka_st in ("process_dead", "reclaimed"):
                _host_log(f"保活探测确认会话失效，status={ka_st}")
                if ka_st == "reclaimed":
                    self.state.drop_managed_session(sname)
                self._deliver_ack(ka_id, res, record_completed=False)
        return out

    def _drive_loop(self, *, mono: Callable[[], float] = time.monotonic):
        """独立串行执行体检、权限请求与重发，不占用算力轮询及保活。"""
        due = 0.0
        failures = 0
        signature = None
        while not self.stop_ev.is_set():
            try:
                from .state import file_sig
                with self._background() as running:
                    if not running:
                        return
                    self._flush_pending_acks(drive=True)
                    if mono() >= due or file_sig(self.sharing.path) != signature:
                        # 心跳并发读取 report，先判定再发布。重启沿用经本机绑定与授权校验的结果。
                        report = self.sharing.probe(publish=False)
                        failures = 0 if report["drive_share_ready"] else failures + 1
                        if (failures == 1 and self.sharing.report["drive_share_ready"]
                                and report["drive_setup_code"] in sharing.TRANSIENT_ERRORS):
                            _host_log("Drive 体检网络波动，30 秒后复检")
                        else:
                            self.sharing.report = self.state.drive_probe(report)
                        signature = file_sig(self.sharing.path)
                        due = mono() + (1800 if not failures else min(900, 30*2**min(failures-1, 5)))
                try:
                    cmd = self._drive_queue.get(timeout=5)
                except queue.Empty:
                    continue
                try:
                    self.handle_command(cmd)
                finally:
                    self._drive_busy.release()
            except Exception:
                _host_log("目录授权暂未完成，稍后自动重试")
                self.stop_ev.wait(30)

    def poll_once(self) -> list[dict[str, Any]]:
        """单轮冲刷待确认 ACK 并拉取执行挂起指令；返回已处理结果列表（同时更新失败退避状态）。"""
        if not self.reconciled:
            rec = self.reconcile_on_startup()
            if not rec.get("ok"):
                self._fail_streak += 1
                return []
        self._flush_pending_acks()
        # P1-2：长轮询领单携带本机最新逻辑采样坐标 (boot_id, sample_seq, observed_at)，供服务端建立供给侧同源因果基线
        cur_sseq = self.state.sample_seq()
        poll_timeout = self._probe_due_launches()
        q_parts = [f"timeout={poll_timeout:g}", f"boot_id={urllib.parse.quote(self._boot_id, safe='')}", f"sample_seq={cur_sseq}"]
        eff_obs_t = max(float(self._last_observed_at or 0.0), float(self.clock() or 0.0))
        if eff_obs_t > 0.0:
            q_parts.append(f"observed_at={eff_obs_t:.6f}")
        path = "/api/colab/provider/poll?" + "&".join(q_parts)
        min_hop = poll_timeout + 10.0
        generation = self.recovery.generation
        pending = self.state.pending_ack_items()
        if ACK.pool_barrier(pending) or not self.reconciled or self.watchdog.due(time.monotonic()):
            self._fail_streak += 1
            return []
        if pending:
            path += "&" + urllib.parse.urlencode({"pending_acks": ",".join(oid for oid, _ in pending[:32] if "," not in oid)})
        code, data = self.transport.request("GET", path, None, timeout=poll_timeout + 15.0,
                                            min_hop_timeout=min_hop, poll_generation=generation)
        if generation != self.recovery.generation or self.stop_ev.is_set():
            return []
        if code != 200:
            self._fail_streak += 1
            _host_log(f"长轮询失败（code={code} streak={self._fail_streak}）：{CC.failure_summary(str(data.get('error') or ''))}")
            return []
        self._fail_streak = 0
        cmds = data.get("commands") if isinstance(data.get("commands"), list) else []
        self._poll_busy = bool(cmds)
        results = []
        for cmd in cmds:
            if not isinstance(cmd, Mapping) or not self.reconciled or generation != self.recovery.generation:
                continue
            if cmd.get("op") in sharing.OPS:
                if self._drive_busy.acquire(blocking=False):
                    self._drive_queue.put_nowait(cmd)
            elif not ACK.blocked(self.state.pending_ack_items(), cmd):
                results.append(self.handle_command(cmd))
        return results

    def _backoff_sleep_on_failure(self) -> None:
        if self._fail_streak <= 0:
            return
        delay = min(DEFAULT_FAIL_BACKOFF_CAP_S, DEFAULT_FAIL_BACKOFF_BASE_S * (2 ** min(self._fail_streak - 1, 5)))
        self.recovery.pending.wait(delay) if self.sleep is time.sleep else self.sleep(delay)

    def _recover_launch(self, op_id, name, local, rec, *, sessions=None):
        # 旧在途记录可能只有本池创建的名称和进程号，个人名称仍须有收编凭证。
        if not (self._is_owned_locally(name, rec, cold=True) or (
                not local and not rec.get("guard_version") and not rec.get("adopted")
                and rec.get("pool_id", self.pool_id) == self.pool_id
                and CLP.is_managed_session_name(name, owner=CLP.colab_pool_owner(self.pool_id)))):
            raise CR.ProbeError("托管实例身份不符", "stop_endpoint")
        if rec.get("guard_version") or rec.get("adopted"):
            if sessions is None:
                sessions, err, _ = list_colab_sessions(self.runner, self.colab_bin, colab_config=self.colab_config,
                                                       colab_auth=self.colab_auth, wait=self.sleep)
                if err or _has_ambiguous_sessions(sessions):
                    raise CR.ProbeError("会话清单待复核", "unverified")
            cards = self._session_cards()
            cards.setdefault(name, rec)
            remote = (session_index(sessions, cards) or {}).get(name, {})
            if not rec.get("endpoint") or remote.get("endpoint") != rec["endpoint"]:
                raise CR.ProbeError("托管实例身份不符", "stop_endpoint")
            if remote.get("name") == "?":
                self._remember_endpoint(name, rec["endpoint"], cards)
        pid, stamp = _inflight_remote_proc(local, rec, rec.get("instance_id"))
        if not rec.get("guard_version") or (pid and local.get("guard_version") and local.get("launch_op_id") == op_id):
            return pid, stamp, {}
        return self._recover_guard(op_id, name, local, rec, pid)

    def _launch_quiet(self, name, local, *, sampling=False):
        busy = ("recovery_keep", "cancel_hold", "local_busy", "control_active", "active_slots", "active_attempt_ids",
                "cancel_prepare", "append_cancel", "release_claimed", "stop_requested")
        # 已启动的空闲看门狗仅能报告热卡空闲，不能据此签发未启动证明。
        if not (sampling and local.get("launch_op_id") and local.get("last_guard_state") == "idle"):
            busy += ("guard_version", "launch_op_id", "attempt_id", "lease_id", "last_guard_state",
                     "remote_pid", "guard_state", "guard_pid", "lease_gen")
        blocked = self.auto_sync.blocks_launch_check if sampling else self.auto_sync.blocks_delivery_check
        return not any(local.get(k) for k in busy) and name not in self._recovering and not blocked(name)

    def _can_verify_unstarted(self, op_id, name, local, rec):
        pending = self.state.inflight_items() + self.state.pending_ack_items()
        return (rec.get("guard_version") == 1 and rec.get("env_removed") is True and type(rec.get("control_gen")) is int
                and self._launch_quiet(name, local)
                and not self._session_actions(name, rec.get("endpoint"), pending).keys() - {op_id})

    def _recover_guard(self, op_id, name, local, rec, pid):
        verify = not pid and self._can_verify_unstarted(op_id, name, local, rec)
        options = {"verify_unstarted": True} if verify else {}
        status = self._vm_status(name, dict(rec, launch_op_id=op_id), probe_launch=True, **options)
        if status.get("guard_missing") is True and not pid:
            result = {"guard_missing": True}
            if verify and not status.get("error_kind") and launch_unstarted(status, rec):
                wait = ledger.creation_wait(rec["endpoint"])
                result.update(unstarted=status["unstarted"], control_gen=rec["control_gen"],
                              retryable=wait is not None, probe_wait_s=wait)
            return None, None, result
        pid = _valid_remote_pid(status.get("agent_pid"))
        if pid and status.get("agent_starttime"):
            # 等 launch_check 确认存活后再写入托管表，避免失败的启动留下收编凭证。
            current = {k: status[k] for k in ("lease_id", "attempt_id", "lease_gen", "guard_pid") if k in status}
            return pid, status["agent_starttime"], dict(rec, **current, remote_starttime=status["agent_starttime"], launch_op_id=op_id)
        return None, None, {}

    def _launch_session_result(self, base, rec, sessions):
        name = base["session_name"]
        cards = self._session_cards()
        endpoint = rec.get("endpoint") or cards.get(name, {}).get("endpoint")
        remote = (session_index(sessions, cards) or {}).get(name)
        if remote and (not endpoint or remote.get("endpoint") == endpoint):
            return None
        if self._verify_reclaimed_via_sessions(name, endpoint, sessions=sessions):
            return dict(base, ok=False, error_kind="reclaimed", error="会话已回收或不存在"), True, False
        return dict(base, ok=False, status="probe_error", error_kind="probe_error", error="会话身份待复核",
                    probe_stage="ownership", probe_cause="identity_conflict", exec_state="not_sent"), False, True

    def _probe_inflight_launch_worker(self, op_id: str, rec: Mapping[str, Any], *, sessions=None) -> tuple[dict[str, Any], bool, bool]:
        """对已在本地 inflight_ops 中的 launch_worker 重投执行只读 launch_check 探测，绝不盲目二次启动，也绝不拿 PID 1 冒充 Agent 存活（P1-Q04/Codex R2-P2）。"""
        sname = str(rec.get("session_name") or "").strip()
        hid = str(rec.get("host_id") or "")
        iid = str(rec.get("instance_id") or "")
        loc = self.state.managed_sessions(identities_only=True).get(sname) or {}
        base = dict(_launch_identity(op_id, rec), reconciled=True, launch_probe_seq=rec.get("launch_probe_seq", 0) + 1)

        def uncertain(reason):
            fields = (reason.diagnostics(stage) if isinstance(reason, CR.ProbeError) else
                      dict(probe_stage=stage, probe_cause="invalid_reply", exec_state="reply_received"))
            return dict(base, ok=False, status="probe_error", error_kind="probe_error", **fields,
                        probe_wait_s=_probe_wait(reason, self.clock()), error=CC.failure_summary(str(reason), "probe_error")), False, True

        if sessions is not None and (result := self._launch_session_result(base, rec, sessions)):
            return result
        lost = dict(base, ok=False, error_kind="lost", error="远端未发现启动进程", retryable=False)
        try:
            stage = "guard_status"
            valid_pid, eff_st, recovered = self._recover_launch(op_id, sname, loc, rec, sessions=sessions)
            if recovered.get("guard_missing"):
                return dict(lost, **recovered), True, False
            if valid_pid is None:
                return uncertain("在途启动缺少有效 remote_pid")
            default_log = f"{LE.LAUNCH_DIR}/{hid or sname}-{iid}.log" if iid else f"{LE.LAUNCH_DIR}/{hid or sname}.log"
            stage = "launch_check"
            chk = CR.exec_remote(
                _session_runner(self, sname, rec), self.colab_bin, "launch_check",
                {"pid": valid_pid, "starttime": eff_st, "log": str(rec.get("log") or default_log)},
                colab_config=self.colab_config, colab_auth=self.colab_auth, server=sname, timeout=CLN.CHECK_TIMEOUT_S, wait=self.sleep,
            )
        except CR.ProbeError as exc:
            if exc.kind == "reclaimed" and self._verify_reclaimed_via_sessions(
                    sname, rec.get("endpoint") or loc.get("endpoint")):
                return dict(base, ok=False, error_kind="reclaimed", error=CC.failure_summary(str(exc), exc.kind)), True, False
            return uncertain(exc)
        if chk.get("error"):
            return uncertain("远端进程探测失败")
        if chk.get("alive") is True or chk.get("online") is True:
            eff_pid = _valid_remote_pid(chk.get("pid")) or valid_pid
            self.state.note_managed_session(sname, {**recovered, "remote_pid": eff_pid, "host_id": hid or None, "instance_id": iid or None})
            return dict(base, ok=True, online=bool(chk.get("online")), pid=eff_pid), True, False
        if chk.get("alive") is False:
            return lost, True, False
        return uncertain("远端进程探测失败")

    def _heartbeat_loop(self) -> None:
        """铁律 4 + 点 8（P1-Q05/P1-V06/P1-N04）：纯心跳独立后台线程，仅采 sessions 与读统计缓存发送，彻底解耦长轮询、保活与低频统计扫描。"""
        while not self.stop_ev.wait(timeout=self.heartbeat_s):
            if not self.reconciled:
                continue
            try:
                with self._background() as running:
                    if not running:
                        return
                    self.send_heartbeat(include_usage=False)
            except Exception as exc:  # noqa: BLE001 — 后台心跳异常记日志不退出线程
                _host_log(f"独立心跳线程异常：{CC.failure_summary(str(exc))}")

    def _keepalive_loop(self) -> None:
        """清单 10（P1-V06）：独立后台低频保活线程，即使单卡探测阻塞或慢重试也绝不拖慢心跳线程或长轮询。"""
        wake_s = max(0.05, min(self.keepalive_s, 30.0))
        while not self.stop_ev.wait(timeout=wake_s):
            if not self.reconciled:
                continue
            try:
                with self._background() as running:
                    if not running:
                        return
                    self._cleanup_kernels()
                    self.keepalive_due_sessions()
                    managed = self.state.managed_sessions()
                    with self._delivery_lock:
                        for stale in set(self._delivery_check_state) - set(managed):
                            self._delivery_check_state.pop(stale, None)
                    for name, local in managed.items():
                        if local.get("guard_version") == 1 and self._is_owned_locally(name):
                            try:
                                self._check_delivery(name, local)
                            except (CR.ProbeError, OSError, CD.DriveAuthError, CD.CDS.DriveSyncError) as exc:
                                _host_log(f"交付复核暂未完成，等待下次检查 {error_summary(exc)}")
            except Exception as exc:  # noqa: BLE001 — 后台保活异常记日志不退出线程
                _host_log(f"独立保活线程异常：{CC.failure_summary(str(exc))}")

    def _stats_loop(self) -> None:
        """点 8（P1-N04）：独立后台低频统计线程，异步刷新 usage 与 Drive 空间缓存，绝不拖慢周期心跳。"""
        while not self.stop_ev.is_set():
            wake_s = self._stats_wait_timeout()
            if wake_s > 0.0:
                self._stats_wake.wait(timeout=wake_s)
            self._stats_wake.clear()
            if self.stop_ev.is_set():
                break
            if not self.reconciled:
                continue
            try:
                with self._background() as running:
                    if not running:
                        return
                    self._refresh_usage_and_drive_cache(force=False)
            except Exception as exc:  # noqa: BLE001 — 统计线程异常记日志不退出线程
                _host_log(f"独立统计线程异常：{CC.failure_summary(str(exc))}")

    def run_forever(self, *, once: bool = False) -> int:
        """前台主循环：重启对账 + 独立纯心跳线程 + 独立保活线程 + 独立低频统计线程（四链路解耦，P1-Q05/P1-V06/P1-N04）+ 长轮询 + 失败指数退避。"""
        def _on_sig(signum: int, _frame: Any) -> None:
            self.stop_ev.set()
            self.recovery.pending.set()
            self.transport.cancel_poll(generation=self.recovery.generation)
            self._stats_wake.set()

        is_main = threading.current_thread() is threading.main_thread()
        prev = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) if is_main else None
        if is_main:
            signal.signal(signal.SIGTERM, _on_sig)
            signal.signal(signal.SIGINT, _on_sig)
        version = dist.short(dist.version()) if dist.installed() else "源码"
        _host_log(f"启动 Colab 池供给侧守护（labmon={version} pool={self.pool_id} urls={len(self.transport.urls)}）")
        hb_thread: threading.Thread | None = None
        ka_thread: threading.Thread | None = None
        st_thread: threading.Thread | None = None
        supervisor = threading.Thread(target=self._guard_loop, name="colab-guard", daemon=True)
        if not once:
            threading.Thread(target=self._drive_loop, name="colab-drive", daemon=True).start()
            supervisor.start()
            hb_thread = threading.Thread(target=self._heartbeat_loop, name=f"colab-hb-{self.pool_id}", daemon=True)
            ka_thread = threading.Thread(target=self._keepalive_loop, name=f"colab-ka-{self.pool_id}", daemon=True)
            st_thread = threading.Thread(target=self._stats_loop, name=f"colab-st-{self.pool_id}", daemon=True)
            hb_thread.start()
            ka_thread.start()
            st_thread.start()
        last_hb = 0.0
        try:
            while not self.stop_ev.is_set():
                if not self.reconciled:
                    rec = self.reconcile_on_startup(check_update=not once and self._instance is not None)
                    if self.stop_ev.is_set():
                        break
                    if not rec.get("ok"):
                        self._fail_streak += 1
                        if once:
                            return 3
                        self._backoff_sleep_on_failure()
                        continue
                    self._fail_streak = 0
                    last_hb = self.clock()
                check_update = not once and self._instance is not None and self._update_idle()
                self._poll_busy = False
                self.poll_once()
                now = self.clock()
                if once:
                    self.keepalive_due_sessions()
                if (now - last_hb) >= self.heartbeat_s:
                    hb_code, _ = self.send_heartbeat(check_update=check_update and not self._poll_busy and not self._fail_streak)
                    if hb_code == 200:
                        last_hb = now
                    elif self._fail_streak == 0:
                        self._fail_streak += 1
                if once:
                    return 0
                if self._fail_streak > 0:
                    self._backoff_sleep_on_failure()
            return HW.RELOAD if self._reload else 0
        finally:
            self.stop_ev.set()
            self._stats_wake.set()
            # 安装可能还在等跨进程锁。限时回收，慢安装不能拖住 SIGTERM 退出。
            if self._update_thread is not None:
                self._update_thread.join(timeout=2)
            if supervisor.is_alive():
                supervisor.join(timeout=2)
            self.auto_sync.pool.shutdown(wait=False, cancel_futures=True)
            self.inhibitor.close()
            self._cleanup_kernels(wait=2)
            if hb_thread is not None:
                hb_thread.join(timeout=2.0)
            if ka_thread is not None:
                ka_thread.join(timeout=2.0)
            if st_thread is not None:
                st_thread.join(timeout=2.0)
            if prev is not None:
                signal.signal(signal.SIGTERM, prev[0])
                signal.signal(signal.SIGINT, prev[1])


# ==============================================================================
# 本机常驻服务托管（macOS launchd / Windows schtasks / Linux systemd --user）与 CLI
# ==============================================================================

def host_service_paths(pool_id: str, *, manager: str | None = None) -> dict[str, Any]:
    """返回供给侧本机常驻守护的服务名、配置文件路径与日志路径（唯一实现）。"""
    mgr = manager or ("schtasks" if dist._is_win() else SV.MANAGER)
    slug = _pool_slug(pool_id)
    if mgr == "schtasks":
        folder = state_root() / "colab_host"
        return dict(manager=mgr, task_name=f"labmon-colab-host-{slug}", launcher=folder / f"{slug}.pyw",
                    log=folder / f"{slug}.log", pid_file=folder / f"{slug}.pid")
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
    *, pool_id: str, urls: Sequence[str], token_file: Path,
    colab_bin: str | None = None, colab_config: str | None = None, colab_auth: str | None = None,
    pool_root: str | None = None, ca: str | None = None, python_exe: str | None = None, offline_stop_s: int = HG.OFFLINE_STOP_S,
) -> list[str]:
    """构造常驻启动参数（明文令牌绝不进命令行，仅传当前用户可读的 --token-file）。"""
    entry = [str(dist.fixed_entry())] if not python_exe and dist.installed() else [python_exe or sys.executable, "-u", "-m", "labmon"]
    args = [*entry, "colab", "host", "run",
            "--pool", CLP.canonical_pool_id(pool_id), "--token-file", str(token_file)]
    for u in urls:
        args.extend(["--url", str(u).strip()])
    if ca:
        args.extend(["--ca", str(ca)])
    if colab_bin:
        args.extend(["--colab-bin", str(colab_bin)])
    if colab_config:
        args.extend(["--colab-config", str(colab_config)])
    auth = CR.normalize_colab_auth(colab_auth)
    if auth:
        args.extend(["--colab-auth", auth])
    if offline_stop_s != HG.OFFLINE_STOP_S:
        args.extend(["--offline-stop-s", str(offline_stop_s)])
    if pool_root:
        args.extend(["--pool-root", str(pool_root)])
    return args


def build_launchd_plist(pool_id: str, args: Sequence[str], log_path: Path) -> bytes:
    """生成 macOS launchd plist（由守护按需启动防休眠子进程，明文令牌不进 plist）。"""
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


def _resolve_urls_and_ca(
    explicit_urls: Sequence[str] | None,
    explicit_ca: str | None,
) -> tuple[list[str], str | None, list[dict[str, Any]]]:
    """解析看板多入口（直接兼容 client.servers() 返回的 {url, ctx} 结构，P2-06）。"""
    urls = [u.strip() for u in (explicit_urls or ()) if u and u.strip()]
    ca = explicit_ca
    srvs: list[dict[str, Any]] = []
    if not urls:
        try:
            raw_srvs = CL.servers()
            srvs = [dict(s) for s in raw_srvs if isinstance(s, Mapping) and s.get("url")]
            urls = [str(s["url"]) for s in srvs]
        except Exception:  # noqa: BLE001
            urls = []
            srvs = []
    return urls, ca, srvs


def _read_provider_token(token_arg: str | None, token_file: Path | None) -> str:
    tok = (token_arg or os.environ.get("LABMON_COLAB_HOST_TOKEN") or "").strip()
    if not tok and token_file is not None and token_file.is_file():
        tok = token_file.read_text(encoding="utf-8").strip()
    return tok


def install_service(
    *, pool_id: str, urls: Sequence[str], token: str, ca: str | None = None,
    colab_bin: str | None = None, colab_config: str | None = None, colab_auth: str | None = None,
    pool_root: str | None = None, offline_stop_s: int = HG.OFFLINE_STOP_S, manager: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> dict[str, Any]:
    """将 `labmon colab host` 安装为 macOS launchd、Windows 计划任务或 Linux systemd --user 常驻服务。"""
    pid = CLP.canonical_pool_id(pool_id)
    if not token.startswith(AG.PROVIDER_TOKEN_PREFIX):
        raise ValueError("供给侧令牌格式不对（需 lmcp_ 前缀）")
    info = host_service_paths(pid, manager=manager)
    tok_path = default_host_token_path(pid)
    info["log"].parent.mkdir(parents=True, exist_ok=True)
    mgr = info["manager"]
    args = build_host_run_args(
        pool_id=pid, urls=urls, token_file=tok_path, colab_bin=colab_bin,
        colab_config=colab_config, colab_auth=colab_auth, pool_root=pool_root,
        ca=ca, offline_stop_s=offline_stop_s,
    )
    if mgr == "schtasks":
        return HW.install(info, args, tok_path, token)
    write_atomic(tok_path, token.strip() + "\n", mode=0o600)
    exec_fn = run_cmd or (lambda argv: subprocess.run(argv, capture_output=True, text=True))
    if mgr == "launchd":
        plist_p: Path = info["plist"]
        plist_p.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(plist_p, build_launchd_plist(pid, args, info["log"]), mode=0o644)
        dom = SV._domain()
        exec_fn(["launchctl", "bootout", f"{dom}/{info['label']}"])
        r = SV.launchctl_bootstrap(dom, plist_p, run=lambda *a: exec_fn(["launchctl", *a]))
        if not r.returncode:
            r = exec_fn(["launchctl", "print", f"{dom}/{info['label']}"])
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
    if mgr == "schtasks":
        return HW.uninstall(info)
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


def _extract_colab_bin_from_args(args: Sequence[str]) -> str | None:
    """从已安装服务启动参数列表中提取显式 `--colab-bin` 路径。"""
    for i, arg in enumerate(args):
        if arg == "--colab-bin" and i + 1 < len(args):
            val = str(args[i + 1]).strip()
            return val or None
        if arg.startswith("--colab-bin="):
            val = arg.split("=", 1)[1].strip()
            return val or None
    return None


def _installed_service_colab_bin(cfg_p: Path, manager: str) -> str | None:
    """从已安装的服务配置中解析守护实际配置的 `--colab-bin`。"""
    if not cfg_p.is_file():
        return None
    if manager == "schtasks":
        return _extract_colab_bin_from_args(HW._args(cfg_p))
    if manager == "launchd":
        try:
            data = plistlib.loads(cfg_p.read_bytes())
        except (OSError, plistlib.InvalidFileException, ValueError):
            return None
        args = data.get("ProgramArguments")
        return _extract_colab_bin_from_args([str(a) for a in args]) if isinstance(args, list) else None
    try:
        text = cfg_p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for ln in text.splitlines():
        s = ln.strip()
        if not s.startswith("ExecStart="):
            continue
        raw_cmd = s.split("=", 1)[1].strip()
        try:
            parts = [p.replace("%%", "%").replace("$$", "$") for p in shlex.split(raw_cmd)]
        except ValueError:
            return None
        found = _extract_colab_bin_from_args(parts)
        if found:
            return found
    return None


def service_status(
    pool_id: str,
    *,
    manager: str | None = None,
    run_cmd: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    colab_bin: str | None = None,
    cli_probe: Callable[[], tuple[str | None, str | None]] | None = None,
) -> dict[str, Any]:
    """查看本机供给侧常驻守护安装、运行状态与本地对账状态。"""
    pid = CLP.canonical_pool_id(pool_id)
    info = host_service_paths(pid, manager=manager)
    mgr = info["manager"]
    cfg_p: Path = info[{"launchd": "plist", "systemd": "unit_file", "schtasks": "launcher"}[mgr]]
    task = HW.status(info) if mgr == "schtasks" else dict(installed=cfg_p.exists(), running=False, state="未安装")
    installed = task["installed"]
    state_p = default_host_state_path(pid)
    lstate = ProviderLocalState(state_p, pid)
    now = util.now()
    report = lstate.drive_probe()
    if now - report.get("drive_checked_at", 0) > 3600:
        report = DriveSetup(pid).probe()
    cli_info = lstate.colab_cli()
    svc_colab_bin = _installed_service_colab_bin(cfg_p, mgr) if installed else None
    cached_colab_bin = lstate.colab_bin()
    target_colab_bin: str | None = None
    allow_probe = False
    same_bin = True
    if cli_probe is not None:
        allow_probe = True
    elif colab_bin:
        target_colab_bin = colab_bin
        allow_probe = True
        same_bin = cached_colab_bin is None or os.path.abspath(colab_bin) == os.path.abspath(cached_colab_bin)
    elif svc_colab_bin:
        target_colab_bin = svc_colab_bin
        allow_probe = True
        same_bin = cached_colab_bin is None or os.path.abspath(svc_colab_bin) == os.path.abspath(cached_colab_bin)
    elif cached_colab_bin:
        target_colab_bin = cached_colab_bin
        allow_probe = True
    elif not installed and cli_info is None:
        allow_probe = True
    need_cli_probe = allow_probe and (
        cli_probe is not None
        or bool(colab_bin)
        or not same_bin
        or cli_info is None
        or bool(cli_info.get("outdated"))
        or bool(cli_info.get("update_available"))
        or (now - float(cli_info.get("checked_at") or 0)) > 3600
    )
    if need_cli_probe:
        ver, lat = cli_probe() if cli_probe is not None else CC.probe_colab_cli_version(target_colab_bin)
        if ver or lat:
            prev_ver = (cli_info or {}).get("version") if same_bin else None
            prev_lat = (cli_info or {}).get("latest") if same_bin else None
            cli_info = CC.colab_cli_status(ver or prev_ver, latest=lat or prev_lat, checked_at=now)
    if installed and mgr != "schtasks":
        exec_fn = run_cmd or (lambda argv: subprocess.run(argv, capture_output=True, text=True))
        if mgr == "launchd":
            r = exec_fn(["launchctl", "print", f"{SV._domain()}/{info['label']}"])
            running = "state = running" in (r.stdout or "")
            detail = "running" if running else "stopped"
        else:
            r = exec_fn(["systemctl", "--user", "is-active", info["unit"]])
            detail = (r.stdout or "").strip() or "inactive"
            running = detail == "active"
        task.update(running=running, state=detail)
    return {
        "pool_id": pid,
        "manager": mgr,
        **report,
        "colab_cli": cli_info,
        "colab_cli_hint": CC.format_colab_cli_hint(cli_info),
        **task,
        "config_path": str(cfg_p),
        "log": str(info["log"]),
        "control_gen": lstate.control_gen(),
        "inflight_ops": len(lstate.inflight_items()),
        "managed_sessions": list(lstate.managed_sessions(identities_only=True).keys()),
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
        p.add_argument("--colab-auth", type=CR.normalize_colab_auth, default=None, metavar="{oauth2,adc}",
                       help="指定 google-colab-cli 认证方式（oauth2 或 adc，透传给 `colab --auth <MODE>`）")
        p.add_argument("--pool-root", default=None, help="共享池 Drive 根目录（如 labmon_pool）")

        p.add_argument("--offline-stop-s", type=int, default=HG.OFFLINE_STOP_S, help="全部控制链路失联后的止损等待秒数（最短 3600）")

    p_run = sub.add_parser("run", help="前台运行供给侧守护（先只读对账再接新单）")
    _add_common(p_run)
    p_run.add_argument("--token", default=None, help="Provider 令牌（推荐用 --token-file 或 LABMON_COLAB_HOST_TOKEN）")
    p_run.add_argument("--token-file", default=None, help="存放 Provider 令牌的文件（仅当前用户可读）")
    p_run.add_argument("--once", action="store_true", help="对账并执行一轮轮询后退出（调试用）")

    p_inst = sub.add_parser("install", help="安装为本机常驻守护（macOS launchd / Windows schtasks / Linux systemd --user）")
    _add_common(p_inst)
    p_inst.add_argument("--token", default=None, help="Provider 令牌（缺省读 LABMON_COLAB_HOST_TOKEN 或已有 token 文件）")
    p_inst.add_argument("--token-file", default=None, help="从文件读取 Provider 令牌")

    p_un = sub.add_parser("uninstall", help="卸载本机常驻守护")
    p_un.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")

    p_st = sub.add_parser("status", help="查看本机常驻守护状态与本地对账记录")
    p_st.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")
    p_st.add_argument("--colab-bin", default=None, help="google-colab-cli 路径（默认自动查找）")
    p_st.add_argument("--json", action="store_true", help="输出 JSON")

    p_tok = sub.add_parser("token", help="向看板颁发、轮换或撤销 Colab 池供给侧受限令牌（仅池主）")
    p_tok.add_argument("--pool", required=True, help="Colab 池标识，如 colab:<你的账号>")
    p_tok.add_argument("--rotate", action="store_true", help="轮换现有令牌")
    p_tok.add_argument("--revoke", action="store_true", help="撤销现有令牌")
    p_tok.add_argument("--save", action="store_true", help="颁发后将明文令牌保存到仅当前用户可读的本机默认 token 文件")

    a = ap.parse_args(argv)
    if a.sub in ("run", "install") and a.offline_stop_s <= 0:
        ap.error("失联止损时间必须为正数")
    try:
        pid = CLP.canonical_pool_id(a.pool)
    except CLP.ColabPoolError as exc:
        print(f"[labmon] {exc.msg}", file=sys.stderr)
        return 2

    try:
        return _host_action(a, pid)
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError) as exc:
        print(f"[labmon] 供给侧守护操作失败：{exc}", file=sys.stderr)
        return 3


def _host_action(a: argparse.Namespace, pid: str) -> int:
    if a.sub == "uninstall":
        res = uninstall_service(pid)
        print(f"[labmon] 已卸载 Colab 供给侧守护（{res['manager']}：{res['removed']}）")
        return 0
    if a.sub == "status":
        st = service_status(pid, colab_bin=a.colab_bin)
        if a.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            print("Drive", st["drive_scope_level"], st["drive_setup_code"])
            print(
                f"[labmon] Colab 供给侧守护 {pid}：{st['state']}（{st['manager']}，已安装={st['installed']}，"
                f"control_gen={st['control_gen']}，在途操作={st['inflight_ops']}，托管会话={len(st['managed_sessions'])}）；日志 {st['log']}"
            )
            if "task_name" in st:
                print(f"[labmon] 计划任务 {st['task_name']}，登录自启={st['autostart']}，PID={st['pid'] or '—'}")
            if st.get("colab_cli_hint"):
                print(f"[labmon] {st['colab_cli_hint']}")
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
            if dist._is_win():
                HW.save_token(tf, raw_tok)
            else:
                write_atomic(tf, raw_tok + "\n", mode=0o600)
            print(f"[labmon] 已为 {pid} 颁发供给侧令牌并保存至 {tf}（仅当前用户）")
        else:
            print(json.dumps(resp, ensure_ascii=False, indent=2))
        return 0

    urls, ca, srvs = _resolve_urls_and_ca(a.url, a.ca)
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
            # 未显式传 --url 时不写死 --url，运行时经 client.servers() 自动发现并保留逐入口 SSLContext（P2-06/盲区2）
            inst_urls = list(a.url) if a.url else []
            res = install_service(
                pool_id=pid, urls=inst_urls, token=tok, ca=ca,
                colab_bin=a.colab_bin, colab_config=a.colab_config, colab_auth=a.colab_auth,
                pool_root=a.pool_root, offline_stop_s=a.offline_stop_s,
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
    CC.configure_managed_proxy([urllib.parse.urlsplit(u).hostname or "" for u in urls])
    # 加锁后才读本池状态，避免另一个进程用旧快照覆盖新回执。
    with contextlib.ExitStack() as instance:
        try:
            instance.enter_context(_instance_lock(default_host_state_path(pid)))
        except OSError:
            _host_log("无法取得本池单实例锁，请检查已有守护和状态目录权限")
            return 3
        daemon = ColabHostDaemon(
            pool_id=pid, urls=urls, token=tok, ca=ca, servers=srvs or None, offline_stop_s=a.offline_stop_s,
            colab_bin=exe, colab_config=a.colab_config, colab_auth=a.colab_auth,
            pool_root=a.pool_root,
        )
        if dist._is_win() and os.environ.get(HW.SUPERVISED) == "1":
            pid_file = host_service_paths(pid)["pid_file"]
            write_atomic(pid_file, json.dumps([os.getpid(), osutil.win_proc_start_ft(os.getpid())]))
            instance.callback(pid_file.unlink, missing_ok=True)
        daemon._instance = instance
        return daemon.run_forever(once=bool(a.once))
