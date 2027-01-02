"""本机侧 Colab 中继上报 `labmon colab relay`（#577）：给只在内网、没有公网或边缘入口的看板用。

这里只做“本机拉取 + 经内网上报”这一层：
- 每轮在本机跑一次 `colab [--config P] [--auth A] exec [-s S] --timeout T`，经 stdin 把 labmon_ephemeral 里现成的函数
  （relay_probe 及其用到的采样、进程核对、日志增量读取）送进远端 kernel 跑一遍，取回一份 JSON；
- 取回的结果交给 labmon_ephemeral.EphemeralTracker：采样经注入的 _RemoteSampler，日志经 _LogTailer 按行解析，
  payload、滑窗与峰值、心跳重试、远程 stop、收尾与释放理由都只在 EphemeralTracker 一处；
- 上报经 client.call（本机 client.toml 与令牌、内网直连）；令牌不进 payload、不进 colab 命令行、不下发到远端；
- 远程 stop 时经 colab exec 调远端 relay_signal（与 attach 同一套核对与信号），释放实例改为本机 `colab stop`。
不做文件传输、代码同步或环境管理。
"""
from __future__ import annotations

import ast
import base64
import hashlib
import zlib
from pathlib import Path
import functools
import inspect
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import urllib.parse
from typing import TYPE_CHECKING, Any, Callable, Required, Sequence, TypedDict, Unpack, cast

from . import client
from . import colab_cli as CC
from .colab_cli import Runner as Runner
from . import ephemeral as EP
from . import labmon_agent as LA, labmon_ephemeral as LE, colab_vm_isolation as VI
from .worker import pure as WP

_BEGIN_MARK = "__LABMON_RELAY_JSON_BEGIN__"
_END_MARK = "__LABMON_RELAY_JSON_END__"

DEFAULT_PROBE_TIMEOUT = 30.0
ENV_CLEANUP_RESERVE_S = 5.0
FIRST_PROBE_TIMEOUT_MIN = 45.0
FIRST_PROBE_BACKOFF_S = CC.BACKOFF
FIRST_PROBE_RETRIES = len(CC.BACKOFF)
DEFAULT_MAX_PROBE_FAILS = 10
STOP_POLL_S = 1.0
MAX_LOG_CHUNK_BYTES = 64 * 1024
_RELAY_ENTRIES = ("relay_probe", "relay_signal")
_REMOTE_ENTRIES = _RELAY_ENTRIES + ("launch_detached", "launch_check", "guard_status", "guard_recovery")      # 供给端启动、保活与看门狗探测

_default_runner = CC.transport

if TYPE_CHECKING:
    class _TrackerArgs(TypedDict, total=False):
        """中继代填采样、释放与启动信息，其余参数透传给 EphemeralTracker。"""
        url: Required[str | Sequence[str]]
        token: Required[str]
        project: Required[str]
        job: str | None
        host_id: str | None
        instance_id: str | None
        label: str | None
        est_min: float | None
        gpus: list[int] | None
        sample_interval: float
        artifact_dir: str | None
        local_paths: list[str] | None
        ca: str | None
        unassign: bool
        unassign_delay: float
        fail_grace: float
        phase: str | None
        cu_rate: float | None
        push_timeout: float
        finish_timeout: float
        finish_budget: float
        finish_lock_wait: float
        degraded_timeout: float
        degraded_budget: float
        degraded_lock_wait: float
        on_stop: Callable[[], None] | None
        poster: Callable[[str, str, dict[str, Any]], tuple[int, dict[str, Any]]] | None

    class _TrackerOptions(_TrackerArgs, total=False):
        accel: str | None
        ttl_s: int | None

    class _ResolvedTrackerArgs(_TrackerArgs):
        ttl_s: int


class ProbeError(RuntimeError):
    """这一轮 colab exec 没拿到结果（连不上、超时、输出不全）。"""

    def __init__(self, message: str, kind: str = "other", *, before_exec: bool = False) -> None:
        super().__init__(message)
        self.kind = kind
        self.env_removed = False
        self.before_exec = before_exec
        self.next_retry_at = CC.kernel_retry(message) or 0.0
        self.probe = getattr(message, "probe", None) or CC.kernel_probe(message)

    def diagnostics(self, stage):
        if self.probe:
            return CC.probe_fields(self.probe)
        state = "submitted_unknown"
        cause = self.kind
        if self.before_exec:
            stage, state = "upload_env", "not_sent"
        elif cause == "guard_reply_invalid":
            stage, cause, state = "parse_reply", "invalid_reply", "reply_received"
        elif cause in ("stop_endpoint", "stop_missing", "unverified"):
            stage, state = "sessions" if cause == "unverified" else "ownership", "not_sent"
            cause = "identity_conflict" if cause == "stop_endpoint" else "unverified"
        elif cause in ("stop_identity", "stop_changed"):
            cause, state = "identity_conflict", "reply_received"
        elif cause in ("guard_request_invalid", "guard_state_unknown", "stop_guard_version"):
            cause, state = "invalid_reply", "reply_received"
        elif cause == "other":
            cause = "execution_error"
        return CC.probe_fields(dict(probe_stage=stage, probe_cause=cause, exec_state=state))


def _code_names(code: types.CodeType) -> list[str]:
    out = list(code.co_names)
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            out.extend(_code_names(c))
    return out


def _default_names(src: str) -> list[str]:
    """参数缺省值里引用的名字（如 block=ATTACH_LOG_READ_CHUNK）：它们在定义时求值，不在函数体的 co_names 里。"""
    fn = ast.parse(src).body[0]
    assert isinstance(fn, ast.FunctionDef)
    exprs = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d is not None]
    return [n.id for e in exprs for n in ast.walk(e) if isinstance(n, ast.Name)]


def _strip_docstrings(src: str) -> str:
    """去掉文档字符串与注释，少送一半字节（每轮都要经 colab exec 送一遍）。"""
    tree = ast.parse(src)
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            node.body = body[1:] or cast(list[ast.stmt], [ast.Pass()])
    return ast.unparse(tree)


@functools.lru_cache(maxsize=None)
def remote_source(entries: tuple[str, ...] = _RELAY_ENTRIES) -> str:
    """送到远端的源码：从 entries（缺省 relay_probe / relay_signal）出发，按引用自动收齐 labmon_ephemeral 里用到的函数、常量与模块。

    直接用 inspect.getsource 取现成实现，不另写一份；Python 3.8+ 标准库。
    """
    funcs: dict[str, str] = {}
    consts: dict[str, bool | int | float | str | re.Pattern] = {}
    mods: set[str] = set()

    def visit(name: str, *, prefer_mod: types.ModuleType | None = None) -> None:
        if name in funcs or name in consts or name in mods:
            return
        if name in ("detect_started_at", "parse_phase", "check_drive_mount"):
            obj = getattr(WP, name, None)
        elif prefer_mod is not None and hasattr(prefer_mod, name):
            obj = getattr(prefer_mod, name)
        else:
            obj = getattr(LE, name, None)
        if isinstance(obj, types.ModuleType):
            mods.add(name)
        elif inspect.isfunction(obj) and obj.__module__ in (LE.__name__, WP.__name__, VI.__name__, LA.__name__):
            raw = inspect.getsource(obj)
            funcs[name] = _strip_docstrings(raw)
            src_mod = sys.modules[obj.__module__]
            for n in _code_names(obj.__code__) + _default_names(raw):
                if src_mod is WP and isinstance(getattr(WP, n, None), types.ModuleType):
                    mods.add(n)
                else:
                    visit(n, prefer_mod=src_mod)
        elif isinstance(obj, (bool, int, float, str)) and name.isupper():
            consts[name] = obj
        elif isinstance(obj, re.Pattern) and name.isupper():      # 模块级预编译正则（如阶段行、进度行）按原样重编译
            consts[name] = obj
            mods.add("re")
        elif obj is not None and name not in ("Any", "Dict", "List", "Optional", "Sequence", "Tuple"):
            raise RuntimeError("远端源码不支持引用 {}（{}）".format(name, type(obj).__name__))

    if "guard_status" in entries:
        visit("_check_vram_zero", prefer_mod=LA)
        for helper in ("prepare_summary", "cancel_proven"):
            visit(helper, prefer_mod=VI)
    for entry in entries:
        visit(entry)
    head = ["from __future__ import annotations"]
    head += ["import {}".format(m) for m in sorted(mods)]
    head += ["from typing import Any, Dict, List, Optional, Sequence, Tuple"]
    head += ["{} = re.compile({!r}, {})".format(k, v.pattern, int(v.flags)) if isinstance(v, re.Pattern) else "{} = {!r}".format(k, v)
             for k, v in sorted(consts.items())]
    return "\n".join(head) + "\n\n\n" + "\n\n".join(funcs[k] for k in sorted(funcs))


def script_info(path):
    data = Path(path).read_bytes()
    return data, hashlib.sha256(data).hexdigest()


def guard_script_bytes() -> bytes:
    """远端只安装 guard.py，在校验前用隔离模块源码替换相对导入。"""
    path = Path(__file__).with_name("colab_vm_guard.py")
    source = path.read_text(encoding="utf-8")
    binding, = (node for node in ast.parse(source).body
                if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "colab_vm_isolation")
    lines = source.splitlines(keepends=True)
    lines[binding.lineno - 1:binding.end_lineno] = [path.with_name("colab_vm_isolation.py").read_text(encoding="utf-8")]
    return "".join(lines).encode("utf-8")


def guard_payload(payload, op_id):
    data = guard_script_bytes()
    sha = hashlib.sha256(data).hexdigest()
    fields = ("instance_id", "host_id", "worker_home", "lease_id", "attempt_id", "lease_gen", "idle_release_s",
              "job_id", "accel", "is_cpu_only", "high_mem", "ckpt_dir", "task_deadline_s", "require_drive_sync", "sync_mode",
              "guard_version", "submitted_by", "project", "jobs_name")
    return dict({key: payload.get(key) for key in fields}, vm_launch_op_id=op_id, sha=sha,
                encoded=base64.b64encode(zlib.compress(data, 9)).decode("ascii"))


def build_remote_py_source(entry: str, args: dict[str, Any]) -> str:
    """一次 colab exec 的 stdin：在私有命名空间里加载 entry 用到的那部分 remote_source 并调 entry(args)，结果夹在标记之间打印。

    全是 ASCII（非 ASCII 字符一律转义），不用 sys.argv，跑完删掉临时函数，不留在 kernel 的全局变量里。
    """
    if "recovery_token" in args or "env" in args or any(k in args for k in ("LABMON_TOKEN", "LABMON_AGENT_TOKEN")):
        raise ValueError("禁止在远端源码中传入环境变量")
    if entry not in _REMOTE_ENTRIES:
        raise ValueError("未知的远端入口：{}".format(entry))
    source = remote_source((entry,))
    if entry == "guard_status" and args.get("compat_cancel"):
        if args.get("drive_action") != "cancel_prepare" or args.get("claim") or args.get("limit"):
            raise ProbeError("兼容请求仅可撤销准备", "guard_request_invalid")
        encoded = base64.b64encode(zlib.compress(guard_script_bytes(), 9)).decode("ascii")
        source += f"\n_COMPAT_GUARD = {encoded!r}\n"
    return (
        "def _labmon_relay(src, entry, args):\n"
        "    import json\n"
        "    ns = {'__name__': '_labmon_relay'}\n"
        "    exec(compile(src, '<labmon-relay>', 'exec'), ns)\n"
        "    out = ns[entry](json.loads(args))\n"
        "    print(%r)\n"
        "    print(json.dumps(out, ensure_ascii=True))\n"
        "    print(%r)\n"
        "_labmon_relay(%s, %s, %s)\n"
        "del _labmon_relay\n"
    ) % (_BEGIN_MARK, _END_MARK, ascii(source), ascii(entry), ascii(json.dumps(args, ensure_ascii=True)))


COLAB_AUTH_MODES = ("oauth2", "adc")


def normalize_colab_auth(colab_auth: str | None) -> str | None:
    """校验并归一化 --colab-auth 取值（唯一实现）；None/空串表示不传走上游默认。"""
    if colab_auth is None:
        return None
    if not isinstance(colab_auth, str):
        raise ValueError(f"--colab-auth 必须为字符串：{colab_auth!r}")
    norm = colab_auth.strip().lower()
    if not norm:
        return None
    if norm not in COLAB_AUTH_MODES:
        raise ValueError(f"不支持的 --colab-auth 取值：{colab_auth!r}（仅支持 oauth2 或 adc）")
    return norm


def build_colab_argv(
    colab_bin: str,
    subcmd: str,
    *,
    colab_config: str | None = None,
    colab_auth: str | None = None,
    server: str | None = None,
    extra_args: Sequence[str] | None = None,
) -> list[str]:
    """google-colab-cli 的参数：--config 与 --auth 是全局选项放子命令前，-s 是子命令选项放子命令后；不经 shell。"""
    argv = [colab_bin]
    if colab_config:
        argv.extend(["--config", colab_config])
    auth = normalize_colab_auth(colab_auth)
    if auth:
        argv.extend(["--auth", auth])
    argv.append(subcmd)
    if server:
        argv.extend(["-s", server])
    if extra_args:
        argv.extend(extra_args)
    return argv


def parse_marked_json(text: str) -> dict[str, Any]:
    """从 colab exec 输出里去掉 ANSI 与前后杂音，取标记之间的 JSON 对象。"""
    clean = CC.strip_traceback_frames(text)
    s_idx = clean.rfind(_BEGIN_MARK)
    if s_idx < 0:
        raise ProbeError("远端输出缺少结果标记", "guard_reply_invalid")
    e_idx = clean.find(_END_MARK, s_idx + len(_BEGIN_MARK))
    if e_idx < 0:
        raise ProbeError("远端输出不完整（缺少结束标记）", "guard_reply_invalid")
    try:
        obj = json.loads(clean[s_idx + len(_BEGIN_MARK):e_idx].strip())
    except ValueError:
        raise ProbeError("远端 JSON 解析失败", "guard_reply_invalid") from None
    if not isinstance(obj, dict):
        raise ProbeError("远端返回结果须为 JSON 对象", "guard_reply_invalid")
    return obj


def _upload_env(runner: Runner, argv: list[str], env: dict, timeout: float) -> None:
    """真实通道只经管道传给隔离解释器，保留自定义 runner 的文件上传契约。"""
    if CC.uses_transport(runner):
        rc, out, err = CC.colab(runner, argv, timeout, json.dumps(env))
    else:
        fd, path = tempfile.mkstemp(prefix=".labmon_env_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(env, stream)
            rc, out, err = CC.colab(runner, [*argv[:-1], path, argv[-1]], timeout, deadline=time.monotonic() + timeout)
        finally:
            os.unlink(path)
    if rc:
        detail = err + "\n" + out
        kind = "timeout" if err.strip() == "timeout" else CC.classify_error(detail, command="upload")
        raise ProbeError("colab upload " + CC.failure_summary(detail, kind), kind, before_exec=True)


def _exec_result(rc, out, err, env):
    if rc:
        if CC.kernel_retry(err) is not None:
            raise ProbeError(err, "kernel_blocked", before_exec=CC.kernel_budget_wait(getattr(err, "probe", {})))
        detail = err + "\n" + out
        timed_out = err.strip() == "timeout" or "no message from the kernel" in detail.lower()
        kind = "timeout" if timed_out else CC.classify_error(detail, command="exec")
        failure = ProbeError(f"colab exec 退出码 {rc}，" + CC.failure_summary(detail, kind), kind)
        failure.probe = getattr(err, "probe", {})
        raise failure
    result = parse_marked_json(out + "\n" + err)
    if env and any(value and value in str(result) for k, value in env.items() if k.endswith("_TOKEN")):
        raise ProbeError("远端返回含敏感信息，已丢弃")
    return result


def exec_source_with_env(
    runner: Runner,
    colab_bin: str,
    build_source: Callable[[str | None], str],
    *,
    env: dict[str, str] | None = None,
    entry: str = "",
    colab_config: str | None = None,
    colab_auth: str | None = None,
    server: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    idle_timeout: float | None = None,
    wait: Callable[[float], None] = time.sleep,
    deadline: float | None = None,
    on_step: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """经一次性临时文件安全通道（#1168）向 Colab VM 传递敏感环境变量并执行远端 Python 源码。

    - 令牌绝不进 colab 命令行与远端源码文本；
    - 上传后在远端读后即删，若执行异常或回包丢失则在 finally 补删远端临时文件；
    - 校验远端标记 JSON 绝不回显任何 *_TOKEN 字段值。
    """
    auth = normalize_colab_auth(colab_auth)
    drive = entry in ("drive_sync", "drive_check")
    deadline = deadline if deadline is not None else time.monotonic() + timeout + (0 if drive else 5)
    work_until = deadline - (ENV_CLEANUP_RESERVE_S if drive and env else 0)
    remote_path = "/content/.labmon_env_" + secrets.token_hex(16) if env else None

    def exec_args(limit):
        # CLI 按本次执行的内核消息重置空闲计时，外层进程始终受总截止时间约束。
        if idle_timeout is not None:
            limit = min(limit, idle_timeout)
        seconds = str(max(1, math.floor(limit))) if drive else f"{limit:g}"
        return build_colab_argv(colab_bin, "exec", colab_config=colab_config, colab_auth=auth, server=server,
                                extra_args=["--timeout", seconds])

    def checked_source(argv):
        source = build_source(remote_path)
        for k, v in (env or {}).items():
            if k.endswith("_TOKEN") and v and (v in str(argv) or v in source):
                raise ProbeError("启动参数含敏感信息，已拒绝发送")
        return source

    def remove_env(path):
        # 上传部分成功、启动请求未到达或回包丢失时只补删文件，绝不重放启动。
        cleanup = f"import os\ntry: os.unlink({path!r})\nexcept FileNotFoundError: pass"
        try:
            if on_step:
                on_step("cleanup")
            limit = min(15.0, deadline - time.monotonic()) if drive else min(15.0, timeout)
            if CC.uses_transport(runner):
                remove = build_colab_argv(colab_bin, "remove_env", colab_config=colab_config, colab_auth=auth, server=server)
                rc, _, _ = CC.colab(runner, [*remove, path], limit)
            else:
                rc, _, _ = CC.colab(runner, exec_args(limit), limit, cleanup)
        except (OSError, subprocess.SubprocessError):
            rc = -1
        return rc

    argv = exec_args(timeout)
    source = checked_source(argv)
    with CC.session_guard(colab_config, server, deadline=work_until):
        if drive and work_until - time.monotonic() < 1:
            raise ProbeError("同步已超时", "timeout")
        uploading = bool(remote_path and env)
        failure = None
        try:
            if remote_path and env:
                if on_step:
                    on_step("upload")
                upload = build_colab_argv(colab_bin, "upload_env" if CC.uses_transport(runner) else "upload",
                                          colab_config=colab_config, colab_auth=auth, server=server)
                _upload_env(runner, [*upload, remote_path], env, min(20, timeout, work_until - time.monotonic()))
                uploading = False
            if drive:
                # 上传后按总剩余时间重算 VM 和外层进程的预算。
                timeout = min(timeout, work_until - time.monotonic())
                if timeout < 1:
                    raise ProbeError("同步已超时", "timeout")
                argv = exec_args(timeout)
                if env:
                    source = checked_source(argv)
                if on_step:
                    on_step("exec")
                work_until = min(work_until, time.monotonic() + timeout)
            total_timeout = timeout if drive else timeout + 5
            rc, out, err = CC.colab(runner, argv, total_timeout, source, entry=entry, wait=wait, deadline=work_until)
            result = _exec_result(rc, out, err, env)
            if not result.get("error"):
                remote_path = None
            return result
        except ProbeError as exc:
            failure = exc
            raise
        except (OSError, subprocess.SubprocessError) as exc:
            command = "upload" if uploading else "exec"
            kind = ("timeout" if isinstance(exc, (subprocess.TimeoutExpired, TimeoutError))
                    else CC.classify_error(str(exc), command=command))
            failure = ProbeError(f"colab {command} " + CC.failure_summary(str(exc), kind), kind, before_exec=uploading)
            raise failure from None
        finally:
            if remote_path:
                rc = remove_env(remote_path)
                if failure is not None:
                    failure.env_removed = rc == 0
                if rc:
                    print("[labmon] 无法确认远端临时凭据已删除，请核对会话并撤销相关令牌", file=sys.stderr)


def _recovery_url(value):
    url = urllib.parse.urlsplit(value)
    return url.scheme == "https" and url.hostname and not url.username and not url.query and not url.fragment


def exec_recovery(runner, colab_bin, job, *, colab_config=None, colab_auth=None, deadline=None):
    """CLI 的 stdin 是内核源码，可能留在输入历史。只传一次性掩码处理过的字节。"""
    from .colab_vm_guard import RECOVERY_REQUEST
    name = job["session_name"]
    argv = build_colab_argv(colab_bin, "exec", colab_config=colab_config, colab_auth=colab_auth,
                            server=name, extra_args=["--timeout", "30"])
    args = {key: job[key] for key in RECOVERY_REQUEST}

    def send():
        source = build_remote_py_source("guard_recovery", args)
        rc, out, _ = CC.colab(runner, argv, 35, source, entry="guard_recovery", deadline=deadline)
        if rc:
            raise ProbeError("远端恢复执行失败")
        return parse_marked_json(out)

    try:
        with CC.session_guard(colab_config, name, deadline=deadline):
            if job.get("phase") == "cancel_probe":
                args["cancel_probe_id"] = job["cancel_probe_id"]
                return send()
            if job.get("phase") == "probe_pending":
                return send()
            if not _recovery_url(job["board_url"]):
                raise ValueError()
            token = job["recovery_token"].encode("ascii")
            args["pad_size"] = len(token)
            pad = bytes.fromhex(send()["pad"])
            if not token or len(pad) != len(token):
                raise ValueError()
            del args["pad_size"]
            args.update(masked=bytes(a ^ b for a, b in zip(token, pad)).hex(), board_url=job["board_url"], pool_id=job["pool_id"])
            reply = send()
            return {k: reply.get(k) for k in ("started", "pid", "starttime")}
    except (KeyError, OSError, ValueError, subprocess.SubprocessError, ProbeError):
        raise ProbeError("无法确认恢复进程") from None


def exec_remote(
    runner: Runner,
    colab_bin: str,
    entry: str,
    args: dict[str, Any],
    *,
    colab_config: str | None = None,
    colab_auth: str | None = None,
    server: str | None = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    wait: Callable[[float], None] = time.sleep,
    deadline: float | None = None,
) -> dict[str, Any]:
    """经一次短 `colab [--config P] [--auth A] exec [-s S] --timeout T` 在远端跑 labmon_ephemeral 的 entry(args)，取回 JSON（relay 与 launch 共用，#675）。"""
    env = None
    call_args = args
    if entry == "launch_detached":
        call_args = args.copy()
        env = call_args.pop("env", None)

    def _build(remote_path: str | None) -> str:
        cur = call_args.copy()
        if remote_path:
            cur["env_path"] = remote_path
        return build_remote_py_source(entry, cur)

    return exec_source_with_env(
        runner,
        colab_bin,
        _build,
        env=env,
        entry="" if args.get("compat_cancel") or args.get("claim") or args.get("limit") or args.get("drive_action") == "failed" else entry,
        colab_config=colab_config,
        colab_auth=colab_auth,
        server=server,
        timeout=timeout,
        wait=wait,
        deadline=deadline,
    )


def post_via_client(url: str, token: str, payload: dict[str, Any], timeout: float = LE.DEFAULT_PUSH_TIMEOUT) -> tuple[int, dict[str, Any]]:
    """EphemeralTracker 的 poster：经 client.call 内网直连 POST /api/ephemeral/push。

    url 是 tracker 轮到的那个 client.toml 入口（只发这一个，换入口与墙钟上限由 EphemeralTracker.heartbeat 管）；
    token 不用：私有 CA 与令牌由 client 从本机 client.toml / client.token 取。
    """
    try:
        return 200, client.call("POST", "/api/ephemeral/push", payload, timeout=max(0.5, float(timeout)), patience=0, only=url)
    except client.Failed as exc:
        return exc.code, exc.data if isinstance(exc.data, dict) else {"error": exc.msg}
    except client.Unreachable as exc:
        return 0, {"error": str(exc)}


class _RemoteSampler:
    """按 LocalSampler 的接口交出最近一次远端探测的结果；CPU 占用仍用 _CpuSampler 按远端单调时钟差分。"""

    def __init__(self, data: dict[str, Any]) -> None:
        self._data: dict[str, Any] = data
        self._cpu = LE._CpuSampler(raw=data.get("cpu") or {}, now_mono=data.get("mono"))
        self._cpu_pct: float | None = None

    def update(self, data: dict[str, Any]) -> None:
        self._data = data
        self._cpu_pct = self._cpu.sample(now_mono=data.get("mono"), raw=data.get("cpu") or {})

    def gpus(self) -> list[dict[str, Any]] | None:
        if self._data.get("gpus") is None:
            return None
        return [dict(g) for g in self._data.get("gpus") or [] if isinstance(g, dict)]

    def cpu_pct(self) -> float | None:
        return self._cpu_pct

    def cpu_count(self) -> float | None:
        return self._data.get("cpu_count")

    def mem(self) -> dict[str, float] | None:
        m = self._data.get("mem")
        return dict(m) if isinstance(m, dict) else None

    def storage(self, drive_root: str | None, local_paths: list[str] | None) -> list[dict[str, Any]]:
        return [dict(s) for s in self._data.get("storage") or [] if isinstance(s, dict)]


def _log_result(data: dict[str, Any]) -> tuple[tuple[int, int], int, bytes, bool] | None:
    import base64
    raw = data.get("log")
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    inode, off, b64, reset = raw
    return (int(inode[0]), int(inode[1])), int(off), base64.b64decode(b64 or ""), bool(reset)


def resolve_ttl_s(interval: float, probe_timeout: float, ttl_s: int | None = None) -> int:
    """计算 relay 实际生效的 ttl_s（唯一实现）：显式传入时尊重用户值，缺省按 interval 与 probe_timeout 自动保底（上限 TTL_MAX）。"""
    if ttl_s is not None:
        return int(ttl_s)
    iv = max(5.0, float(interval))
    pt = max(1.0, float(probe_timeout))
    auto = int(math.ceil(3.0 * (iv + pt) + 30.0))
    return max(EP.TTL_DEFAULT, min(EP.TTL_MAX, auto))


class ColabRelay:
    """一台远端 Colab 的中继：每轮一次 colab exec 探测，结果交给 EphemeralTracker 上报。"""

    def __init__(
        self,
        *,
        colab_bin: str = "colab",
        colab_config: str | None = None,
        colab_auth: str | None = None,
        server: str | None = None,
        pid: int | None = None,
        log_path: str | None = None,
        drive_root: str | None = None,
        interval: float = LE.DEFAULT_INTERVAL,
        grace_s: float = LE.DEFAULT_GRACE,
        probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
        max_probe_fails: int = DEFAULT_MAX_PROBE_FAILS,
        runner: Runner | None = None,
    ) -> None:
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0):
            raise ValueError("--pid 必须为正整数")
        if isinstance(max_probe_fails, bool) or not isinstance(max_probe_fails, int) or max_probe_fails < 0:
            raise ValueError("--max-probe-fails 必须为非负整数")
        self.colab_bin = colab_bin
        self.colab_config = colab_config
        self.colab_auth = normalize_colab_auth(colab_auth)
        self.server = server
        self.pid = pid
        self.log_path = log_path
        self.drive_root = drive_root
        self.interval = max(5.0, float(interval))
        self.grace_s = LE._validate_nonneg_seconds(grace_s, "grace")
        self.probe_timeout = max(1.0, float(probe_timeout))
        self.max_probe_fails = max_probe_fails
        self._runner: Runner = _default_runner if runner is None else runner
        self.starttime: int | None = None
        self.tailer = LE._LogTailer(log_path) if log_path else None
        self.wake = threading.Event()
        self.local_sig = 0
        self.sync = EP.PeriodicSync(colab_bin, colab_config=colab_config, colab_auth=self.colab_auth)     # 中继不跑 keepalive，余额同样每 15 分钟顺带同步（#700）

    # ---- colab exec 一层 ----
    def call_remote(self, entry: str, args: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        eff = self.probe_timeout if timeout is None else max(1.0, float(timeout))
        return exec_remote(self._runner, self.colab_bin, entry, args, colab_config=self.colab_config,
                           colab_auth=self.colab_auth, server=self.server, timeout=eff, wait=self._backoff)

    def _backoff(self, delay: float) -> None:
        self._wait(delay)
        if self.local_sig:
            raise ProbeError("本机中断")

    def probe(self, *, first: bool = False, pgid: int | None = None) -> dict[str, Any]:
        args: dict[str, Any] = {"first": first, "drive_root": self.drive_root, "pid": self.pid,
                                "starttime": self.starttime, "pgid": pgid}
        if self.tailer is not None:
            args["log"] = self.log_path
            args.update(self.tailer.read_args(first=first))
            args["max_bytes"] = None if first else MAX_LOG_CHUNK_BYTES
        timeout = max(self.probe_timeout, FIRST_PROBE_TIMEOUT_MIN) if first else self.probe_timeout
        return self.call_remote("relay_probe", args, timeout=timeout)

    def release_vm(self) -> None:
        """释放远端实例：本机 colab [--config P] [--auth A] stop [-s S]（EphemeralTracker 的 releaser）。"""
        argv = build_colab_argv(self.colab_bin, "stop", colab_config=self.colab_config,
                                colab_auth=self.colab_auth, server=self.server)
        try:
            rc, out, err = CC.colab(self._runner, argv, max(30.0, self.probe_timeout),
                                    deadline=time.monotonic() + max(30.0, self.probe_timeout), idempotent=True)
        except (OSError, subprocess.SubprocessError) as exc:
            print("[labmon-colab-relay] 本机执行 colab stop 失败：{}".format(CC.diagnostic(str(exc))), file=sys.stderr, flush=True)
            return
        if rc == 0:
            print("[labmon-colab-relay] 已经本机 colab stop 释放远端实例", file=sys.stderr, flush=True)
        else:
            msg = CC.diagnostic(err or out)
            print("[labmon-colab-relay] colab stop 返回 {}：{}".format(rc, msg or "无输出"), file=sys.stderr, flush=True)

    # ---- 主循环 ----
    def _wait(self, sec: float) -> None:
        self.wake.wait(timeout=sec)
        self.wake.clear()

    def _ingest(self, tracker: LE.EphemeralTracker, sampler: _RemoteSampler, data: dict[str, Any]) -> bool:
        """吃进一轮探测：日志行交给 tracker；目标还在跑才采样（退出后的 0% 不进运行期均值）。返回目标是否还在。"""
        if self.tailer is not None:
            self.tailer.apply(_log_result(data), tracker)
        alive = self.pid is None or bool(data.get("alive"))
        if alive:
            sampler.update(data)
            tracker._sample_once()
        return alive

    def _pull_log(self, tracker: LE.EphemeralTracker, pgid: int | None = None) -> None:
        """收尾前补拉一次远端日志增量再冲掉半行：停止期间（含 --grace 0）写出的进度与尾行不丢。"""
        if self.tailer is None:
            return
        try:
            self.tailer.apply(_log_result(self.probe(pgid=pgid)), tracker)
        except ProbeError as exc:
            print("[labmon-colab-relay] 收尾补拉日志失败：{}".format(exc), file=sys.stderr, flush=True)
        self.tailer.flush(tracker)

    def _stop_target(self, tracker: LE.EphemeralTracker) -> int:
        """看板远程 stop：与 attach 同序，先 SIGTERM，等 grace 秒，还在就 SIGKILL（对进程组只清残留），补拉日志后收尾释放。"""
        force = False
        pgid: int | None = None
        if self.pid is not None:
            print("[labmon-colab-relay] 收到看板远程停止，向远端 PID {} 发 SIGTERM（宽限 {:g} 秒）".format(self.pid, self.grace_s),
                  file=sys.stderr, flush=True)
            try:
                pgid = self.call_remote("relay_signal", {"pid": self.pid, "starttime": self.starttime, "sig": "TERM"}).get("pgid")
            except ProbeError as exc:
                print("[labmon-colab-relay] 发 SIGTERM 失败：{}".format(exc), file=sys.stderr, flush=True)
            alive = True
            deadline = time.monotonic() + self.grace_s
            while time.monotonic() < deadline:
                self._wait(min(STOP_POLL_S, max(0.0, deadline - time.monotonic())))
                try:
                    data = self.probe(pgid=pgid)
                except ProbeError:
                    continue
                if self.tailer is not None:
                    self.tailer.apply(_log_result(data), tracker)
                alive = bool(data.get("alive"))
                if not alive:
                    break
            if alive:
                try:
                    self.call_remote("relay_signal", {"pid": self.pid, "starttime": self.starttime, "sig": "KILL", "pgid": pgid})
                    force = True
                except ProbeError as exc:
                    print("[labmon-colab-relay] 发 SIGKILL 失败：{}".format(exc), file=sys.stderr, flush=True)
        self._pull_log(tracker, pgid)
        rc = 137 if force else 143
        tracker.finish(ok=False, rc=rc)
        return rc

    def _detach(self) -> int:
        print("[labmon-colab-relay] 收到本机中断，已脱离中继（未停远端进程，也未释放实例）", file=sys.stderr, flush=True)
        return 128 + abs(self.local_sig)

    def run(self, **tracker_kw: Unpack[_TrackerOptions]) -> int:
        """首轮探测并建 tracker，之后每 interval 秒探测一次并上报，直到目标退出、远程 stop、本机中断或连续探测失败。

        本机 SIGINT/SIGTERM 只脱离：任何会停远端进程或释放实例的分支之前都先看一眼（同 attach，停止已发出后不再脱离）。
        """
        def _on_sig(signum: int, _frame: types.FrameType | None) -> None:
            self.local_sig = signum
            self.wake.set()

        is_main = threading.current_thread() is threading.main_thread()
        prev = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) if is_main else None
        if is_main:
            signal.signal(signal.SIGTERM, _on_sig)
            signal.signal(signal.SIGINT, _on_sig)
        try:
            while not self.local_sig:
                try:
                    tracker, sampler, first = start(self, **tracker_kw)
                    break
                except ProbeError as exc:
                    if self.local_sig:
                        return self._detach()
                    if exc.kind != "offline":
                        raise
                    print("[labmon-colab-relay] 本机离线，等待网络恢复", file=sys.stderr)
                    self._wait(self.interval)
            else:
                return self._detach()
            if self.local_sig:
                return self._detach()
            print("[labmon-colab-relay] 已启动（project={}，job={}，host_id={}，instance_id={}{}，ttl={}s；令牌只在本机）".format(
                tracker.project, tracker.job_id, tracker.host_id, tracker.instance_id,
                "，pid={}".format(self.pid) if self.pid else "", tracker.ttl_s),
                file=sys.stderr, flush=True)
            data, fails = first, 0
            while True:
                if not self._ingest(tracker, sampler, data):   # 首轮与后续轮次同一个“目标已退出”分支
                    if self.tailer is not None:
                        self.tailer.flush(tracker)
                    assert self.pid is not None
                    return LE._finish_attached_exit(tracker, self.pid, kind="远端进程", flag="--stop-vm")
                code, body = tracker.heartbeat()
                if self.local_sig:
                    return self._detach()
                if tracker._is_non_retryable_4xx(code, body):
                    return 3
                if tracker.stop_requested:
                    return self._stop_target(tracker)
                while True:
                    self._wait(self.interval)
                    if self.local_sig:
                        return self._detach()
                    try:
                        data = self.probe()
                        fails = 0
                        self.sync.tick()
                        break
                    except ProbeError as exc:
                        if self.local_sig:
                            return self._detach()
                        if exc.kind == "reclaimed":
                            print("[labmon-colab-relay] 会话已回收，退出中继", file=sys.stderr)
                            return 3
                        if exc.kind == "offline":
                            print("[labmon-colab-relay] 本机离线，等待网络恢复", file=sys.stderr)
                            continue
                        fails += 1
                        print("[labmon-colab-relay] 本轮远端探测失败（连续第 {} 次）：{}".format(fails, exc), file=sys.stderr, flush=True)
                        if self.max_probe_fails and fails >= self.max_probe_fails:
                            print("[labmon-colab-relay] 连续探测失败已达 {} 次，退出中继（不报终态，看板按 ttl_s 判断连）".format(fails),
                                  file=sys.stderr, flush=True)
                            return 3
                if self.local_sig:                              # 探测期间收到的中断：先脱离，不进收尾与释放
                    return self._detach()
        finally:
            if prev is not None:
                signal.signal(signal.SIGTERM, prev[0])
                signal.signal(signal.SIGINT, prev[1])


def start(relay: ColabRelay, **tracker_kw: Unpack[_TrackerOptions]) -> tuple[LE.EphemeralTracker, _RemoteSampler, dict[str, Any]]:
    """首轮探测（核对云盘挂载、目标进程，取实例启动时刻与硬件），再按远端结果建 EphemeralTracker。

    首轮遇到瞬时 ProbeError 按短退避重试（不重试远端明确返回的 error，如目标不存在/云盘未挂）。
    远端核对不过抛 RuntimeError（同 attach），colab exec 连续不通抛 ProbeError。
    """
    first = relay.probe(first=True)
    if first.get("error"):
        raise RuntimeError(str(first["error"]))
    relay.starttime = first.get("starttime")
    offset = time.time() - float(first.get("now") or time.time())
    sampler = _RemoteSampler(first)
    accel = tracker_kw.pop("accel", None) or first.get("accel")
    explicit_iid = tracker_kw.get("instance_id")
    if isinstance(explicit_iid, str) and explicit_iid.strip():
        tracker_kw["instance_id"] = explicit_iid.strip()
    else:
        tracker_kw["instance_id"] = LE.boot_instance_id(
            first.get("boot_id"), pid=relay.pid, starttime=relay.starttime,
        )
    tracker_kw["ttl_s"] = resolve_ttl_s(relay.interval, relay.probe_timeout, tracker_kw.get("ttl_s"))
    tracker = LE.EphemeralTracker(
        sampler=sampler,
        releaser=relay.release_vm,
        drive_root=relay.drive_root,
        allow_unmounted=True,                       # 挂载已在远端首轮核对过
        interval=relay.interval,
        started_at=float(first["started_at"]) + offset if first.get("started_at") is not None else None,
        start_wait=0.0,
        accel=accel,
        # accel 已弹出，ttl_s 已由 resolve_ttl_s 补齐。
        **cast("_ResolvedTrackerArgs", tracker_kw),
    )
    return tracker, sampler, first


def relay_cli(
    *,
    project: str,
    job: str,
    pid: int | None = None,
    log_path: str | None = None,
    host_id: str | None = None,
    instance_id: str | None = None,
    label: str | None = None,
    est_min: float | None = None,
    gpus: str | None = None,
    interval: float = LE.DEFAULT_INTERVAL,
    ttl_s: int | None = None,
    grace_s: float = LE.DEFAULT_GRACE,
    drive_root: str | None = None,
    artifact_dir: str | None = None,
    accel: str | None = None,
    cu_rate: float | None = None,
    phase: str | None = None,
    colab_bin: str | None = None,
    colab_config: str | None = None,
    colab_auth: str | None = None,
    server: str | None = None,
    stop_vm: bool = False,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    max_probe_fails: int = DEFAULT_MAX_PROBE_FAILS,
    runner: Runner | None = None,
) -> int:
    """`labmon colab relay` 入口。退出码：0 目标退出已收尾；143/137 远程停止；2 参数或远端核对不过；3 连不上远端或看板拒收；130/143 本机中断脱离。"""
    try:
        exe = EP.find_colab_bin(colab_bin)
    except FileNotFoundError as exc:
        print("[labmon] {}".format(exc), file=sys.stderr)
        return 3
    try:
        parsed_gpus = LE._parse_gpus(gpus)
        relay = ColabRelay(
            colab_bin=exe, colab_config=colab_config, colab_auth=colab_auth, server=server, pid=pid, log_path=log_path,
            drive_root=drive_root, interval=interval, grace_s=grace_s, probe_timeout=probe_timeout,
            max_probe_fails=max_probe_fails, runner=runner,
        )
        srvs = client.servers()
    except (ValueError, client.config.ConfigError) as exc:
        print("[labmon] 参数无效：{}".format(exc), file=sys.stderr)
        return 2
    try:
        return relay.run(
            url=[s["url"] for s in srvs], token="", poster=post_via_client, project=project, job=job,
            host_id=host_id, instance_id=instance_id, label=label, est_min=est_min, gpus=parsed_gpus,
            ttl_s=ttl_s, artifact_dir=artifact_dir, accel=accel, cu_rate=cu_rate, phase=phase, unassign=stop_vm,
        )
    except ProbeError as exc:
        print("[labmon] 首轮远端探测失败：{}".format(exc), file=sys.stderr)
        return 3
    except (RuntimeError, ValueError) as exc:
        print("[labmon] {}".format(exc), file=sys.stderr)
        return 2
