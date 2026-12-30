#!/usr/bin/env python3
"""labmon 出站 HTTPS Agent 客户端（Python 3.8+ 标准库，零第三方依赖，#402）。

免入站 SSH 接入常驻主机（个人电脑 macOS/Linux/Windows 与实验室固定服务器）：
- 主动出站连看板（直连不走代理，支持自定义 CA 与多看板地址主备切换）；
- 携带绑定单台 host_id 的受限主机令牌（lma_...），明文绝不打印或写日志；
- 仅执行硬编码白名单结构化控制动作（shell=False），绝不开放任意远程 shell；
- 自动拉取 main 上已提交的 worker_bundle 与 probe.py 热更新，休眠/断网指数退避重连；
- 内置 macOS launchd、Linux systemd --user 与原生 Windows Task Scheduler 无弹窗常驻安装/卸载命令。

用法：
    export LABMON_AGENT_TOKEN='lma_...'
    python3 labmon_agent.py run --url https://board.example.com --host mac-dev
    python3 labmon_agent.py install --url https://board.example.com --host mac-dev
    python3 labmon_agent.py uninstall --host mac-dev
"""
from __future__ import annotations

import argparse
import base64
import contextlib
import csv
import gzip
import hashlib
import http.client
import io
import json
import locale
import os
import plistlib
import queue
import random
import re
import shlex
import shutil
import signal
import ssl
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover — Windows 兼容回退
    fcntl = None  # type: ignore[assignment]

AGENT_VERSION = "2"
_amd = None  # 单文件注入点
DEFAULT_DATA_ROOT = "~/.local/share/labmon/work"
DEFAULT_INTERVAL = 15
POLL_TIMEOUT_S = 25
START_CHECK_S = 3
START_WAIT_S = 20       # 有旧 worker 时最多等多久让它把 worker.pid 交给新 worker（#686；看板侧 agent.START_TIMEOUT_S 留出这段）
LS_PID_RE = re.compile(r"^worker：运行中 PID (\d+)")
ALIVE_CHECK_S = 60      # 状态过期时至多隔多久核实一次 worker 进程在不在（#599）
SYNC_GZIP_THRESHOLD = 64 * 1024    # 请求体超过 64 KiB 时自动启用 gzip 压缩传输
SYNC_MIN_BATCH_BYTES = 16 * 1024   # 增量 JSONL 最小批次字节预算（16 KiB）
PUT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

ONLINE_MARK = "LABMON_ONLINE"
DEFAULT_EPHEMERAL_TTL = 180
DEFAULT_HANDOVER_GRACE = 600.0
DEFAULT_STOP_GRACE = 15.0
MAX_RUN_S = 24 * 3600

# 队列编辑与受限日志操作统一委托唯一实现 worker/ops.py（#690 U6 / #725）
_QUEUE_OPS = frozenset({
    "queue_ls",
    "queue_add",
    "queue_rm",
    "queue_reorder",
    "queue_extract",
    "queue_par",
    "queue_read_env",
    "queue_new",
    "queue_rollback_new",
    "queue_kill",
    "queue_retry",
    "job_log",
})

# 双向硬编码白名单：绝不接受任意 shell 命令或远端脚本代码
ALLOWED_OPS = frozenset({
    "ping",
    "probe_now",
    "worker_start",
    "worker_stop",
    "worker_cmd",
    "override",
    "reset_hist",
    "clear_stopped",
    "clear_overrides",
    "project_init",
    "queue_ls",
    "queue_add",
    "queue_rm",
    "queue_reorder",
    "queue_extract",
    "queue_par",
    "queue_read_env",
    "queue_new",
    "queue_rollback_new",
    "queue_kill",
    "queue_retry",
    "job_log",
    "project_worker_state",
    "sync_put",
})

# 仅对 colab_pool 托管临时 Agent 开放的热卡租约白名单（常驻 LabmonAgent 绝不接受，#1171）
COLAB_POOL_OPS = frozenset({
    "pool_lease_start",
    "pool_lease_reset",
})
_ATTEMPT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
_VRAM_ZERO_MAX_MB = 0.0
DEFAULT_RELEASE_CONFIRM_S = 120.0

ALLOWED_WORKER_SUBS = frozenset({"ls", "add", "rm", "limit", "fit", "clean"})
ALLOWED_OVERRIDE_ACTIONS = frozenset({"add", "rm"})
ALLOWED_OVERRIDE_KINDS = frozenset({"pause", "focus", "drain", "guest", "deadline", "crash_hold"})


_LOG_LOCK = threading.Lock()
_LOG_FILE: Optional[str] = None
_LOG_MAX_BYTES: int = 5 * 1024 * 1024  # 单份日志默认 5 MiB 上限，超限轮转保留 1 份 .1 备份


def _configure_log_file(path: Optional[str], max_bytes: int = 5 * 1024 * 1024) -> Optional[str]:
    """配置可选日志落盘文件（解决 Windows pythonw.exe 无窗启动 sys.stderr is None 丢日志问题）。"""
    global _LOG_FILE, _LOG_MAX_BYTES
    with _LOG_LOCK:
        if path and str(path).strip():
            norm = _expand(str(path).strip())
            parent = os.path.dirname(norm)
            if parent:
                os.makedirs(parent, exist_ok=True)
            _LOG_FILE = norm
            _LOG_MAX_BYTES = max(1024, int(max_bytes))
            return _LOG_FILE
        _LOG_FILE = None
        _LOG_MAX_BYTES = max(1024, int(max_bytes))
        return None


def _write_log_file(line: str) -> None:
    with _LOG_LOCK:
        path = _LOG_FILE
        limit = _LOG_MAX_BYTES
        if not path:
            return
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            need = len(line.encode("utf-8"))
            if os.path.isfile(path) and (os.path.getsize(path) + need > limit):
                bak = path + ".1"
                try:
                    os.replace(path, bak)
                except OSError:
                    # Windows 并发读取旧日志时无法重命名，回退截断写入避免撑爆磁盘或中断 Agent
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(line)
                    return
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


def _log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    line = "[labmon-agent %s] %s\n" % (ts, msg)
    err = sys.stderr
    if err is not None:
        try:
            err.write(line)
            err.flush()
        except OSError:
            pass
    if _LOG_FILE:
        _write_log_file(line)


def _prefer_console_python(exe: str) -> str:
    """Windows 下当 Agent 自身由 pythonw.exe 无窗承载时，为子进程 worker/probe 优先选用同目录 python.exe
    （子进程一律附带 CREATE_NO_WINDOW 不弹黑框，且保证标准管道与控制台信号完整）。"""
    if (os.name == "nt" or sys.platform == "win32") and exe:
        base = os.path.basename(exe).lower()
        if base == "pythonw.exe":
            cand = os.path.join(os.path.dirname(exe), "python.exe")
            if os.path.isfile(cand):
                return cand
    return exe


def _no_window_kwargs() -> dict:
    """Windows 下静默拉起子进程，防止桌面会话反复弹出控制台黑框（独立单文件薄辅助）。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _run_child(argv, *, timeout=None, env=None, binary=False, input_text=None, kill_tree: bool = True):
    """同步执行子命令。超时默认清理整棵进程树，避免虚拟环境启动器退出后仍有子进程持锁。"""
    windows = os.name == "nt"
    options = {} if binary else {"encoding": "utf-8", "errors": "replace"}
    with subprocess.Popen(
        argv, env=env, stdin=subprocess.PIPE if input_text is not None else subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        start_new_session=not windows, **_no_window_kwargs(), **options,
    ) as proc:
        try:
            out, err = proc.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                if not kill_tree:
                    proc.kill()
                elif windows:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)], timeout=3,
                        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        check=True, **_no_window_kwargs(),
                    )
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            except (OSError, subprocess.SubprocessError):
                proc.kill()
            proc.wait()
            raise
        return subprocess.CompletedProcess(argv, proc.returncode, out, err)


def _gpu_output(argv, *, env=None):
    result = _run_child(argv, timeout=6, env=env)
    result.check_returncode()
    return result.stdout


def _expand(p: str) -> str:
    return os.path.abspath(os.path.expanduser(str(p)))


def _write_atomic(path: str, text: str, mode: Optional[int] = None) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    if mode is not None:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    else:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
    os.replace(tmp, path)


def _install_tree(stage, home, names, replace=os.replace):
    """只替换清单中的源码，入口最后发布。移走旧源码和缓存，出错恢复原版。"""
    import shutil
    from pathlib import Path

    def retire_cache(retired):
        # 同盘旧进程仍可能写缓存，先隔离再回收。只尝试回收退役模块的空目录。
        for i, path in enumerate(package.rglob("__pycache__")):
            try:
                path.rename(backup / ("cache%d" % i))
            except OSError:
                pass
        for path in sorted({target / p.parent for p in retired}, reverse=True):
            if path != package:
                try:
                    path.rmdir()
                except OSError:
                    pass

    source, target = Path(stage), Path(home)
    package = target / "worker"
    files = sorted(p.relative_to(source) for p in (source / "worker").rglob("*.py"))
    if {p.relative_to("worker").as_posix() for p in files} != set(names):
        raise ValueError("worker 包清单不完整")
    obsolete = {p.relative_to(target) for p in package.rglob("*.py")} - set(files) if files else set()
    files.extend(Path(n) for n in ("ka.sh", "probe.py", "labmon_agent.py", "labmon_worker.py")
                 if (source / n).is_file())
    backup = source / ".previous"
    backup.mkdir()
    changed = []
    try:
        (target / ".zipapp_sha").unlink(missing_ok=True)
        for rel in files[:-1] + sorted(obsolete) + files[-1:]:
            dst, prev = target / rel, backup / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.is_file():
                prev.parent.mkdir(parents=True, exist_ok=True)
                try:
                    os.link(dst, prev)
                except OSError:
                    shutil.copy2(dst, prev)
            if rel in obsolete:
                dst.unlink()
            else:
                replace(str(source / rel), str(dst))
            changed.append((prev, dst))
    except OSError:
        for prev, dst in reversed(changed):
            if prev.exists():
                replace(str(prev), str(dst))
            else:
                dst.unlink()
        retire_cache(files)
        raise
    retire_cache(obsolete)


def _atomic_replace(src: str, dst: str, worker_home: Optional[str] = None) -> None:
    """跨平台原子替换：优先复用唯一实现 worker.osutil.atomic_replace，独立单文件时做同口径 Windows 退避重试。"""
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "atomic_replace"):
        osutil.atomic_replace(src, dst)
        return
    if os.name != "nt" and sys.platform != "win32":
        os.replace(src, dst)
        return
    last_err: Optional[OSError] = None
    for i in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError as e:
            last_err = e
            time.sleep(0.01 * (i + 1))
    if last_err is not None:
        raise last_err


_OSUTIL_MOD_CACHE: Dict[str, Any] = {}
_WIN_K32_CACHE: Optional[Any] = None


def _load_worker_osutil(worker_home: Optional[str] = None):
    """优先复用唯一共享模块 worker/osutil.py（已部署到 worker_home 或与本文件同目录），保证跨平台文件锁与 worker 同一实现。"""
    import importlib.util
    import types
    cands = []
    if worker_home:
        cands.append(os.path.join(worker_home, "worker"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker"))
    for wdir in cands:
        op = os.path.join(wdir, "osutil.py")
        pp = os.path.join(wdir, "pure.py")
        if not (os.path.isfile(op) and os.path.isfile(pp)):
            continue
        try:
            st_o, st_p = os.stat(op), os.stat(pp)
            key = "%s:%d:%d:%d:%d" % (wdir, st_o.st_mtime_ns, st_o.st_size, st_p.st_mtime_ns, st_p.st_size)
            cached = _OSUTIL_MOD_CACHE.get(key)
            if cached is not None:
                return cached
            pkg_name = "_labmon_agent_worker"
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [wdir]
            sys.modules[pkg_name] = pkg
            sp_pure = importlib.util.spec_from_file_location(pkg_name + ".pure", pp)
            if not (sp_pure and sp_pure.loader):
                continue
            m_pure = importlib.util.module_from_spec(sp_pure)
            sys.modules[pkg_name + ".pure"] = m_pure
            sp_pure.loader.exec_module(m_pure)
            sp_os = importlib.util.spec_from_file_location(pkg_name + ".osutil", op)
            if not (sp_os and sp_os.loader):
                continue
            m_os = importlib.util.module_from_spec(sp_os)
            sys.modules[pkg_name + ".osutil"] = m_os
            sp_os.loader.exec_module(m_os)
            _OSUTIL_MOD_CACHE.clear()
            _OSUTIL_MOD_CACHE[key] = m_os
            return m_os
        except Exception:  # noqa: BLE001
            continue
    return None


class _FileLock:
    """跨进程文件锁：复用唯一 worker.osutil.lock_file/unlock_file（POSIX fcntl.flock、Windows Win32 LockFileEx），
    保证与独立 worker 进程（worker.common.flock）锁住同一个 .lock 文件且永不退化为假进程内锁。"""

    def __init__(self, path: str, worker_home: Optional[str] = None, *, nonblocking=False) -> None:
        self.nonblocking = nonblocking
        self._path = path
        self._worker_home = worker_home
        self._fh = None
        self._osutil = None
        self._tok = None
        self._msvcrt = None

    def __enter__(self):
        parent = os.path.dirname(self._path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # 与 worker/common.py 的 flock() 同口径使用 "a+"，避免截断或触发 Windows 并发写共享冲突
        self._fh = open(self._path, "a+", encoding="utf-8")
        try:
            osutil = _load_worker_osutil(self._worker_home)
            if osutil is not None:
                self._osutil = osutil
                self._tok = osutil.lock_file(self._fh, nonblocking=True) if self.nonblocking else osutil.lock_file(self._fh)
            elif fcntl is not None:
                fcntl.flock(self._fh, fcntl.LOCK_EX | (fcntl.LOCK_NB if self.nonblocking else 0))
            else:
                try:
                    import msvcrt as _msvcrt
                except ImportError as e:
                    raise OSError("当前环境缺少 worker.osutil、fcntl 与 msvcrt 跨进程文件锁实现") from e
                self._fh.seek(0)
                _msvcrt.locking(self._fh.fileno(), getattr(_msvcrt, "LK_NBLCK", 2) if self.nonblocking else getattr(_msvcrt, "LK_LOCK", 1), 1)
                self._msvcrt = _msvcrt
        except BaseException:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            raise
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                if self._osutil is not None and self._tok is not None:
                    self._osutil.unlock_file(self._tok)
                elif self._msvcrt is not None:
                    try:
                        self._fh.seek(0)
                        self._msvcrt.locking(self._fh.fileno(), getattr(self._msvcrt, "LK_UNLCK", 0), 1)
                    except OSError:
                        pass
            finally:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
                self._osutil = None
                self._tok = None
                self._msvcrt = None


# ---------------- 队列纯 Python 逻辑（与 queuectl.py / worker/pure.py 同口径） ----------------
_PURE_MOD_CACHE: Dict[str, Any] = {}


def _load_worker_pure(worker_home: Optional[str] = None, *, require: Optional[str] = None):
    """优先复用唯一共享模块 worker/pure.py（已部署到 worker_home、包内导入或与本文件同目录）；若旧包缺 require 属性则顺延下一候选。"""
    import importlib.util
    if __package__:
        try:
            from .worker import pure as _pkg_pure  # type: ignore[import-not-found]
            if not require or hasattr(_pkg_pure, require):
                return _pkg_pure
        except Exception:  # noqa: BLE001
            pass
    cands = []
    if worker_home:
        cands.append(os.path.join(worker_home, "worker", "pure.py"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker", "pure.py"))
    for p in cands:
        if not os.path.isfile(p):
            continue
        try:
            st = os.stat(p)
            key = "%s:%d:%d" % (p, st.st_mtime_ns, st.st_size)
            mod = _PURE_MOD_CACHE.get(key)
            if mod is None:
                spec = importlib.util.spec_from_file_location("_labmon_agent_worker_pure", p)
                if not (spec and spec.loader):
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if len(_PURE_MOD_CACHE) > 8:
                    _PURE_MOD_CACHE.clear()
                _PURE_MOD_CACHE[key] = mod
            if require and not hasattr(mod, require):
                continue
            return mod
        except Exception:  # noqa: BLE001
            continue
    return None


_OPS_MOD_CACHE: Dict[str, Any] = {}


def _load_worker_ops(worker_home: Optional[str] = None):
    """加载唯一远端队列操作模块 worker/ops.py（同时绑定同目录 worker/pure.py 与 worker/osutil.py，#690 U6 / #725）。"""
    import importlib.util
    import types
    cands = []
    if worker_home:
        cands.append(os.path.join(worker_home, "worker"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker"))
    for wdir in cands:
        pp = os.path.join(wdir, "pure.py")
        op_os = os.path.join(wdir, "osutil.py")
        op_q = os.path.join(wdir, "ops.py")
        if not (os.path.isfile(pp) and os.path.isfile(op_os) and os.path.isfile(op_q)):
            continue
        try:
            st_p, st_o, st_q = os.stat(pp), os.stat(op_os), os.stat(op_q)
            key = "%s:%d:%d:%d:%d:%d:%d" % (
                wdir,
                st_p.st_mtime_ns, st_p.st_size,
                st_o.st_mtime_ns, st_o.st_size,
                st_q.st_mtime_ns, st_q.st_size,
            )
            cached = _OPS_MOD_CACHE.get(key)
            if cached is not None:
                return cached
            pkg_name = "_labmon_agent_worker"
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [wdir]
            sys.modules[pkg_name] = pkg
            for nm, fp in (("pure", pp), ("osutil", op_os), ("ops", op_q)):
                sp = importlib.util.spec_from_file_location(pkg_name + "." + nm, fp)
                if not (sp and sp.loader):
                    raise RuntimeError("无法创建模块加载器：%s" % fp)
                mod = importlib.util.module_from_spec(sp)
                sys.modules[pkg_name + "." + nm] = mod
                sp.loader.exec_module(mod)
                setattr(pkg, nm, mod)
            m_ops = sys.modules[pkg_name + ".ops"]
            _OPS_MOD_CACHE.clear()
            _OPS_MOD_CACHE[key] = m_ops
            return m_ops
        except Exception:  # noqa: BLE001
            continue
    return None


# ---------------- HTTP 客户端（直连不走代理，支持自定义 CA、TLS server_hostname 与多地址切换） ----------------
TLS_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,253}$")
_ROTATE_HTTP_CODES = (404, 502, 503, 504)  # 多入口下表示网关/路由不可用的 HTTP 状态码，允许轮转其余入口（#863）


def _validate_tls_server_name(name: Optional[str]) -> Optional[str]:
    """校验可选 TLS server_hostname（主机名或 IP），拒绝空白、换行与非法字符。"""
    if name is None:
        return None
    raw = str(name)
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("tls_server_name 不合法：禁止包含换行或控制字符")
    val = raw.strip()
    if not val:
        return None
    if not TLS_SERVER_NAME_RE.match(val):
        raise ValueError("tls_server_name 不合法：%s（仅允许主机名或 IP 字符）" % val)
    if val.startswith("[") and val.endswith("]"):
        val = val[1:-1]
    if not val or "[" in val or "]" in val:
        raise ValueError("tls_server_name 不合法：%s（仅允许主机名或 IP 字符）" % raw.strip())
    return val


class _ServerNameHTTPSConnection(http.client.HTTPSConnection):
    """覆盖 TLS 握手 server_hostname（SNI 与证书 SAN 校验名），严格保留 cafile 与 check_hostname=True。"""

    def __init__(self, host: str, port: Optional[int] = None, *, context: Optional[ssl.SSLContext] = None,
                 tls_server_name: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(host, port=port, context=context, **kwargs)
        self._tls_server_name = tls_server_name

    def connect(self) -> None:
        sock = self._create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        server_hostname = self._tls_server_name or (self._tunnel_host or self.host)
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class _ServerNameHTTPSHandler(urllib.request.HTTPSHandler):
    """仅作用于 https:// 的自定义 HTTPSHandler，将 server_hostname 透传给 _ServerNameHTTPSConnection。"""

    def __init__(self, context: Optional[ssl.SSLContext] = None,
                 tls_server_name: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(context=context, **kwargs)
        self._tls_server_name = tls_server_name

    def https_open(self, req: urllib.request.Request):
        return self.do_open(self._make_connection, req, context=self._context)

    def _make_connection(self, host: str, **kwargs: Any) -> _ServerNameHTTPSConnection:
        return _ServerNameHTTPSConnection(host, tls_server_name=self._tls_server_name, **kwargs)


class _HttpClient:
    def __init__(self, urls: List[str], token: str, ca_path: Optional[str] = None,
                 token_file: Optional[str] = None, tls_server_name: Optional[str] = None,
                 redirect_handler=None) -> None:
        self.urls = [u.rstrip("/") for u in urls if u.strip()]
        if not self.urls:
            raise RuntimeError("至少需要一个看板地址（--url）")
        self._token = token
        self._token_file = _expand(token_file) if token_file else None
        self._tls_server_name = _validate_tls_server_name(tls_server_name)
        self._idx = 0
        self._lock = threading.Lock()
        self._tl = threading.local()   # 本线程最近一次拿到响应的入口（Sync 与 Poll 两个线程各记各的，#572 审查）
        self._gzip_disabled = False
        ctx: Optional[ssl.SSLContext] = None
        if ca_path:
            ctx = ssl.create_default_context(cafile=_expand(ca_path))
            if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
                ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        elif self._tls_server_name:
            ctx = ssl.create_default_context()
        if ctx is not None:
            # 严格保持证书链与主机名/SAN 校验全开，绝不因自定义 tls_server_name 降级 TLS 校验
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
        handlers: List[Any] = [urllib.request.ProxyHandler({})]
        if self._tls_server_name:
            handlers.append(_ServerNameHTTPSHandler(context=ctx, tls_server_name=self._tls_server_name))
        elif ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        if redirect_handler is not None:
            handlers.append(redirect_handler)
        self._opener = urllib.request.build_opener(*handlers)

    def _reload_token(self) -> bool:
        """若配置了 token_file 且文件内容已更新为新令牌，则热更新内存中的令牌并返回 True。"""
        if not self._token_file or not os.path.isfile(self._token_file):
            return False
        try:
            with open(self._token_file, "r", encoding="utf-8") as fh:
                fresh = fh.read().strip()
        except OSError:
            return False
        with self._lock:
            if fresh and fresh != self._token:
                self._token = fresh
                return True
        return False

    def current_url(self) -> str:
        with self._lock:
            return self.urls[self._idx % len(self.urls)]

    def set_token(self, token: str) -> None:
        with self._lock:
            self._token = str(token).strip()

    def last_base(self) -> Optional[str]:
        """本线程最近一次拿到 HTTP 响应（含错误码）的入口；另一线程轮转入口不影响它。"""
        return getattr(self._tl, "base", None)

    def _rotate(self, failed_base: Optional[str] = None) -> None:
        """轮转至下一个入口；传入 failed_base 时仅当当前指针仍指向该失败入口才推进（避免 Sync/Poll 并发把指针拨回坏入口，#863）。"""
        with self._lock:
            if len(self.urls) > 1:
                if failed_base is None or self.urls[self._idx % len(self.urls)] == failed_base:
                    self._idx = (self._idx + 1) % len(self.urls)

    def request(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 30.0,
                base_url: Optional[str] = None) -> Tuple[int, dict]:
        """发送 JSON 请求；sync/ack 大载荷超过 SYNC_GZIP_THRESHOLD 时自动 gzip（遇旧服务端 400/415 自动禁用 gzip 并明文重试一次）；
        遇 409 standby、网关/路由不可用类状态码（404/502/503/504）或网络错误且有多地址时自动轮转（#863）；遇 401 尝试从 token_file 热重载一次。
        base_url 给出时只发往这个入口、不轮转（增量 sync 只发给确认过基线的那个入口，#572）。"""
        tried = 0
        reloaded = False
        last_err: Optional[Exception] = None
        raw_bytes: Optional[bytes] = (
            json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        )
        can_gzip = method == "POST" and path in ("/api/agent/sync", "/api/agent/ack")
        n_urls = 1 if base_url else len(self.urls)
        while tried < n_urls:
            tried += 1
            base = base_url or self.current_url()
            url = base + path
            with self._lock:
                tok = self._token
                use_gzip = bool(
                    can_gzip
                    and raw_bytes is not None
                    and len(raw_bytes) > SYNC_GZIP_THRESHOLD
                    and not self._gzip_disabled
                )
            headers = {
                "Authorization": "Bearer " + tok,
                "Accept": "application/json",
            }
            if path == "/api/agent/bundle":
                headers["X-Labmon-Worker-Tree"] = "1"
            data = None
            if raw_bytes is not None:
                headers["Content-Type"] = "application/json"
                if use_gzip:
                    data = gzip.compress(raw_bytes, compresslevel=6)
                    headers["Content-Encoding"] = "gzip"
                else:
                    data = raw_bytes
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    self._tl.base = base
                    return resp.status, (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as e:
                self._tl.base = base
                raw = e.read().decode("utf-8", "replace") if e.fp else ""
                try:
                    j = json.loads(raw) if raw.strip() else {"error": str(e)}
                except ValueError:
                    j = {"error": raw[:300] or str(e)}
                if use_gzip and e.code in (400, 415):
                    with self._lock:
                        self._gzip_disabled = True
                    _log("服务端返回 HTTP %s，不支持 gzip 请求体，已自动回退明文传输" % e.code)
                    tried -= 1
                    continue
                if e.code == 401 and not reloaded and self._reload_token():
                    reloaded = True
                    tried -= 1
                    continue
                can_rotate = (
                    not base_url
                    and len(self.urls) > 1
                    and (
                        e.code in _ROTATE_HTTP_CODES
                        or (e.code == 409 and j.get("standby"))
                    )
                )
                if can_rotate:
                    self._rotate(base)
                    if tried < n_urls:
                        continue
                return e.code, j
            except (urllib.error.URLError, OSError, ValueError) as e:
                last_err = e
                if not base_url and len(self.urls) > 1:
                    self._rotate(base)
                    if tried < n_urls:
                        continue
                raise
        if last_err is not None:
            raise last_err
        raise RuntimeError("所有看板地址均不可用")


# ---------------- Agent 主体 ----------------
class LabmonAgent:
    def __init__(
        self,
        urls: List[str],
        host_id: str,
        token: str,
        *,
        ca_path: Optional[str] = None,
        data_root: str = DEFAULT_DATA_ROOT,
        worker_home: Optional[str] = None,
        python_bin: Optional[str] = None,
        interval: int = DEFAULT_INTERVAL,
        poll_timeout: int = POLL_TIMEOUT_S,
        token_file: Optional[str] = None,
        tls_server_name: Optional[str] = None,
    ) -> None:
        self.host_id = host_id
        self.http = _HttpClient(
            urls, token, ca_path=ca_path, token_file=token_file, tls_server_name=tls_server_name,
            redirect_handler=getattr(self, "_redirect_handler", None),
        )
        self.data_root = _expand(data_root)
        self.worker_home = _expand(worker_home) if worker_home else os.path.join(self.data_root, "labmon")
        self.python_bin = python_bin or _prefer_console_python(sys.executable or "python3")
        self.interval = max(5, int(interval))
        self.poll_timeout = max(1, int(poll_timeout))

        self._stop = threading.Event()
        self._wake_sync = threading.Event()
        self._cfg_lock = threading.Lock()
        self._sync_lock = threading.RLock()
        self._bundle_lock = threading.Lock()
        self._sync_req_timeout: Optional[float] = None
        self._host_cfg: Dict[str, Any] = {}
        self._probe_spec: Optional[Dict[str, Any]] = None
        self._put_sig: str = ""
        self._poll_seen_put_sig: str = ""
        self._bundle_sha: Optional[str] = self._read_bundle_sha()
        self._ev_offset: int = 0
        self._usage_offset: int = 0
        self._last_sync_has_more: bool = False
        self._log_offset: int = 0
        self._first_sync: bool = True
        self._batch_bytes: int = 512 * 1024  # 单类 JSONL 批次默认字节预算（512 KiB），遇 413 自动减半缩批
        self._skip_probe_once: bool = False   # 连续 413 且缩批见底后，下一轮跳过 probe 仅发核心心跳
        self._minimal_sync_once: bool = False  # 跳过 probe 后连 status 也超限时，下一轮发精简心跳保在线
        self._alive_chk: Optional[Tuple[float, Optional[bool]]] = None   # 状态过期时最近一次核实 worker 进程在不在（时刻, 结果），至多 ALIVE_CHECK_S 一次（#599）
        # 服务端最近一次 200 响应确认的内容哈希基线（绑定确认入口 URL；旧服务端不返回哈希时保持 None，自动退化全量发送，#572）
        self._ack_url: Optional[str] = None
        self._ack_status_sha: Optional[str] = None
        self._ack_probe_sha: Optional[str] = None
        self._ack_probe_q_shas: Dict[str, str] = {}
        self._log_phase_cache: Dict[str, Dict[str, Any]] = {}
        self._auto_update_bundle: bool = True

    def _extra_sync_fields(self, *, status: Optional[dict] = None, probe: Optional[dict] = None) -> Dict[str, Any]:
        """子类扩展同步载荷（如临时 Agent 的 ephemeral_meta）；常驻 Agent 返回空字典。"""
        return {}

    def _on_sync_response(self, resp: dict) -> None:
        """子类处理 sync 响应扩展字段（如远程停止 action='stop'）。"""
        return None

    def _on_poll_response(self, resp: dict) -> bool:
        """子类处理 poll 响应扩展字段（如秒级远程停止 action='stop'）；返回 True 表示终止长轮询。"""
        return False

    def _clear_sync_ack(self) -> None:
        self._ack_url = None
        self._ack_status_sha = None
        self._ack_probe_sha = None
        self._ack_probe_q_shas = {}

    def _host_dir(self, wh: Optional[str] = None) -> str:
        return os.path.join(wh or self.worker_home, "hosts", self.host_id)

    def _sha_file(self, worker_home: Optional[str] = None) -> str:
        return os.path.join(worker_home or self.worker_home, ".agent_bundle_sha")

    def _read_bundle_sha(self, worker_home: Optional[str] = None) -> Optional[str]:
        try:
            with open(self._sha_file(worker_home), "r", encoding="utf-8") as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def _save_bundle_sha(self, sha: str, worker_home: Optional[str] = None) -> None:
        wh = worker_home or self.worker_home
        try:
            _write_atomic(self._sha_file(wh), sha + "\n")
        except OSError:
            pass
        with self._cfg_lock:
            if os.path.normpath(self.worker_home) == os.path.normpath(wh):
                self._bundle_sha = sha

    def _bundle_up_to_date(self, wh: str, wpath: str, ppath: str, expected_sha: Optional[str]) -> bool:
        if not (os.path.isfile(wpath) and os.path.isfile(ppath)):
            return False
        if not expected_sha:
            return True
        with self._cfg_lock:
            same_wh = os.path.normpath(self.worker_home) == os.path.normpath(wh)
            mem_sha = self._bundle_sha if same_wh else None
        if expected_sha == mem_sha:
            return True
        disk_sha = self._read_bundle_sha(wh)
        if disk_sha and expected_sha == disk_sha:
            with self._cfg_lock:
                if os.path.normpath(self.worker_home) == os.path.normpath(wh):
                    self._bundle_sha = disk_sha
            return True
        return False

    def _apply_host_cfg(self, hcfg: dict) -> bool:
        """应用服务端下发的主机配置；若 worker_home 发生变化，使旧目录的路径相关缓存失效并返回 True。"""
        if not isinstance(hcfg, dict):
            return False
        wh_changed = False
        with self._cfg_lock:
            old_wh = os.path.normpath(self.worker_home)
            self._host_cfg = dict(hcfg)
            if hcfg.get("data_root"):
                self.data_root = _expand(hcfg["data_root"])
            if hcfg.get("worker_home"):
                self.worker_home = _expand(hcfg["worker_home"])
            elif hcfg.get("data_root"):
                self.worker_home = os.path.join(self.data_root, "labmon")
            new_wh = os.path.normpath(self.worker_home)
            if new_wh != old_wh:
                wh_changed = True
        if wh_changed:
            # 目录切换：旧目录的 put 签名、bundle 版本、日志游标与增量哈希基线全部失效，确保新目录完整落盘配置与状态
            self._put_sig = ""
            self._poll_seen_put_sig = ""
            self._bundle_sha = self._read_bundle_sha()
            self._ev_offset = 0
            self._usage_offset = 0
            self._log_offset = 0
            self._first_sync = True
            self._clear_sync_ack()
            self._wake_sync.set()
        return wh_changed

    @staticmethod
    def _clean_child_env() -> Dict[str, str]:
        """构造供 worker、探针与系统子进程继承的干净环境，绝不透传 Agent 主机令牌或用户项目令牌。"""
        env = dict(os.environ)
        env.pop("LABMON_AGENT_TOKEN", None)
        env.pop("LABMON_TOKEN", None)
        return env

    _ENV_PATH_KEYS = ("LABMON_DATA_ROOT", "LABMON_SHARED_ROOT", "LABMON_PUBLIC_ROOT", "LABMON_LOCAL", "LABMON_USER_ROOT_PREFIX", "LABMON_USER_FENCE", "KA_BIN")

    def _apply_env_overlay(self, env: Dict[str, str], src: Optional[Dict[str, str]]) -> None:
        if not isinstance(src, dict):
            return
        for k, v in src.items():
            if k in ("LABMON_AGENT_TOKEN", "LABMON_TOKEN", "LABMON_HOME"):
                continue
            if isinstance(k, str) and isinstance(v, str) and (k.startswith("LABMON_") or k == "KA_BIN"):
                env[k] = _expand(v) if v and k in self._ENV_PATH_KEYS else v

    def _build_worker_env(self, extra_env: Optional[Dict[str, str]] = None, *, worker_home: Optional[str] = None) -> Dict[str, str]:
        env = self._clean_child_env()
        env.pop("LABMON_PUBLIC_ROOT", None)
        env.pop("LABMON_SHARED_MOUNTS", None)
        env.pop("LABMON_SHARED_ROOT", None)  # 只接受本次主机配置或显式挂载的 Drive
        with self._cfg_lock:
            hc = dict(self._host_cfg)
            eff_wh = _expand(worker_home or self.worker_home)
        # 显式同步 LABMON_HOME 为 Agent 本轮实际读写目录，避免继承外部安装环境变量（如 Windows 计划任务包装脚本）导致双目录分裂
        env["LABMON_HOME"] = eff_wh
        # 双向锁定 UTF-8 编码契约，防止非中文代码页 Windows（如 cp1252）下 worker 输出中文抛出 UnicodeEncodeError
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        # 服务端 _host_cfg_payload 经唯一实现 caps.host_env 下发 worker_env（#714）；
        # 首次 sync 尚未到达前仅以本机 data_root 与 LABMON_STANDALONE=1 兜底，随后按 extra_env 覆盖
        if isinstance(hc.get("worker_env"), dict):
            self._apply_env_overlay(env, hc["worker_env"])
        else:
            if hc.get("data_root"):
                env["LABMON_DATA_ROOT"] = _expand(hc["data_root"])
            if hc.get("standalone", True):
                env["LABMON_STANDALONE"] = "1"
        env.setdefault("LABMON_DATA_ROOT", self.data_root)
        self._apply_env_overlay(env, extra_env)
        return env

    def _effective_python(self, requested: Optional[str] = None) -> str:
        cand = requested or (self._host_cfg.get("python") if isinstance(self._host_cfg, dict) else None)
        if cand and cand != "python3":
            if os.path.isabs(cand) and os.path.exists(cand):
                return _prefer_console_python(cand)
            found = shutil.which(cand)
            if found:
                return _prefer_console_python(found)
        return _prefer_console_python(self.python_bin)

    # ---------------- 拉取与安装 worker bundle ----------------
    def ensure_bundle(self, expected_sha: Optional[str] = None, force: bool = False) -> Tuple[bool, str]:
        with self._bundle_lock:
            with self._cfg_lock:
                wh = self.worker_home
            wpath = os.path.join(wh, "labmon_worker.py")
            ppath = os.path.join(wh, "probe.py")
            if not force and self._bundle_up_to_date(wh, wpath, ppath, expected_sha):
                return True, "已是最新"
            os.makedirs(wh, exist_ok=True)
            lock_path = os.path.join(wh, ".agent_bundle.lock")
            with _FileLock(lock_path, worker_home=wh):
                if not force and self._bundle_up_to_date(wh, wpath, ppath, expected_sha):
                    return True, "已是最新"
                return self._fetch_and_install_bundle(wh, ppath)

    def _fetch_and_install_bundle(self, wh: str, ppath: str) -> Tuple[bool, str]:
        code, data = self.http.request("GET", "/api/agent/bundle", timeout=45.0)
        if code != 200 or not isinstance(data, dict) or not data.get("bundle_b64"):
            return False, "拉取 worker 代码包失败（HTTP %s：%s）" % (code, data.get("error") if isinstance(data, dict) else "")
        tmp_dir = tempfile.mkdtemp(prefix=".deploy.", dir=wh)
        try:
            raw = base64.b64decode(data["bundle_b64"])
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in member.name.replace("\\", "/").split("/"):
                        return False, "bundle 包含非法路径：%s" % member.name
                tf.extractall(tmp_dir)
            pkg_names = data.get("pkg_names") or []
            for fname in ("ka.sh", "labmon_worker.py"):
                src = os.path.join(tmp_dir, fname)
                if os.path.isfile(src):
                    try:
                        os.chmod(src, 0o755)
                    except OSError:
                        pass
            if isinstance(data.get("probe_py"), str) and data["probe_py"]:
                probe_tmp = os.path.join(tmp_dir, "probe.py")
                with open(probe_tmp, "w", encoding="utf-8") as fh:
                    fh.write(data["probe_py"])
                try:
                    os.chmod(probe_tmp, 0o644)
                except OSError:
                    pass
            _install_tree(tmp_dir, wh, pkg_names, lambda a, b: _atomic_replace(a, b, worker_home=wh))
            if data.get("sha256"):
                self._save_bundle_sha(str(data["sha256"]), worker_home=wh)
            return True, "已更新 worker 代码包"
        except Exception as e:  # noqa: BLE001
            return False, "解包 worker 代码失败：%s" % e
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ---------------- 采集与探针 ----------------
    def _completion_cursor(self, name, offset):
        try:
            stat = os.stat(os.path.join(self._host_dir(), name + ".jsonl"))
        except OSError:
            return None
        return [stat.st_dev, stat.st_ino, offset] if 0 <= offset <= stat.st_size else None

    def _read_tail_jsonl(self, path: str, offset_attr: str, max_rows: int, full: bool = False,
                         max_bytes: int = 512 * 1024) -> Tuple[List[dict], int, bool]:
        """按条数与字节预算双重约束分批读取增量 JSONL，返回 (行列表, 本批提交游标, 是否还有后续未读行)，绝不提前修改自身游标：
        - 首次启动 full=True：若文件大于 4 MiB 则从末尾 4 MiB 之后的下一个完整行起步，避免远古大文件拖慢，并同样受 max_bytes/max_rows 分批约束；
        - 常规增量与首次续传：从旧游标顺序逐行读取，既不超过 max_rows 条、也不超过 max_bytes 字节，游标仅推进到本批实际读完的完整行末尾，
          不截断跳过前段记录；末尾未写完的半行（无换行符）不推进游标，留待下一轮继续读取。"""
        cur_off = getattr(self, offset_attr, 0)
        if not os.path.isfile(path) or max_rows <= 0 or max_bytes <= 0:
            return [], cur_off if os.path.isfile(path) else 0, False
        try:
            sz = os.path.getsize(path)
            if full:
                # 首次同步大历史文件：最多回看末尾 4 MiB 完整行，然后逐批上送，绝不单次超 2 MiB 触发 413
                win = 4 * 1024 * 1024
                if sz > win:
                    with open(path, "rb") as fh:
                        fh.seek(sz - win)
                        fh.readline()
                        off = fh.tell()
                else:
                    off = 0
            else:
                off = cur_off
                if off > sz:
                    off = 0
            if off >= sz:
                return [], off, False
            rows: List[dict] = []
            used_bytes = 0
            new_off = off
            with open(path, "rb") as fh:
                if off > 0:
                    fh.seek(off)
                while len(rows) < max_rows:
                    pos_before = fh.tell()
                    bline = fh.readline()
                    if not bline:
                        break
                    is_complete = bline.endswith(b"\n")
                    line = bline.decode("utf-8", "replace").strip()
                    if not line:
                        if is_complete:
                            new_off = fh.tell()
                        else:
                            new_off = pos_before
                            break
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        if is_complete:
                            # 完整行但本身损坏，跳过避免永久卡死游标
                            new_off = fh.tell()
                        else:
                            # 尚未写完的半行，不推进游标等下一轮补全
                            new_off = pos_before
                            break
                        continue
                    row_bytes = len(bline) + 4
                    if rows and used_bytes + row_bytes > max_bytes:
                        # 超出本批字节预算：回退本行，留给下一批继续发送
                        new_off = pos_before
                        break
                    if isinstance(d, dict):
                        rows.append(d)
                        used_bytes += row_bytes
                    new_off = fh.tell()
            has_more = new_off < sz
            return rows, new_off, has_more
        except OSError:
            return [], cur_off, False

    def _read_log_tail(self, path: str, max_lines: int = 80) -> List[str]:
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                sz = fh.tell()
                fh.seek(max(0, sz - 32768))
                raw = fh.read().decode("utf-8", "replace")
            if sz > 32768 and "\n" in raw:
                raw = raw.split("\n", 1)[1]
            return [x for x in raw.splitlines() if x.strip()][-max_lines:]
        except OSError:
            return []

    def _read_local_regs(self, hdir: str, *, strict=False) -> List[dict]:
        qd = os.path.join(hdir, "queues")
        try:
            files = sorted(os.listdir(qd))
        except FileNotFoundError:
            return []
        out = []
        for fn in files:
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(qd, fn)
            try:
                st = os.stat(fp)
                with open(fp, "r", encoding="utf-8") as fh:
                    d = json.loads(fh.read())
                if strict and not isinstance(d, dict):
                    raise ValueError("登记格式错误")
                if isinstance(d, dict):
                    reg_at = d.get("added_t")
                    added_t = int(reg_at) if isinstance(reg_at, (int, float)) and not isinstance(reg_at, bool) else int(st.st_mtime)
                    out.append({
                        "root": d.get("root"), "jobs": d.get("jobs"), "project": d.get("project"),
                        "stop": d.get("stop"), "gpus": d.get("gpus"), "pool": d.get("pool"),
                        "added": d.get("added"), "added_t": added_t,
                        "key": fn[:-5],
                    })
            except (OSError, ValueError):
                if strict:
                    raise
                continue
        return out

    def _file_lock(self, path: str) -> _FileLock:
        """获取与本机 worker 共用的跨进程文件锁（复用 worker_home/worker/osutil.py）。"""
        if not os.path.isfile(os.path.join(self.worker_home, "worker", "osutil.py")):
            self.ensure_bundle()
        return _FileLock(path, worker_home=self.worker_home)

    def _run_probe_spec(self, spec: dict) -> Optional[dict]:
        """复用本机同步的 probe.py 执行只读探针采集（shell=False）。"""
        ppath = os.path.join(self.worker_home, "probe.py")
        if not os.path.isfile(ppath):
            ok, _ = self.ensure_bundle()
            if not ok or not os.path.isfile(ppath):
                return None
        # 展开 ~ 路径（probe.py 运行在独立机上）
        sp = dict(spec)
        if sp.get("worker_status"):
            sp["worker_status"] = _expand(sp["worker_status"])
        sp["mounts"] = [_expand(m) for m in (sp.get("mounts") or [])]
        penv = self._clean_child_env()
        penv["PYTHONIOENCODING"] = "utf-8"
        payload = json.dumps(sp, ensure_ascii=False, separators=(",", ":"))
        use_stdin = False
        try:
            with open(ppath, "r", encoding="utf-8", errors="ignore") as f:
                use_stdin = "--stdin" in f.read()
        except OSError:
            use_stdin = False
        try:
            if use_stdin:
                r = _run_child([self._effective_python(), "-B", ppath, "--stdin"], input_text=payload, env=penv, timeout=60)
            else:
                arg = base64.b64encode(payload.encode("utf-8")).decode("ascii")
                r = _run_child([self._effective_python(), "-B", ppath, arg], env=penv, timeout=60)
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0 or not r.stdout.strip():
            return None
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
        if isinstance(out, dict) and isinstance(out.get("queues"), dict):
            # 为每条队列打上 _key = root|jobs，便于服务端跨多项目按路径回映
            q_by_id = {q.get("id"): q for q in (spec.get("queues") or []) if isinstance(q, dict) and q.get("id")}
            for qid, qv in out["queues"].items():
                if isinstance(qv, dict) and qid in q_by_id:
                    qsrc = q_by_id[qid]
                    qv["_key"] = "%s|%s" % (qsrc.get("root"), qsrc.get("jobs"))
            self._enrich_probe_phases(out)
        return out if isinstance(out, dict) else None

    def _read_cached_log_phase(self, wp: Any, path: str) -> Optional[str]:
        """按文件签名缓存并增量解析任务日志 PHASE（避免每 15s 重复回扫未变日志，#786）。"""
        if hasattr(wp, "read_log_phase_cached"):
            ph, entry = wp.read_log_phase_cached(path, self._log_phase_cache.get(path))
            if entry is None:
                self._log_phase_cache.pop(path, None)
            else:
                if len(self._log_phase_cache) >= 128 and path not in self._log_phase_cache:
                    self._log_phase_cache.clear()
                self._log_phase_cache[path] = entry
            return ph
        return wp.read_log_phase(path) if hasattr(wp, "read_log_phase") else None

    def _enrich_probe_phases(self, probe: dict) -> None:
        """复用 worker/pure.py 的唯一 PHASE 日志解析函数（带文件签名缓存与增量追读），为 probe 里各在跑任务补齐 phase 字段（#786）。"""
        qs = probe.get("queues")
        if not isinstance(qs, dict):
            return
        wp = _load_worker_pure(self.worker_home, require="read_log_phase")
        if wp is None:
            return
        for qv in qs.values():
            if not isinstance(qv, dict):
                continue
            logs_dir = qv.get("logs_dir")
            if not isinstance(logs_dir, str) or not logs_dir:
                continue
            for cur in qv.get("current") or ():
                if not isinstance(cur, dict) or not cur.get("alive"):
                    continue
                name = cur.get("name")
                if not isinstance(name, str) or not name:
                    continue
                ph = self._read_cached_log_phase(wp, os.path.join(logs_dir, name + ".log"))
                if ph:
                    cur["phase"] = ph

    def _collect_meta(self, data_root: Optional[str] = None, *, status=None) -> dict:
        dr = _expand(data_root or self.data_root)
        try:
            os.makedirs(dr, exist_ok=True)
        except OSError:
            pass
        free_gb = None
        try:
            du = shutil.disk_usage(dr)
            free_gb = round(du.free / float(1 << 30), 1)
        except OSError:
            free_gb = None
        wr = os.access(dr, os.W_OK)
        if hasattr(os, "uname"):
            u = os.uname()
            sys_name, sys_rel, sys_arch = u.sysname, u.release, u.machine
        else:
            sys_name = "Windows" if os.name == "nt" else sys.platform
            sys_rel = ""
            sys_arch = os.environ.get("PROCESSOR_ARCHITECTURE") or ""
        rel = sys_rel.lower()
        is_wsl = ("microsoft" in rel) or ("wsl" in rel)
        gpus: List[str] = []
        nvs = shutil.which("nvidia-smi")
        try:
            parser = _amd
            if parser is None and __package__:
                from .worker import amd as parser
            elif parser is None and os.path.isfile(os.path.join(self.worker_home, "worker", "amd.py")):
                import importlib.util
                spec = importlib.util.spec_from_file_location("amd", os.path.join(self.worker_home, "worker", "amd.py"))
                if spec and spec.loader:
                    parser = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(parser)
            info = (status or {}).get("info") or {}
            if parser and parser.has_rocm(info):
                gpus = parser.labels(info.get("gpus") or ()) or ["AMD GPU"]
            elif parser and parser.detected(info):
                gpus = parser.describe(parser.cli(), lambda cmd, t: _run_child(cmd, timeout=t, env=self._clean_child_env()))
            elif nvs:
                out = _gpu_output(
                    [nvs, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                    env=self._clean_child_env(),
                )
                gpus = [x.strip() for x in out.splitlines() if x.strip()]
            elif sys.platform == "darwin" and sys_arch == "arm64":
                gpus = ["Apple Silicon (MPS)"]
        except Exception:  # noqa: BLE001
            pass
        return {
            "os": sys_name,
            "release": sys_rel,
            "arch": sys_arch,
            "is_wsl": is_wsl,
            "py": ".".join(map(str, sys.version_info[:3])),
            "gpus": gpus,
            "data_root": dr,
            "free_gb": free_gb,
            "writable": wr,
            "worker_sha": self._bundle_sha,
            "worker_tree": True,
            "agent_ver": AGENT_VERSION,
        }

    def _write_put_files(self, files: Dict[str, Any]) -> None:
        hdir = self._host_dir()
        os.makedirs(hdir, exist_ok=True)
        for name, val in files.items():
            if not isinstance(name, str) or not PUT_NAME_RE.fullmatch(name):
                continue
            target = os.path.join(hdir, name)
            _write_atomic(target, json.dumps(val, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _send_sync(self, base_body: dict, status: Any, probe: Any, degraded: bool) -> Tuple[int, dict]:
        body: Dict[str, Any] = dict(base_body, status=status, probe=probe)
        is_inc_body = False
        # 413 降级保心跳轮次、服务端从没确认过哈希（旧服务端）或本机还没有 worker/pure.py 时都发全量；
        # 哈希只用 worker/pure.py 的唯一实现，不在本文件另留一份（#572 审查）
        wp = None if (degraded or not self._ack_url) else _load_worker_pure(self.worker_home, require="probe_hashes")
        if wp is not None:
            # Level 1：status 整份内容哈希不变跳过（含 t，保证 STALE_S 判定不漂移）
            if isinstance(status, dict) and self._ack_status_sha:
                st_sha = wp.sync_content_hash(status)
                if st_sha == self._ack_status_sha:
                    del body["status"]
                    body.update(status_unchanged=True, status_sha=st_sha)
                    is_inc_body = True
            # Level 1 整份 probe（不含顶层 t）跳过 / Level 2 清单级增量；每条清单只序列化一次
            if isinstance(probe, dict) and (self._ack_probe_sha or self._ack_probe_q_shas):
                pr_sha, q_shas = wp.probe_hashes(probe)
                if pr_sha == self._ack_probe_sha:
                    del body["probe"]
                    body.update(probe_unchanged=True, probe_sha=pr_sha)
                    if probe.get("t") is not None:
                        body["probe_t"] = probe.get("t")
                    is_inc_body = True
                else:
                    delta_probe, unchanged_qs, is_delta = wp.build_probe_delta(probe, self._ack_probe_q_shas, q_shas)
                    if is_delta:
                        body.update(probe_delta=True, probe=delta_probe, probe_unchanged_queues=unchanged_qs, probe_sha=pr_sha)
                        is_inc_body = True

        code, resp = 0, {}
        req_to = float(self._sync_req_timeout) if self._sync_req_timeout is not None else 30.0
        if is_inc_body:
            # 增量体只发给确认过这份基线的入口（不随 Poll 线程轮转）；那边没回 200（409 standby、网络错误等）就清掉基线、照常轮转发全量，
            # 免得部署交接或主备切换时把省略正文的增量体发给没确认过基线（或不认这些字段）的看板
            try:
                code, resp = self.http.request("POST", "/api/agent/sync", body=body, timeout=req_to, base_url=self._ack_url)
            except (urllib.error.URLError, OSError, ValueError):
                code = 0
            if code != 200:
                if (
                    code == 0
                    or code in _ROTATE_HTTP_CODES
                    or (code == 409 and resp.get("standby"))
                ):
                    self.http._rotate(self._ack_url)   # 那个入口不可用：原子 CAS 推进，全量直接从下一个入口发起，不再先撞它一次
                self._clear_sync_ack()
        if code != 200:
            code, resp = self.http.request("POST", "/api/agent/sync", body=dict(base_body, status=status, probe=probe), timeout=req_to)
        return code, resp

    def _apply_sync_response(self, resp: dict, degraded: bool) -> bool:
        """应用下发内容，返回本轮是否切换了 worker_home。"""
        if isinstance(resp.get("sync_interval"), (int, float)) and resp["sync_interval"] >= 5:
            self.interval = int(resp["sync_interval"])
        wh_changed = False
        if isinstance(resp.get("host_cfg"), dict):
            wh_changed = self._apply_host_cfg(resp["host_cfg"])

        # 按服务端 200 响应更新两级哈希确认基线（413 降级轮或目录切换轮不缓存旧基线；服务端要求补发时立即清基线并唤醒）
        if degraded or wh_changed:
            self._clear_sync_ack()
        else:
            ack_url = self.http.last_base()   # 实际回这份响应的入口（本线程记的），不用会被 Poll 线程改的 current_url
            if resp.get("need_full_status"):
                self._ack_status_sha = None
                self._wake_sync.set()
            elif "status_sha" in resp:
                s_ack = resp.get("status_sha")
                self._ack_status_sha = str(s_ack) if isinstance(s_ack, str) and s_ack else None
            else:
                self._ack_status_sha = None

            if resp.get("need_full_probe"):
                self._ack_probe_sha = None
                self._ack_probe_q_shas = {}
                self._wake_sync.set()
            elif "probe_sha" in resp:
                p_ack = resp.get("probe_sha")
                self._ack_probe_sha = str(p_ack) if isinstance(p_ack, str) and p_ack else None
                q_ack = resp.get("probe_queue_shas")
                if isinstance(q_ack, dict):
                    self._ack_probe_q_shas = {
                        str(k): str(v)
                        for k, v in q_ack.items()
                        if isinstance(k, str) and isinstance(v, str) and v
                    }
                else:
                    self._ack_probe_q_shas = {}
            else:
                self._ack_probe_sha = None
                self._ack_probe_q_shas = {}

            if self._ack_status_sha or self._ack_probe_sha or self._ack_probe_q_shas:
                self._ack_url = ack_url
            else:
                self._ack_url = None
        if isinstance(resp.get("probe_spec"), dict):
            with self._cfg_lock:
                self._probe_spec = resp["probe_spec"]
        if isinstance(resp.get("put"), dict):
            self._write_put_files(resp["put"])
            self._put_sig = str(resp.get("put_sig") or "")
            self._poll_seen_put_sig = self._put_sig
        elif resp.get("put_sig") and not wh_changed:
            # 目录切换时绝不确认旧目录的 put_sig，等新目录拿到完整 put 后再记签名
            self._put_sig = str(resp["put_sig"])
            self._poll_seen_put_sig = self._put_sig

        # 按需拉取最新 worker/probe 代码包（仅在需要时；临时 zipapp 模式自带完整包时仅缺文件拉取）
        want_sha = resp.get("worker_bundle_sha")
        if self._auto_update_bundle and want_sha and want_sha != self._bundle_sha:
            ok, msg = self.ensure_bundle(expected_sha=want_sha)
            if not ok:
                _log(msg)

        for cmd in resp.get("commands") or []:
            self._handle_and_ack(cmd)

        self._on_sync_response(resp)
        return wh_changed

    def sync_once(self, _retry_wh: bool = True) -> Tuple[bool, int]:
        """执行一轮 sync 上报并处理响应。返回 (是否成功, HTTP 状态码)。"""
        with self._sync_lock:
            return self._sync_once_impl(_retry_wh=_retry_wh)

    def _sync_once_impl(self, _retry_wh: bool = True) -> Tuple[bool, int]:
        hdir = self._host_dir()
        status = None
        status_error = None
        st_path = os.path.join(hdir, "status.json")
        if os.path.isfile(st_path):
            try:
                with open(st_path, "r", encoding="utf-8") as fh:
                    raw = fh.read().strip()
                status = json.loads(raw)
            except (OSError, ValueError):
                status_error = "status.json 解析不了"
        stopped = None
        sp_path = os.path.join(hdir, "stopped")
        if os.path.isfile(sp_path):
            try:
                with open(sp_path, "r", encoding="utf-8", errors="replace") as fh:
                    stopped = fh.read().strip() or None
            except OSError:
                stopped = None

        skip_probe = self._skip_probe_once
        minimal = self._minimal_sync_once
        if skip_probe or minimal:
            # 连续 413 降级保心跳：本轮不带 probe 与增量日志（不推进游标，恢复后再续传）
            events, next_ev_off, more_ev = [], self._ev_offset, False
            usage, next_usage_off, more_usage = [], self._usage_offset, False
            log_lines = []
            regs = [] if minimal else (self._read_local_regs(hdir) if status is None else [])
            probe = None
            if minimal and isinstance(status, dict):
                # 保留 overview._annotate/_host_entry/users.view 必需的骨架键，仅清空易膨胀的大明细
                trimmed: Dict[str, Any] = {
                    k: status[k]
                    for k in ("t", "host", "pid", "gpus", "info", "idle", "ver", "worker_ver", "gpu_busy", "ka", "standalone")
                    if k in status
                }
                raw_run = status.get("running")
                trimmed["running"] = [
                    {k: v for k, v in j.items() if k != "tail"} if isinstance(j, dict) else j
                    for j in raw_run
                ] if isinstance(raw_run, list) else []
                raw_ext = status.get("external")
                trimmed["external"] = list(raw_ext) if isinstance(raw_ext, list) else []
                trimmed["waiting"] = []
                trimmed["queues"] = []
                trimmed["todo"] = []
                trimmed["plan"] = {}
                trimmed["voided"] = []
                status = trimmed
        else:
            full = self._first_sync
            budget = max(SYNC_MIN_BATCH_BYTES, min(self._batch_bytes, 512 * 1024))
            ev_rows_lim = 200 if budget >= 64 * 1024 else max(1, budget // 512)
            usage_rows_lim = (400 if full else 120) if budget >= 64 * 1024 else max(1, budget // 1024)
            events, next_ev_off, more_ev = self._read_tail_jsonl(
                os.path.join(hdir, "events.jsonl"), "_ev_offset", ev_rows_lim, full=full, max_bytes=budget,
            )
            usage, next_usage_off, more_usage = self._read_tail_jsonl(
                os.path.join(hdir, "usage.jsonl"), "_usage_offset", usage_rows_lim, full=full, max_bytes=budget,
            )
            log_lines = self._read_log_tail(os.path.join(hdir, "worker.log"), 60 if budget >= 64 * 1024 else 10)
            regs = self._read_local_regs(hdir) if status is None else []

            with self._cfg_lock:
                pspec = dict(self._probe_spec) if isinstance(self._probe_spec, dict) else None
            probe = self._run_probe_spec(pspec) if pspec else None

        # 若本地 host 目录尚缺 sched.json（如目录新建/被清），强制清空 put_sig 请求完整下发
        send_put_sig = self._put_sig
        if send_put_sig and not os.path.isfile(os.path.join(hdir, "sched.json")):
            send_put_sig = ""
            self._put_sig = ""

        base_body: Dict[str, Any] = {
            "clock": int(time.time()),
            "status_error": status_error,
            "stopped": stopped,
            "worker_alive": self._stale_alive(status),
            "log_lines": log_lines,
            "events": events,
            "usage": usage,
            "regs": regs,
            "put_sig": send_put_sig,
            "meta": self._collect_meta(status=status),
        }
        extra = self._extra_sync_fields(status=status, probe=probe)
        if extra:
            base_body.update(extra)
        degraded = skip_probe or minimal
        code, resp = self._send_sync(base_body, status, probe, degraded)
        if code != 200 or not isinstance(resp, dict):
            if code == 413:
                if self._batch_bytes > SYNC_MIN_BATCH_BYTES:
                    # 请求体超限：先减半增量批次预算并唤醒下一轮缩批重试
                    self._batch_bytes = max(SYNC_MIN_BATCH_BYTES, self._batch_bytes // 2)
                    self._wake_sync.set()
                elif not skip_probe:
                    # 批次已见底仍 413：下一轮临时跳过 probe 仅上报核心 status 维持心跳，防止永久假掉线
                    self._skip_probe_once = True
                    _log("sync 缩批至最小仍返回 413，下一轮临时跳过 probe 仅上报核心心跳")
                    self._wake_sync.set()
                elif not minimal:
                    # 跳过 probe 后连 status 也超限：进一步退化为精简心跳保在线
                    self._skip_probe_once = True
                    self._minimal_sync_once = True
                    _log("sync 跳过 probe 后仍返回 413，下一轮改发精简心跳维持在线")
                    self._wake_sync.set()
            return False, code
        # 仅在服务端确认 200 后才提交增量日志游标并清除一次性降级标志，失败时下次自动重发不丢记录
        self._skip_probe_once = False
        self._minimal_sync_once = False
        self._ev_offset = next_ev_off
        self._usage_offset = next_usage_off
        self._last_sync_has_more = bool(more_ev or more_usage)
        if not skip_probe and not minimal:
            self._first_sync = False
            if self._batch_bytes < 512 * 1024:
                self._batch_bytes = min(512 * 1024, self._batch_bytes * 2)
        if more_ev or more_usage:
            self._wake_sync.set()

        wh_changed = self._apply_sync_response(resp, degraded)
        # 若本轮切换了 worker_home 且响应未携带 put，立即以空 put_sig 补发一轮，确保新目录立刻落盘 sched.json 等配置
        if wh_changed and not isinstance(resp.get("put"), dict) and _retry_wh:
            return self.sync_once(_retry_wh=False)
        return True, code

    # ---------------- 白名单结构化控制动作执行 ----------------
    def _handle_and_ack(self, cmd: dict) -> None:
        if not isinstance(cmd, dict):
            return
        cid = str(cmd.get("cmd_id") or "").strip()
        op = str(cmd.get("op") or "").strip()
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
        if not cid:
            return
        res = self.execute_op(op, payload)
        # 写操作先唤醒同步，回执网络阻塞时也能采到新代次。两条链路允许乱序到达。
        if op not in ("ping", "probe_now", "queue_ls", "queue_read_env", "job_log", "project_worker_state"):
            self._wake_sync.set()
        ack_body = {
            "cmd_id": cid,
            "ok": bool(res.get("ok")),
            "rc": int(res.get("rc", 0 if res.get("ok") else 1)),
            "out": str(res.get("out") or ""),
            "data": res.get("data"),
            "error": res.get("error"),
        }
        try:
            self.http.request("POST", "/api/agent/ack", body=ack_body, timeout=20.0)
        except Exception as e:  # noqa: BLE001
            _log("回报指令 %s(%s) 回执失败：%s" % (op, cid[:8], e))

    def _exec_worker_op(self, op: str, payload: dict) -> dict:
        """经唯一实现 worker/ops.py 执行队列编辑与受限日志操作（#690 U6 / #725）；未同步最新包时 fail-closed。"""
        ops_mod = _load_worker_ops(self.worker_home)
        if ops_mod is None:
            self.ensure_bundle()
            ops_mod = _load_worker_ops(self.worker_home)
        if ops_mod is None:
            return {
                "ok": False,
                "rc": 2,
                "data": {
                    "ok": False,
                    "code": 400,
                    "error": "尚未同步最新 worker 代码包（缺少 worker.ops），无法执行队列操作 %s" % op,
                },
            }
        res = ops_mod.run_op(
            op,
            payload,
            allow_shared=False,
            default_host=self.host_id,
            default_worker_home=self.worker_home,
            default_data_root=self.data_root,
        )
        if res.get("ok"):
            return {"ok": True, "rc": 0, "data": res}
        return {"ok": False, "rc": 2, "data": res}

    def execute_op(self, op: str, payload: dict) -> dict:
        """严格按 ALLOWED_OPS 分发结构化指令，绝不执行任意 shell 或远端代码。"""
        if op not in ALLOWED_OPS:
            return {"ok": False, "rc": 2, "error": "拒绝执行未授权指令：%s" % op}
        try:
            if op in _QUEUE_OPS:
                return self._exec_worker_op(op, payload)
            fn = getattr(self, "_op_" + op, None)
            if fn is None:
                return {"ok": False, "rc": 2, "error": "未实现指令：%s" % op}
            return fn(payload)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "rc": 1, "error": str(e)}

    def _op_ping(self, p: dict) -> dict:
        return {"ok": True, "rc": 0, "data": self._collect_meta(p.get("data_root"))}

    def _op_sync_put(self, p: dict) -> dict:
        files = p.get("files")
        if not isinstance(files, dict):
            return {"ok": False, "rc": 2, "error": "缺少 put files"}
        self._write_put_files(files)
        if p.get("put_sig"):
            self._put_sig = str(p["put_sig"])
        return {"ok": True, "rc": 0, "data": {"ok": True, "written": sorted(str(k) for k in files if isinstance(k, str) and PUT_NAME_RE.fullmatch(k))}}

    def _op_probe_now(self, p: dict) -> dict:
        spec = p.get("spec")
        if not isinstance(spec, dict):
            return {"ok": False, "rc": 2, "error": "缺少 probe spec"}
        out = self._run_probe_spec(spec)
        if out is None:
            return {"ok": False, "rc": 1, "error": "执行本地探针失败"}
        return {"ok": True, "rc": 0, "data": out}

    def _worker_script(self, p: dict) -> Tuple[str, str, Dict[str, str]]:
        wh = _expand(p.get("worker_home") or self.worker_home)
        py = self._effective_python(p.get("python"))
        env = self._build_worker_env(p.get("env") if isinstance(p.get("env"), dict) else None, worker_home=wh)
        return wh, py, env

    def _worker_running(self) -> Optional[bool]:
        """worker 进程在不在：复用 labmon_worker.py ls 的「worker：运行中」（与 _op_worker_start 同一口径，跨平台由 worker 自己判 PID 与命令行）。"""
        wh, py, env = self._worker_script({})
        wpath = os.path.join(wh, "labmon_worker.py")
        if not os.path.isfile(wpath):
            return False
        try:
            r = _run_child([py, wpath, "ls", "--host", self.host_id], env=env, timeout=15)
        except (OSError, subprocess.SubprocessError):
            return None
        out = (r.stdout or "").strip()
        if r.returncode or not out.startswith(("worker：运行中", "worker：未运行")):
            return None
        return out.startswith("worker：运行中")

    def _stale_alive(self, status: Any) -> Optional[bool]:
        """状态已过看板下发的 worker_stale（探针规格里的 STALE_S）时核实 worker 进程在不在，带进 sync 让看板分清“慢”与“不在”（#599）；
        状态新鲜、没有状态文件或还没收到探针规格时不查（None）。至多 ALIVE_CHECK_S 秒查一次，免得 worker 真停着时每轮都起一个 Python。"""
        with self._cfg_lock:
            stale = (self._probe_spec or {}).get("worker_stale") if isinstance(self._probe_spec, dict) else None
        t_st = status.get("t") if isinstance(status, dict) else None
        if not isinstance(stale, (int, float)) or not isinstance(t_st, (int, float)):
            return None
        now = time.time()
        if now - t_st < stale:
            self._alive_chk = None
            return None
        if self._alive_chk is None or now - self._alive_chk[0] >= ALIVE_CHECK_S:
            self._alive_chk = (now, self._worker_running())
        return self._alive_chk[1]

    def _op_worker_start(self, p: dict) -> dict:
        wh, py, env = self._worker_script(p)
        hid = self.host_id
        deploy = p.get("deploy", True)
        wpath = os.path.join(wh, "labmon_worker.py")
        want_sha = p.get("bundle_sha")
        old_pid = ""
        if deploy == "if_missing":
            if not os.path.isfile(wpath):
                ok, msg = self.ensure_bundle(expected_sha=want_sha, force=True)
                if not ok:
                    return {"ok": False, "rc": 1, "out": msg, "error": msg}
            r_ls = _run_child([py, wpath, "ls", "--host", hid], env=env, timeout=15)
            if (r_ls.stdout or "").strip().startswith("worker：运行中"):
                return {"ok": True, "rc": 0, "out": r_ls.stdout}
            cmd = [py, wpath, "run", "--host", hid, "--daemon"]
        else:
            ok, msg = self.ensure_bundle(expected_sha=want_sha, force=not os.path.isfile(wpath))
            if not ok:
                return {"ok": False, "rc": 1, "out": msg, "error": msg}
            r_ls = _run_child([py, wpath, "ls", "--host", hid], env=env, timeout=15)
            old = LS_PID_RE.match((r_ls.stdout or "").strip())     # 在跑的旧 worker：--replace 要等它交接（#686）
            old_pid = old.group(1) if old else ""
            cmd = [py, wpath, "run", "--host", hid, "--replace", "--daemon"]
        if p.get("standalone", True):
            cmd.append("--standalone")
        pidf = os.path.join(wh, "hosts", hid, "worker.pid")

        # 首次拉起也可能留有已退出进程的 PID。
        previous = int(old_pid) if old_pid else _read_pid_file(pidf)
        r = _run_child(cmd, env=env, timeout=20)
        if r.returncode != 0:
            return {"ok": False, "rc": r.returncode, "out": r.stdout + r.stderr, "error": (r.stderr or r.stdout).strip()}
        # 与 workerctl.run_out("start") 同步：先等新 PID，再留足启动即崩的复核时间。
        wait_s, step = (START_WAIT_S, 1) if old_pid else (min(START_WAIT_S, 15), 0.5)
        for _ in range(int(wait_s / step)):
            now_pid = _read_pid_file(pidf)
            if now_pid and now_pid != previous:
                break
            time.sleep(step)
        time.sleep(START_CHECK_S)
        r_chk = _run_child([py, wpath, "ls", "--host", hid], env=env, timeout=15)
        out = (r_chk.stdout or "") + (r_chk.stderr or "")
        m = LS_PID_RE.match(out.strip())
        stuck = bool(old_pid and m and m.group(1) == old_pid)
        if out.strip().startswith("worker：运行中") and not stuck:
            return {"ok": True, "rc": 0, "out": out}
        tail = "\n".join(self._read_log_tail(os.path.join(wh, "hosts", hid, "worker.log"), 12))
        why = "旧 worker（PID %s）%d 秒内没交接给新 worker（新 worker 等它做完这一轮退出）" % (old_pid, START_WAIT_S) if stuck else "worker 拉起后未保持运行"
        return {"ok": False, "rc": 3, "out": out + ("\n---- worker.log 末尾\n" + tail if tail else "") + ("\n---- " + why if stuck else ""), "error": why}

    def _op_worker_stop(self, p: dict) -> dict:
        wh, py, env = self._worker_script(p)
        hid = self.host_id
        wpath = os.path.join(wh, "labmon_worker.py")
        reason = p.get("reason")
        if not os.path.isfile(wpath):
            hdir = os.path.join(wh, "hosts", hid)
            os.makedirs(hdir, exist_ok=True)
            tag = ("auto:%s %s" % (reason, time.strftime("%Y-%m-%d %H:%M:%S"))) if reason else ("manual:%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
            _write_atomic(os.path.join(hdir, "stopped"), tag + "\n")
            return {"ok": True, "rc": 0, "out": "worker 未安装"}
        r = _run_child([py, wpath, "stop", "--host", hid], env=env, timeout=20)
        if r.returncode == 0 or reason:
            hdir = os.path.join(wh, "hosts", hid)
            os.makedirs(hdir, exist_ok=True)
            tag = ("auto:%s %s" % (reason, time.strftime("%Y-%m-%d %H:%M:%S"))) if reason else ("manual:%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
            _write_atomic(os.path.join(hdir, "stopped"), tag + "\n")
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}

    def _op_worker_cmd(self, p: dict) -> dict:
        sub = str(p.get("sub") or "").strip()
        if sub not in ALLOWED_WORKER_SUBS:
            return {"ok": False, "rc": 2, "error": "不允许的 worker 子命令：%s" % sub}
        wh, py, env = self._worker_script(p)
        wpath = os.path.join(wh, "labmon_worker.py")
        if not os.path.isfile(wpath):
            ok, msg = self.ensure_bundle()
            if not ok or not os.path.isfile(wpath):
                return {"ok": False, "rc": 1, "out": msg, "error": msg}
        argv = [py, wpath, sub]
        for a in (p.get("args") or []):
            argv.append(str(a))
        if p.get("gpus"):
            argv.extend(["--gpus", str(p["gpus"])])
        opts = p.get("opts") if isinstance(p.get("opts"), dict) else {}
        bool_flags = {"idle": "--idle", "list": "--list", "cache": "--cache",
                      "scratch": "--scratch", "dry_run": "--dry-run", "yes": "--yes"}
        val_flags = {"project": "--project", "stop": "--stop",
                     "expect_project": "--expect-project", "hosts": "--hosts"}
        for k, flag in bool_flags.items():
            if opts.get(k):
                argv.append(flag)
        for k, flag in val_flags.items():
            if opts.get(k):
                argv.extend([flag, str(opts[k])])
        argv.extend(["--host", self.host_id])
        r = _run_child(argv, env=env, timeout=25)
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}

    def _op_override(self, p: dict) -> dict:
        action = str(p.get("action") or "")
        kind = str(p.get("kind") or "")
        if action not in ALLOWED_OVERRIDE_ACTIONS or kind not in ALLOWED_OVERRIDE_KINDS:
            return {"ok": False, "rc": 2, "error": "非法临时指令参数"}
        wh, py, env = self._worker_script(p)
        wpath = os.path.join(wh, "labmon_worker.py")
        if not os.path.isfile(wpath):
            ok, msg = self.ensure_bundle()
            if not ok or not os.path.isfile(wpath):
                return {"ok": False, "rc": 1, "out": msg, "error": msg}
        argv = [py, wpath, "override", action, kind]
        if p.get("target"):
            argv.append(str(p["target"]))
        if p.get("until") is not None:
            argv.extend(["--until", str(p["until"])])
        if p.get("now"):
            argv.append("--now")
        if p.get("at") is not None:
            argv.extend(["--at", str(p["at"])])
        if p.get("keep"):
            argv.extend(["--keep", json.dumps(p["keep"], ensure_ascii=False)])
        if p.get("once"):
            argv.append("--once")
        if p.get("by"):
            argv.extend(["--by", str(p["by"])])
        if p.get("expect_by") is not None:
            argv.extend(["--expect-by", str(p["expect_by"])])
        if p.get("pool"):
            argv.extend(["--pool", str(p["pool"])])
        argv.extend(["--host", self.host_id])
        r = _run_child(argv, env=env, timeout=20)
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}

    def _op_reset_hist(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        os.makedirs(wh, exist_ok=True)
        fp = os.path.join(wh, "hist_reset.json")
        wp = _load_worker_pure(self.worker_home, require="hist_reset_rule")
        if wp is None:
            self.ensure_bundle()
            wp = _load_worker_pure(self.worker_home, require="hist_reset_rule")
        if wp is None:
            return {"ok": False, "rc": 2, "error": "请更新 worker 代码包后再重置历史"}
        now = round(time.time(), 3)
        rule = wp.hist_reset_rule(p, now)
        if not rule:
            return {"ok": False, "rc": 2, "error": "重置历史的项目、范围或 dur 参数无效"}
        with self._file_lock(fp + ".lock"):
            try:
                with open(fp, encoding="utf-8") as fh:
                    d = json.load(fh)
            except (FileNotFoundError, ValueError):
                d = {}
            rules = d.get("rules") if isinstance(d, dict) else None
            out = wp.normalize_hist_resets((rules if isinstance(rules, list) else []) + [rule], now)
            _write_atomic(fp, json.dumps({"rules": out}, ensure_ascii=False))
        data = dict(rule, ok=True, count=len(out), all_tags=bool(rule.get("all_tags")))
        return {"ok": True, "rc": 0, "data": data, "out": "ok"}

    def _op_clear_stopped(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        sf = os.path.join(wh, "hosts", self.host_id, "stopped")
        try:
            if os.path.exists(sf):
                os.unlink(sf)
        except OSError as e:
            return {"ok": False, "rc": 1, "error": str(e)}
        return {"ok": True, "rc": 0, "out": "ok"}

    def _op_clear_overrides(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        hd = os.path.join(wh, "hosts", self.host_id)
        ovr = os.path.join(hd, "overrides.json")
        if p.get("borrow_only"):
            n = 0
            if os.path.exists(ovr):
                with self._file_lock(ovr + ".lock"):
                    try:
                        with open(ovr, "r", encoding="utf-8") as fh:
                            cur = json.loads(fh.read().strip() or "[]")
                    except (OSError, ValueError):
                        cur = []
                    keep = [o for o in cur if not (o.get("kind") == "guest" or (o.get("kind") == "deadline" and o.get("target") == "borrow"))]
                    n = len(cur) - len(keep)
                    if n:
                        _write_atomic(ovr, json.dumps(keep, ensure_ascii=False))
            msg = "已清 %d 条遗留借用指令" % n if n else "无遗留借用指令"
        else:
            if os.path.exists(ovr):
                os.unlink(ovr)
            msg = "已删 overrides.json"
        cq = p.get("clear_queues")
        if isinstance(cq, dict):
            qd = os.path.join(hd, "queues")
            if os.path.isdir(qd):
                with self._file_lock(os.path.join(wh, "reg.lock")):
                    keep_s = set(cq["keep"]) if cq.get("keep") is not None else None
                    drop_s = set(cq["drop"]) if cq.get("drop") else None
                    since = cq.get("since")
                    for fn in os.listdir(qd):
                        if not fn.endswith(".json"):
                            continue
                        fp = os.path.join(qd, fn)
                        rm = False
                        try:
                            with open(fp, "r", encoding="utf-8") as fh:
                                reg = json.loads(fh.read())
                            proj = reg.get("project") if isinstance(reg, dict) else None
                        except (OSError, ValueError):
                            proj = None
                            rm = True
                        if not rm:
                            if keep_s is not None:
                                rm = proj not in keep_s
                            elif drop_s is not None or since is not None:
                                if drop_s and proj in drop_s:
                                    rm = True
                                elif since is not None:
                                    try:
                                        rm = os.stat(fp).st_mtime >= float(since) - 5
                                    except OSError:
                                        rm = False
                            else:
                                rm = True
                        if rm:
                            try:
                                os.unlink(fp)
                            except OSError:
                                pass
            if cq.get("rm_sched", True):
                sp = os.path.join(hd, "sched.json")
                if os.path.exists(sp):
                    try:
                        os.unlink(sp)
                    except OSError:
                        pass
        return {"ok": True, "rc": 0, "out": msg}

    def _op_project_init(self, p: dict) -> dict:
        dr = _expand(p.get("data_root") or self.data_root)
        standalone = bool(p.get("standalone", True))
        name = p.get("name")
        if name and (name in (".", "..") or not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(name))):
            return {"ok": False, "rc": 2, "error": "非法项目名"}
        proj_rel = p.get("proj_rel")
        proj_base = p.get("proj_base")
        pbase = os.path.join(dr, "projects")
        custom_base = False
        if standalone and isinstance(proj_base, str) and proj_base.strip():
            raw_pb = proj_base.strip()
            if any(c in raw_pb for c in ("\x00", "\r", "\n")) or ".." in raw_pb.replace("\\", "/").split("/"):
                return {"ok": False, "rc": 2, "error": "非法项目根目录"}
            pbase = _expand(raw_pb)
            custom_base = True
        elif standalone and isinstance(proj_rel, str) and proj_rel.strip():
            raw_pr = proj_rel.strip()
            if any(c in raw_pr for c in ("\x00", "\r", "\n")) or os.path.isabs(raw_pr) or ".." in raw_pr.replace("\\", "/").split("/"):
                return {"ok": False, "rc": 2, "error": "非法项目相对目录"}
            pbase = os.path.join(dr, *raw_pr.replace("\\", "/").split("/"))
            custom_base = True
        if custom_base:
            wp = _load_worker_pure(self.worker_home, require="project_fence_paths")
            paths = wp.project_fence_paths(pbase) if wp else (pbase, os.path.dirname(pbase))
            if any(os.path.islink(path) for path in paths) or (name and os.path.islink(os.path.join(pbase, name))):
                return {"ok": False, "rc": 2, "error": "项目目录不能是符号链接"}
        os.makedirs(dr, exist_ok=True)
        resources = ("envs", "datasets", "weights")
        dirs = [*resources, "archive"]
        if standalone:
            dirs.extend(["labmon", ".tmp"])
        for d in dirs:
            os.makedirs(os.path.join(dr, d), exist_ok=True)
        if standalone:
            if name:
                for sub in ("code", "queues", "runs"):
                    os.makedirs(os.path.join(pbase, name, sub), exist_ok=True)
            else:
                os.makedirs(pbase, exist_ok=True)
        else:
            os.makedirs(os.path.join(pbase, name) if name else pbase, exist_ok=True)
        if isinstance(p.get("readme"), str) and p["readme"]:
            _write_atomic(os.path.join(dr, "README.md"), p["readme"])
        lines = []
        for sub in resources:
            sd = os.path.join(dr, sub)
            items = sorted(os.listdir(sd)) if os.path.isdir(sd) else []
            lines.append("%s/：%s" % (sub, " ".join(items)))
        lines.append("资源目录：%s/{%s}" % (dr, ",".join(resources)))
        pbase_disp = pbase.rstrip("/\\")
        if name:
            if standalone:
                lines.append("已建 %s/%s/（含 code/、queues/、runs/）" % (pbase_disp, name))
            else:
                lines.append("已建 %s/%s/" % (pbase_disp, name))
        else:
            lines.append("%s项目目录：%s/" % ("个人" if custom_base else "", pbase_disp))
        return {"ok": True, "rc": 0, "out": "\n".join(lines) + "\n"}

    def _op_project_worker_state(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        hdir = os.path.join(wh, "hosts", self.host_id)
        regs = self._read_local_regs(hdir)
        status = None
        overrides = []
        sp = os.path.join(hdir, "status.json")
        if os.path.isfile(sp):
            try:
                with open(sp, "r", encoding="utf-8") as fh:
                    status = json.loads(fh.read())
            except (OSError, ValueError):
                return {"ok": False, "rc": 1, "error": "status.json 读失败"}
        op_f = os.path.join(hdir, "overrides.json")
        if os.path.isfile(op_f):
            try:
                with open(op_f, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read())
                if isinstance(raw, list):
                    overrides = raw
            except (OSError, ValueError):
                return {"ok": False, "rc": 1, "error": "overrides.json 读失败"}
        return {"ok": True, "rc": 0, "data": {"regs": regs, "status": status, "overrides": overrides}}

    # ---------------- 主循环：双线程协作 + 退避重连 + 休眠唤醒检测 ----------------
    def _poll_loop(self) -> None:
        stop = getattr(self, "_poll_stop", self._stop)
        backoff = 2.0
        last_wall = time.time()
        while not stop.is_set():
            now_wall = time.time()
            if now_wall - last_wall > 60.0:
                backoff = 2.0   # 检测到系统休眠唤醒，立即重置退避快速恢复
            last_wall = now_wall
            try:
                poll_sig = self._poll_seen_put_sig or self._put_sig
                qs = urllib.parse.urlencode({"timeout": self.poll_timeout, "put_sig": poll_sig})
                code, resp = self.http.request("GET", "/api/agent/poll?" + qs, timeout=self.poll_timeout + 10)
                if code == 200 and isinstance(resp, dict):
                    backoff = 2.0
                    cmds = resp.get("commands") or []
                    for cmd in cmds:
                        self._handle_and_ack(cmd)
                    if self._on_poll_response(resp):
                        break
                    if resp.get("has_put"):
                        srv_sig = str(resp.get("put_sig") or "")
                        if srv_sig and srv_sig != self._poll_seen_put_sig:
                            # 单独记录长轮询已获知的配置签名，防止同步落盘前长轮询退化为高频紧密循环；
                            # 真正落盘确认仍由 sync_once() 使用 self._put_sig 完成
                            self._poll_seen_put_sig = srv_sig
                        elif not srv_sig:
                            stop.wait(1.0)
                        self._wake_sync.set()
                    continue
                if code == 401:
                    _log("长轮询认证失败（401）：令牌可能已被轮换或吊销，60 秒后重试")
                    stop.wait(60.0)
                    continue
                if code == 409 and isinstance(resp, dict) and resp.get("standby"):
                    stop.wait(5.0)
                    continue
                _log("长轮询返回 HTTP %s，%.1f 秒后重试" % (code, backoff))
            except Exception as e:  # noqa: BLE001
                _log("长轮询网络异常：%s，%.1f 秒后重试" % (e, backoff))
            jitter = random.uniform(0.0, min(2.0, backoff * 0.25))
            stop.wait(backoff + jitter)
            backoff = min(30.0, backoff * 2.0)

    def _wait_or_stop(self, timeout_s: float, stop_file: Optional[str], my_pid: int, started_at: float, guard_box: Optional[List[Optional[dict]]] = None, guard_t0: Optional[float] = None) -> bool:
        """等待唤醒或超时；在 Windows 无控制台窗口（pythonw.exe）下轮询 .stop 信号文件，并在测试守卫触发时优雅停机。"""
        rem = max(0.0, float(timeout_s))
        deadline = time.monotonic() + rem
        while not self._stop.is_set():
            if stop_file and _stop_file_matches(stop_file, my_pid, started_at):
                _log("收到停止信号文件，准备优雅退出")
                self.stop()
                return True
            guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0) if guard_box is not None and guard_t0 is not None else None
            if guard_why:
                _log("Agent 守卫退出：%s" % guard_why)
                self.stop()
                return True
            left = deadline - time.monotonic()
            if left <= 0.0:
                break
            has_guard = bool(guard_box is not None and (guard_box[0] or _has_parent_guard_env()))
            step = min(left, 1.0) if (stop_file or has_guard) else left
            if self._wake_sync.wait(step):
                self._wake_sync.clear()
                return False
        return self._stop.is_set()

    def run_forever(self) -> int:
        """启动 Sync + Poll 双线程常驻运行，直到收到 SIGTERM/SIGINT 或停止信号文件。"""
        _log("启动出站 Agent：host=%s，url=%s，data_root=%s" % (self.host_id, self.http.current_url(), self.data_root))
        guard_t0 = time.monotonic()
        guard_box: List[Optional[dict]] = [_parent_guard_from_env(self.worker_home, now=guard_t0)]
        with _instance(self.host_id, self.worker_home) as owner:
            stop_file, my_pid, started_at = owner
            t_poll = threading.Thread(target=self._poll_loop, name="agent-poll", daemon=True)
            t_poll.start()
            backoff = 2.0
            last_wall = time.time()
            while not self._stop.is_set():
                if _stop_file_matches(stop_file, my_pid, started_at):
                    _log("收到停止信号文件，准备优雅退出")
                    self.stop()
                    break
                guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
                if guard_why:
                    _log("Agent 守卫退出：%s" % guard_why)
                    self.stop()
                    break
                now_wall = time.time()
                if now_wall - last_wall > 60.0:
                    backoff = 2.0
                last_wall = now_wall
                delay, backoff, _ = _sync_delay(self, backoff)
                self._wait_or_stop(delay, *owner, guard_box=guard_box, guard_t0=guard_t0)
            return 0

    def stop(self) -> None:
        self._stop.set()
        self._wake_sync.set()


# ---------------- 临时实例（Colab 等）统一 worker Agent 生命周期编排（#690 C4 / #739） ----------------
def _unassign_colab_runtime() -> bool:
    """尝试调用 google.colab.runtime.unassign() 释放 Colab 计费运行时；非 Colab 环境静默返回 False。"""
    try:
        from google.colab import runtime as _colab_rt  # type: ignore[import-not-found]
        return _colab_rt.unassign() is not False
    except Exception:  # noqa: BLE001
        return False


def _statvfs_storage(drive_root: Optional[str] = None, local_path: str = "/tmp") -> List[Dict[str, Any]]:
    """只读 statvfs 收集容器本地盘与可选云盘余量（绝不遍历目录）。"""
    out: List[Dict[str, Any]] = []
    seen = set()
    items: List[Tuple[str, str, str]] = []
    if drive_root:
        items.append(("cloud", "Google Drive", _expand(drive_root)))
    lp = _expand(local_path)
    items.append(("local", "容器本地盘", lp if os.path.exists(lp) else "/tmp"))
    for kind, label, path in items:
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        try:
            st = os.statvfs(path)
            tot = (st.f_blocks * st.f_frsize) / float(1 << 30)
            av = (st.f_bavail * st.f_frsize) / float(1 << 30)
            if tot > 0:
                out.append({
                    "kind": kind,
                    "label": label,
                    "path": path,
                    "total_gb": round(tot, 2),
                    "avail_gb": round(av, 2),
                })
        except (OSError, AttributeError):
            continue
    return out


def _detect_local_gpus() -> Tuple[List[Dict[str, Any]], str]:
    """轻量探测容器 GPU 列表与默认规格名（仅调一次 nvidia-smi）。"""
    nvs = shutil.which("nvidia-smi")
    if not nvs:
        return [], "CPU"
    try:
        out = _gpu_output(
            [nvs, "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu", "--format=csv,noheader,nounits"],
        )
    except Exception:  # noqa: BLE001
        return [], "CPU"
    gpus: List[Dict[str, Any]] = []
    for ln in out.splitlines():
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) < 6:
            continue
        try:
            idx = int(parts[0])
            tot = float(parts[3])
            used = float(parts[4])
        except ValueError:
            continue
        try:
            util = float(parts[5])
        except ValueError:
            util = None
        gpus.append({
            "index": idx,
            "uuid": parts[1],
            "name": parts[2],
            "mem_total": tot,
            "mem_used": used,
            "util": util,
        })
    if not gpus:
        return [], "CPU"
    name0 = gpus[0]["name"]
    accel = ("%dx%s" % (len(gpus), name0)) if len(gpus) > 1 else name0
    return gpus, accel


def _pgrp_gone(pgid: int) -> bool:
    """检查 POSIX 进程组是否已彻底退出（仅 ProcessLookupError 视为已消失，PermissionError 不判退出）。"""
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except OSError:
        return False


def project_work_dir(owner, project, leases_root="/tmp/labmon/leases"):
    """只接受两个独立的受信标识。创建与末次回收均拒绝符号链接改道。"""
    if not all(isinstance(key, str) and HOST_ID_RE.fullmatch(key) for key in (owner, project)):
        raise ValueError("项目工作区身份非法")
    root = os.path.dirname(os.path.realpath(leases_root))
    path = os.path.join(root, "workspaces", owner, project, "work")
    if os.path.realpath(path) != path:
        raise ValueError("项目工作区不能经符号链接改道")
    return path


def _slot_worker():
    """看门狗从已解包目录导入，仓库内使用同一份 worker。"""
    if __package__:
        from .worker import common, osutil
    else:
        from worker import common, osutil
    return common, osutil


def _slot_queue():
    if __package__:
        from .worker import queue
    else:
        from worker import queue
    return queue


def _slot_evidence(status, aid, slot, work_dir):
    """快照发布前 worker 可能已经退出。只用快照里的原始出生时钟，绝不按现存 PID 补造。"""
    jobs = _slot_jobs(status, aid, shared=True)
    queue = _slot_queue()
    try:
        os.lstat(queue.launch_intent(work_dir))
    except FileNotFoundError:
        pass
    else:
        raise OSError("启动未交接，无法确认任务进程已退出")
    reg = dict(root=work_dir, jobs=slot.get("jobs_name") or "jobs.txt", project=slot.get("project"), _slug=aid)
    q = queue.load_queue(reg)
    if not q["_env_ok"]:
        raise OSError("无法核实槽位状态目录")
    known = {j.get("pid") for j in jobs if type(j.get("pid")) is int and j["pid"] > 1
             and not _pid_reused(j["pid"], j.get("pstart"))}
    for directory in {q["state"], os.path.join(work_dir, ".state")}:
        for _, pid, *_ in queue.read_current(directory, strict=True):
            if pid not in known:
                jobs.append(dict(attempt_id=aid, pid=pid))
                known.add(pid)
    return jobs


def _pid_reused(pid, pstart):
    if not pstart:
        return False
    common, _ = _slot_worker()
    current = common.pstart(pid)
    return current is not None and current != pstart


def _terminal_usage(path, state):
    if state.get("terminal"):
        return True
    pure = _load_worker_pure(require="usage_result")
    if pure is None:
        return False
    try:
        with path.open("rb") as stream:
            stream.seek(state.get("cursor", 0))
            for line in stream:
                if not line.endswith(b"\n"):
                    break
                state["cursor"] = stream.tell()
                row = json.loads(line)
                if (pure.usage_result(row) and row.get("attempt_id") == state["attempt_id"]
                        and "rc" in row and row.get("t1") and not pure.usage_unknown(row)):
                    state["terminal"] = True
                    return True
    except (OSError, ValueError):
        pass
    return False


def _valid_slot_status(status):
    if not isinstance(status, dict) or not ("running" in status or "waiting" in status):
        return False
    for key in ("running", "waiting"):
        rows = status.get(key, [])
        if not isinstance(rows, list) or not all(isinstance(j, dict) for j in rows):
            return False
    return True


def _slot_jobs(status, aid, shared):
    """共享时只按不可变尝试编号选取目标，整机必须核对全部任务。"""
    return [j for j in status.get("running", []) if not shared or j.get("attempt_id") == aid]


def _waiting_state(rows, aid, work_dir, shared, stamp, fresh, withdrawn_at, retired):
    """等待项按尝试或工作目录归属。撤登记前的旧排队和本轮 drain 均不能再启动。"""
    retired = {os.path.realpath(path) for path in retired}
    for row in rows:
        other = row.get("attempt_id")
        root = os.path.realpath(row["root"]) if row.get("root") else None
        if root in retired and not other:
            continue
        own = other == aid if other else root and work_dir and root == os.path.realpath(work_dir)
        if not own:
            if shared and (other or root):
                continue
            return "running"
        if not shared and fresh and withdrawn_at is not None and row.get("held") == "drain":
            continue
        if fresh or withdrawn_at is None or stamp is None:
            return "running"
    return "empty"


def _slot_compute_state(status, aid, *, shared, work_dir, worker_alive, terminal=False,
                        withdrawn_at=None, groups=(), cleaned_ids=(), retired=()):
    """确认退出需要两份证据：原进程组已消失，且没有可再次启动的登记或等待项。"""
    if worker_alive is None or not _valid_slot_status(status):
        return "unknown"
    if any(not job.get("attempt_id") for job in status.get("running", [])):
        return "unknown"
    jobs = _slot_jobs(status, aid, shared)
    known = {aid, *cleaned_ids}
    if jobs and not terminal and withdrawn_at is None:
        return "running"
    common, osutil = _slot_worker()
    seen = set()
    for job in jobs + list(groups):
        pid = job.get("pid")
        if job.get("attempt_id") not in known or not isinstance(pid, int) or pid <= 1:
            return "running"
        if pid not in seen and not _pid_reused(pid, job.get("pstart")):
            if osutil.is_pgrp_alive(pid):
                return "running"
            seen.add(pid)
    if not worker_alive:
        return "ended" if terminal or withdrawn_at is not None else "unknown"
    stamp = status.get("t")
    if not isinstance(stamp, (float, int)):
        stamp = None
    fresh = stamp is not None and 0 <= time.time() - stamp <= common.STATUS_STALE_S
    waiting = _waiting_state(status.get("waiting", []), aid, work_dir, shared, stamp, fresh, withdrawn_at, retired)
    if waiting == "running":
        return "running"
    if terminal and withdrawn_at is None:
        return "ended"
    # 组消失只证明计算退出。在线 worker 可能尚未写事件和用量，须看到结转后的快照。
    if jobs:
        return "running" if fresh else "unknown"
    # 终态用量可能先于 qend。只认可撤登记后才开始、且已完整发布的调度轮次。
    boundary = status.get("settled_through")
    if (withdrawn_at is not None and fresh and "running" in status and type(boundary) in (float, int)
            and withdrawn_at < boundary <= time.monotonic()):
        return "ended"
    return "unknown"


def _kill_pgrp(pid: int, grace_s: float = DEFAULT_STOP_GRACE, *, pstart: Any = None, worker_home: Optional[str] = None) -> bool:
    """原组已消失无需发信号。每次发送前须核验组长的出生时钟。"""
    if pid <= 1 or os.name == "nt" or not pstart:
        return False
    common, _ = _slot_worker()
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return _pgrp_gone(pid)
    except OSError:
        return False
    if pgid != pid or pgid <= 1 or (hasattr(os, "getpgrp") and pgid == os.getpgrp()):
        return False
    current = common.pstart(pid)
    if current != pstart:
        return current is not None or _pgrp_gone(pgid)
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        return _pgrp_gone(pgid)
    except OSError:
        return False
    deadline = time.monotonic() + max(0.5, float(grace_s))
    while time.monotonic() < deadline:
        if _pgrp_gone(pgid):
            return True
        time.sleep(0.15)
    if common.pstart(pid) != pstart:
        return _pgrp_gone(pgid)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return _pgrp_gone(pgid)
    except OSError:
        return False
    kill_dl = time.monotonic() + 2.0
    while time.monotonic() < kill_dl:
        if _pgrp_gone(pgid):
            return True
        time.sleep(0.1)
    return _pgrp_gone(pgid)


def _check_vram_zero(max_mb: float = _VRAM_ZERO_MAX_MB) -> Tuple[bool, str]:
    """严格核查 GPU 显存已归零且无残留计算进程（防热卡复用 OOM，任何未知/N/A/不可解析输出/非零残留一律阻断，#1171 / P1-A）。"""
    nvs = shutil.which("nvidia-smi")
    if not nvs:
        return False, "未找到 nvidia-smi，无法确认 GPU 显存归零"
    try:
        apps = _gpu_output(
            [nvs, "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
        )
    except Exception:  # noqa: BLE001
        return False, "nvidia-smi 进程探测失败，无法确认显存归零"
    for ln in apps.splitlines():
        s = ln.strip()
        if not s:
            continue
        parts = [x.strip() for x in s.split(",") if x.strip()]
        if parts and parts[0].isdigit():
            mb = parts[1] if len(parts) > 1 else "?"
            return False, "仍有残留 GPU 进程 PID %s（占用 %s MiB）" % (parts[0], mb)
        return False, "nvidia-smi 进程探测返回无法解析输出（%s），禁止复用" % s[:64]
    try:
        mem_out = _gpu_output(
            [nvs, "--query-gpu=index,memory.used", "--format=csv,noheader,nounits"],
        )
    except Exception:  # noqa: BLE001
        return False, "nvidia-smi 显存探测失败，无法确认显存归零"
    seen_gpu = 0
    for ln in mem_out.splitlines():
        s = ln.strip()
        if not s:
            continue
        parts = [x.strip() for x in s.split(",")]
        if len(parts) < 2:
            return False, "nvidia-smi 显存输出格式无效（%s），禁止复用" % s[:64]
        try:
            idx, used = int(parts[0]), float(parts[1])
        except ValueError:
            return False, "nvidia-smi 显存数值未知或为 N/A（%s），禁止复用" % s[:64]
        if used != used or used < 0.0 or used == float("inf"):
            return False, "GPU %d 显存数值异常（%s），禁止复用" % (idx, parts[1])
        seen_gpu += 1
        if used > float(max_mb):
            return False, "GPU %d 显存未归零（已用 %.0f MiB > %.0f MiB）" % (idx, used, float(max_mb))
    if seen_gpu <= 0:
        return False, "nvidia-smi 未返回任何有效 GPU 显存记录，禁止复用"
    return True, ""


class EphemeralAgent(LabmonAgent):
    """Colab 等临时实例统一 worker Agent 编排器（#690 C4 / #739）：
    - 状态目录、worker_home 与队列锁一律放容器本地盘（缺省 /tmp/labmon/<host_id>），不依赖 Drive FUSE 锁；
    - 启动用 project 令牌调 POST /api/ephemeral/register 换取绑定单台实例的临时 Agent 令牌，随即清除用户令牌；
    - 完整复用 LabmonAgent 的 sync/poll/ack/worker/ops 通道与统一 labmon_worker.py 调度器；
    - 保留 started_at（24h）、--unassign / --unassign-delay / --fail-grace / --keep-vm / 远程 stop 触发 unassign() 与 LABMON_ONLINE 上线核对。"""

    def __init__(
        self,
        urls: List[str],
        project: str,
        host_id: str,
        token: str,
        *,
        agent_token: Optional[str] = None,
        instance_id: Optional[str] = None,
        label: Optional[str] = None,
        ca_path: Optional[str] = None,
        worker_dir: Optional[str] = None,
        worker_home: Optional[str] = None,
        local_dir: Optional[str] = None,
        python_bin: Optional[str] = None,
        interval: int = DEFAULT_INTERVAL,
        poll_timeout: int = POLL_TIMEOUT_S,
        ttl_s: int = DEFAULT_EPHEMERAL_TTL,
        started_at: Optional[float] = None,
        accel: Optional[str] = None,
        cu_rate: Optional[float] = None,
        drive_root: Optional[str] = None,
        artifact_dir: Optional[str] = None,
        ckpt_dir: Optional[str] = None,
        sync_wait: float = 60.0,
        jobs_file: Optional[str] = None,
        root_dir: Optional[str] = None,
        par: Optional[int] = None,
        unassign: bool = False,
        unassign_delay: float = 0.0,
        fail_grace: float = 0.0,
        keep_vm: bool = False,
        handover_grace: float = DEFAULT_HANDOVER_GRACE,
        grace_s: float = DEFAULT_STOP_GRACE,
        worker_tick_s: Optional[float] = None,
        tls_server_name: Optional[str] = None,
        unassign_fn: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.time,
        colab_pool: Optional[str] = None,
        high_mem: Optional[bool] = None,
        leases_root: Optional[str] = None,
        idle_release_s: float = 0.0,
        release_confirm_s: float = DEFAULT_RELEASE_CONFIRM_S,
        vram_check_fn: Optional[Callable[[], Tuple[bool, str]]] = None,
        mono_clock: Callable[[], float] = time.monotonic,
        lease_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        lease_gen: int = 0,
        work_dir: Optional[str] = None,
        out_dir: Optional[str] = None,
        lease_dir: Optional[str] = None,
        require_drive_sync: Optional[bool] = None,
        task_deadline_s: float = 0.0,
        is_cpu_only: Optional[bool] = None,
    ) -> None:
        base_dir = _expand(worker_dir or os.path.join("/tmp/labmon", host_id))
        wh = _expand(worker_home or os.path.join(base_dir, "labmon"))
        ld = _expand(local_dir or os.path.join(base_dir, "local"))
        super().__init__(
            urls=urls,
            host_id=host_id,
            token=agent_token or token,
            ca_path=ca_path,
            data_root=base_dir,
            worker_home=wh,
            python_bin=python_bin,
            interval=max(1, int(interval)),
            poll_timeout=poll_timeout,
            tls_server_name=tls_server_name,
        )
        self._auto_update_bundle = False
        self.project = str(project).strip()
        self.instance_id = (instance_id or ("inst-" + os.urandom(5).hex())).strip()
        self.label = (label or host_id).strip()
        self.local_dir = ld
        self.ttl_s = int(ttl_s)
        if started_at is not None:
            self.started_at = float(started_at)
        else:
            wp_st = _load_worker_pure(wh, require="detect_started_at")
            self.started_at = float(wp_st.detect_started_at(now=float(clock()))) if wp_st is not None else float(clock())
        self.accel = accel
        self._initial_gpus: List[Dict[str, Any]] = []
        self.cu_rate = cu_rate
        self.drive_root = _expand(drive_root) if drive_root else None
        if drive_root is not None:
            self._check_drive_mount()
        self.artifact_dir = artifact_dir
        cdir = (ckpt_dir or os.environ.get("LABMON_CKPT_DIR") or "").strip()
        self.ckpt_dir: Optional[str] = _expand(cdir) if cdir else None
        self.sync_wait = max(0.0, float(sync_wait or 0.0))
        self._last_sync_tok: str = ""
        self.jobs_file = jobs_file
        self.root_dir = _expand(root_dir) if root_dir else None
        self.par = par
        self.unassign_delay = max(0.0, float(unassign_delay or 0.0))
        self.fail_grace = max(0.0, float(fail_grace or 0.0))
        self.unassign = bool(unassign) or (self.unassign_delay > 0.0) or (self.fail_grace > 0.0)
        self.keep_vm = bool(keep_vm)
        self.handover_grace = max(1.0, float(handover_grace or DEFAULT_HANDOVER_GRACE))
        self.grace_s = max(1.0, float(grace_s or DEFAULT_STOP_GRACE))
        self.worker_tick_s = worker_tick_s
        self._reg_token: Optional[str] = None if agent_token else token
        self._registered: bool = bool(agent_token)
        self._unassign_fn = unassign_fn or _unassign_colab_runtime
        self._clock = clock

        self._remote_stop = threading.Event()
        self._online_printed = False
        self._saw_work = False
        self._phase: Optional[str] = "running"
        self._grace_until: Optional[float] = None
        self._handover_until: Optional[float] = None
        self._unassign_at: Optional[float] = None
        self._managed_release = os.environ.get("LABMON_MANAGED_RELEASE") == "1"
        self._closing: bool = False
        self._released: Optional[bool] = None
        self._release_reason: Optional[str] = None
        self._finish_reason: Optional[str] = None
        self._want_unassign: bool = False
        self._drained = False
        self._unassigned: bool = False
        self._init_put: Dict[str, Any] = {}
        self._auto_exit: bool = bool(
            self.unassign or self.unassign_delay > 0.0 or self.fail_grace > 0.0 or self.keep_vm
        )
        raw_pool = colab_pool if colab_pool is not None else os.environ.get("LABMON_COLAB_POOL")
        self.colab_pool: Optional[str] = str(raw_pool).strip() if raw_pool and str(raw_pool).strip() else None
        if high_mem is not None:
            self.high_mem = bool(high_mem)
        else:
            self.high_mem = os.environ.get("LABMON_HIGH_MEM", "").strip().lower() in ("1", "true", "yes")
        self.leases_root: str = _expand(leases_root or "/tmp/labmon/leases")
        self.idle_release_s: float = max(0.0, float(idle_release_s or 0.0))
        self.release_confirm_s: float = max(1.0, float(release_confirm_s or DEFAULT_RELEASE_CONFIRM_S))
        self._vram_check_fn = vram_check_fn or _check_vram_zero
        self._mono = mono_clock
        self._lease_cv = threading.Condition()
        self._lease_q: List[Tuple[str, Dict[str, Any], Optional[threading.Event]]] = []
        self._lease_thread: Optional[threading.Thread] = None
        init_gen = max(0, int(lease_gen or 0))
        self._lease_gen: int = init_gen
        self._active_slots: Dict[str, Dict[str, Any]] = {}
        self._completed_slots: Dict[str, Dict[str, Any]] = {}
        self._pending_slots: Dict[str, Dict[str, Any]] = {}
        self._unsaved_slots: Dict[str, str] = {}
        self._completion_dir = os.path.join(self._host_dir(), "completed_slots")
        self._restore_completed_slots()
        self._slot_ops: Dict[str, tuple] = {}
        self._gpu_used = False
        self._last_lease_identity: Optional[Dict[str, Any]] = None
        self._lease_env: Dict[str, str] = {}
        self._require_drive_sync: bool = bool(require_drive_sync) if require_drive_sync is not None else False
        self._warm_state: str = "warm_idle" if (self.colab_pool and not self.jobs_file) else "busy"
        self._keepalive_idle: bool = bool(self.colab_pool and not self.jobs_file)
        self._lease_stage: Optional[str] = None
        self._lease_reset_error: Optional[str] = None
        self._start_safe: bool = True
        self._idle_deadline: Optional[float] = None
        self._task_deadline: Optional[float] = None
        self._release_confirm_deadline: Optional[float] = None
        self._release_waiting: bool = False
        if self.colab_pool:
            wdir_eff = _expand(work_dir or os.environ.get("LABMON_WORK_DIR") or self.root_dir or self.data_root)
            odir_eff = _expand(out_dir or os.environ.get("LABMON_OUT_DIR") or os.path.join(wdir_eff, "out"))
            cdir_eff = _expand(self.ckpt_dir or os.environ.get("LABMON_CKPT_DIR") or os.path.join(wdir_eff, "checkpoints"))
            self._default_pool_dirs = (wdir_eff, odir_eff, cdir_eff)
            self._lease_env = {
                "LABMON_COLAB_POOL": self.colab_pool,
                "LABMON_HIGH_MEM": "1" if self.high_mem else "0",
                "LABMON_WORK_DIR": wdir_eff,
                "LABMON_OUT_DIR": odir_eff,
                "LABMON_CKPT_DIR": cdir_eff,
            }
            if self.jobs_file:
                init_lid = str(lease_id or os.environ.get("LABMON_LEASE_ID") or "").strip()
                init_aid = str(attempt_id or os.environ.get("LABMON_ATTEMPT_ID") or "").strip()
                if init_aid:
                    self._lease_env["LABMON_ATTEMPT_ID"] = init_aid
                self._lease_gen = max(1, init_gen)
                cpu_init = bool(is_cpu_only) if is_cpu_only is not None else (str(self.accel or "").strip().upper() == "CPU")
                init_ldir = _expand(lease_dir) if lease_dir else None
                if not init_ldir and init_aid and _ATTEMPT_ID_RE.fullmatch(init_aid):
                    try:
                        cand_ld = self._safe_lease_dir(init_aid)
                        if os.path.realpath(wdir_eff).startswith(os.path.realpath(cand_ld)):
                            init_ldir = cand_ld
                    except ValueError:
                        pass
                for d in (wdir_eff, odir_eff, cdir_eff):
                    try:
                        os.makedirs(d, mode=0o700, exist_ok=True)
                    except OSError:
                        pass
                # 新增高危：严禁因 LABMON_CKPT_DIR 非空自动推导 require_drive_sync=True，必须显式透传布尔标志
                req_sync = bool(require_drive_sync)
                self._require_drive_sync = req_sync
                j_rel = self._norm_jobs_rel(self.jobs_file, root_dir=wdir_eff)
                self._active_slots[init_aid] = {
                    "lease_id": init_lid,
                    "attempt_id": init_aid,
                    "lease_gen": self._lease_gen,
                    "project": self.project,
                    "job_name": "",
                    "jobs_name": j_rel,
                    "work_dir": wdir_eff,
                    "out_dir": odir_eff,
                    "ckpt_dir": self.ckpt_dir or cdir_eff,
                    "lease_dir": init_ldir,
                    "is_cpu_only": cpu_init,
                    "require_drive_sync": req_sync,
                }
                owner = os.environ.pop("LABMON_WORKSPACE_OWNER", "")
                if owner and init_ldir:
                    slot = self._active_slots[init_aid]
                    slot["submitted_by"] = owner
                    self._lease_env["LABMON_LEASE_ID"] = init_lid
                    self._lease_env["LABMON_LEASE_GEN"] = str(self._lease_gen)
                    public_key = os.environ.pop("LABMON_PREPARED_PUBLIC", "")
                    if public_key:
                        self._lease_env["LABMON_PUBLIC_ROOT"] = self._slot_public(slot, public_key)
                    self._lease_env["LABMON_WORK_DIR"] = self._prepare_workspace(slot, cold=True)
                    self._lease_env["TMPDIR"] = self._lease_tmp(init_ldir)
                    slot["env"] = self._lease_env
                self._last_lease_identity = {
                    "lease_id": init_lid,
                    "attempt_id": init_aid,
                    "lease_gen": self._lease_gen,
                    "project": self.project,
                }
                self._gpu_used = not cpu_init
                self._lease_stage = "running"
                if float(task_deadline_s or 0.0) > 0.0:
                    self._task_deadline = self._mono() + float(task_deadline_s)
                self._active_slots[init_aid].update(stage="running", deadline=self._task_deadline)
        else:
            self._default_pool_dirs = None

    @property
    def _active_lease(self):
        """旧单槽调用方的首槽投影。"""
        return next(iter(self._active_slots.values()), None)

    @_active_lease.setter
    def _active_lease(self, slot):
        self._active_slots[slot["attempt_id"]] = slot

    def _restore_completed_slots(self):
        """同实例重启可重发未确认槽。确认只改变文件后缀，保留本轮隔离证据。"""
        if not self.colab_pool or not os.path.isdir(self._completion_dir):
            return
        for name in os.listdir(self._completion_dir):
            aid, ext = os.path.splitext(name)
            if ext not in (".pending", ".acked") or not _ATTEMPT_ID_RE.fullmatch(aid):
                continue
            with open(os.path.join(self._completion_dir, name), encoding="utf-8") as stream:
                saved = json.load(stream)
            slot = saved["slot"]
            if (slot.get("instance_id"), slot.get("pool_id"), slot.get("attempt_id")) != (self.instance_id, self.colab_pool, aid):
                continue
            self._completed_slots[aid] = slot
            if ext == ".pending":
                self._pending_slots[aid] = slot
            # 清理前已确认的尾记录不能再以撤权身份从头上报。
            if slot["stage"] == "cleaned":
                self._first_sync = False
                for key, attr in (("events", "_ev_offset"), ("usage", "_usage_offset")):
                    if saved[key] and saved[key] == self._completion_cursor(key, saved[key][2]):
                        setattr(self, attr, max(getattr(self, attr), saved[key][2]))

    def _remember_completed_slot(self, slot):
        aid = slot["attempt_id"]
        self._completed_slots[aid] = self._pending_slots[aid] = slot
        self._unsaved_slots[aid] = json.dumps(dict(slot=slot, events=self._completion_cursor("events", self._ev_offset),
                                                 usage=self._completion_cursor("usage", self._usage_offset)))
        self._save_completed_slots()

    def _save_completed_slots(self):
        for aid, data in list(self._unsaved_slots.items()):
            try:
                _write_atomic(os.path.join(self._completion_dir, aid + ".pending"), data, mode=0o600)
            except OSError as exc:
                _log("完成槽暂存失败，保留内存重传：%s" % exc)
                continue
            del self._unsaved_slots[aid]

    def _ack_completed_slots(self, acks):
        if not isinstance(acks, list):
            return
        for ack in acks:
            aid = ack.get("attempt_id") if isinstance(ack, dict) else None
            slot = self._pending_slots.get(aid) if isinstance(aid, str) else None
            if not slot or aid in self._unsaved_slots or type(ack.get("lease_gen")) is not int or any(
                    not slot.get(k) or ack.get(k) != slot[k] for k in ("instance_id", "lease_id", "lease_gen")):
                continue
            path = os.path.join(self._completion_dir, aid)
            try:
                os.replace(path + ".pending", path + ".acked")
            except OSError as exc:
                _log("完成槽确认暂存失败，继续重传：%s" % exc)
                continue
            del self._pending_slots[aid]

    def _slot_report(self, slot):
        keys = ("attempt_id", "lease_id", "lease_gen", "project", "work_dir", "jobs_name",
                "stage", "autonomous_timeout", "prev_gen", "reset_error", "start_safe")
        report = {k: slot[k] for k in keys if k in slot}
        report.update(instance_id=self.instance_id, pool_id=self.colab_pool,
                      warm_state=slot.get("warm_state", "busy"))
        report.setdefault("stage", self._lease_stage or "running")
        return report

    def _apply_host_cfg(self, hc: dict) -> bool:
        """临时 Agent 锁定容器本地盘目录（防止预颁发令牌场景被服务端缺省路径覆写），仅同步其余配置项。"""
        if not isinstance(hc, dict):
            return False
        patched = dict(hc)
        patched["data_root"] = self.data_root
        patched["worker_home"] = self.worker_home
        patched["local_dir"] = self.local_dir
        patched["python"] = self.python_bin
        return super()._apply_host_cfg(patched)

    def _build_worker_env(self, extra_env: Optional[Dict[str, str]] = None, *, worker_home: Optional[str] = None,
                          include_lease: bool = True) -> Dict[str, str]:
        env = super()._build_worker_env(extra_env=extra_env, worker_home=worker_home)
        env["LABMON_DATA_ROOT"] = self.data_root
        env["LABMON_LOCAL"] = self.local_dir
        env["LABMON_STANDALONE"] = "1"
        env["LABMON_NO_KA"] = "1"
        env["LABMON_RESTRICT_PROJECTS"] = "1"
        env["LABMON_ALLOW_OUTSIDE_ROOT"] = "1"
        env.pop("LABMON_SHARED_MOUNTS", None)
        if self.drive_root:
            self._check_drive_mount()
            env["LABMON_SHARED_ROOT"] = self.drive_root
        else:
            env.pop("LABMON_SHARED_ROOT", None)
        public = env.get("LABMON_PUBLIC_ROOT") or os.environ.get("LABMON_PUBLIC_ROOT") or self.drive_root
        if public:
            env["LABMON_PUBLIC_ROOT"] = _expand(public)
        if self.ckpt_dir and not self.colab_pool:
            env["LABMON_CKPT_DIR"] = self.ckpt_dir
        if self.colab_pool:
            _slot_queue().clear_lease_env(env)
            if self.drive_root:
                env["LABMON_PUBLIC_ROOT"] = self.drive_root
            env["LABMON_COLAB_POOL"] = self.colab_pool
            env["LABMON_HIGH_MEM"] = "1" if self.high_mem else "0"
        if include_lease and self._lease_env:
            env.update(self._lease_env)
        env["LABMON_INSTANCE_ID"] = self.instance_id
        if self.worker_tick_s is not None and self.worker_tick_s > 0:
            env["LABMON_TICK"] = str(self.worker_tick_s)
        return env

    def _build_ephemeral_meta(self) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "storage": _statvfs_storage(self.drive_root, self.data_root),
            "phase": self._phase,
            "grace_until": self._grace_until,
            "handover_until": self._handover_until,
            "started_at": self.started_at,
            "closing": self._closing,
            "managed_release": self._managed_release,
            "drained": self._drained,
            "release_pending": self._want_unassign and not self._released,
            "worker_home": self.worker_home,
            "data_root": self.data_root,
            "local_dir": self.local_dir,
            "python": self.python_bin,
        }
        if self.accel:
            meta["accel"] = self.accel
        if self.cu_rate is not None:
            meta["cu_rate"] = self.cu_rate
        if self.artifact_dir:
            meta["artifact_dir"] = self.artifact_dir
        if self._released is not None:
            meta["released"] = self._released
        if self._release_reason:
            meta["release_reason"] = self._release_reason
        if self.ckpt_dir and not self.colab_pool:
            meta["drive_sync"] = self._read_drive_sync_state()
        if self.colab_pool:
            with self._lease_cv:
                self._save_completed_slots()
                al = dict(self._active_lease or self._last_lease_identity or {})
                meta["drive_sync"] = self._read_drive_sync_state() if self._active_lease else None
                mnow = self._mono()
                pl: Dict[str, Any] = {
                    "pool_id": self.colab_pool,
                    "instance_id": self.instance_id,
                    "warm_state": self._warm_state,
                    "lease_id": al.get("lease_id") or None,
                    "attempt_id": al.get("attempt_id") or None,
                    "project": (al.get("project") or self.project),
                    "lease_gen": self._lease_gen,
                    "stage": self._lease_stage,
                    "keepalive_idle": self._keepalive_idle,
                    "reset_error": self._lease_reset_error,
                    "start_safe": self._start_safe,
                    "drained": self._drained,
                    "deadlines": {
                        "idle_rem_s": round(max(0.0, self._idle_deadline - mnow), 1) if self._idle_deadline is not None else None,
                        "task_rem_s": round(max(0.0, self._task_deadline - mnow), 1) if self._task_deadline is not None else None,
                        "release_rem_s": round(max(0.0, self._release_confirm_deadline - mnow), 1) if self._release_confirm_deadline is not None else None,
                    },
                }
                if al.get("autonomous_timeout"):
                    pl["autonomous_timeout"] = True
                    if isinstance(al.get("prev_gen"), int):
                        pl["prev_gen"] = al["prev_gen"]
                slots = [self._slot_report(slot) for slot in self._active_slots.values()]
                if slots:
                    pl.update(slots[0])
                    pl["warm_state"] = self._warm_state
                pl.update(slot_protocol=1, active_slots=slots, active_attempt_ids=list(self._active_slots),
                          completed_slots=[dict(slot) for slot in self._pending_slots.values()])
                meta["pool_lease"] = pl
        return meta

    def _read_drive_sync_state(self, directory=None):
        directory = directory or self.ckpt_dir
        if not directory:
            return None
        out = {}
        for fn, is_j in ((".sync_state.json", 1), (".sync_token", 0)):
            try:
                with open(os.path.join(directory, fn), encoding="utf-8", errors="ignore") as fh:
                    txt = fh.read()
                if is_j:
                    raw = json.loads(txt)
                    if isinstance(raw, dict):
                        out = {k: raw[k] for k in ("stage", "last_gen", "committed_token", "final_token", "final_gen", "run_id", "attempt_id",
                                                   "err_kind", "ckpt_err_kind", "err_retryable", "ckpt_err_retryable",
                                                   "updated_at", "final_ok") if raw.get(k) not in (None, "")}
                elif txt.strip():
                    out["observed_token"] = txt.strip()[:128]
            except (OSError, ValueError):
                pass
        return out or None

    def _wait_drive_sync_converged(self, expected_aid: str = "", strict_aid: bool = False):
        slot = getattr(self, "_active_slots", {}).get(expected_aid, {})
        if strict_aid and expected_aid and slot and not slot.get("ckpt_dir"):
            return False, "缺少本槽同步目录"
        directory = slot.get("ckpt_dir") or self.ckpt_dir
        if not directory:
            return True, ""
        dl = time.monotonic() + self.sync_wait
        nhb = time.monotonic() + float(self.interval)
        while True:
            ds = (self._read_drive_sync_state(directory) if directory != self.ckpt_dir else self._read_drive_sync_state()) or {}
            st, obs, rid, lg = ds.get("stage"), ds.get("observed_token") or "", ds.get("run_id") or "", ds.get("last_gen") or ""
            ds_aid = str(ds.get("attempt_id") or "").strip()
            fg = str(ds.get("final_gen") or "").strip()
            ce = ds.get("ckpt_err_kind") or ""
            aid_ok = (ds_aid == expected_aid) if (strict_aid and expected_aid) else (not expected_aid or not ds_aid or ds_aid == expected_aid)
            gen_ok = (not lg or fg == lg) and (not (strict_aid and expected_aid) or bool(fg or ds.get("final_token")))
            tok_ok = (not obs or (ds.get("committed_token") == obs and ds.get("final_token") == obs)) and gen_ok
            if st == "ok" and not ce and tok_ok and ds.get("final_ok") is True and rid == self.instance_id and aid_ok:
                return True, ""
            if (st == "error" or ce) and (not rid or rid == self.instance_id) and (not expected_aid or not ds_aid or ds_aid == expected_aid):
                return False, "同步失败:%s" % (ce or ds.get("err_kind") or "error")
            now = time.monotonic()
            if now >= dl:
                return False, "断点未确认" if not (tok_ok and aid_ok) else "产物未确认"
            if now >= nhb:
                try:
                    self.sync_once()
                except Exception:  # noqa: BLE001
                    pass
                nhb = now + float(self.interval)
            time.sleep(min(0.2, max(0.0, dl - time.monotonic())))

    def _ensure_lease_executor(self) -> None:
        if self._lease_thread is not None and self._lease_thread.is_alive():
            return
        self._lease_thread = threading.Thread(target=self._lease_exec_loop, name="ephemeral-lease-exec", daemon=True)
        self._lease_thread.start()

    def _lease_exec_loop(self) -> None:
        """与通信线程解耦的串行租约执行器：顺序处理 pool_lease_start / pool_lease_reset，绝不阻塞长轮询。"""
        while True:
            with self._lease_cv:
                while not self._lease_q and not self._stop.is_set():
                    self._lease_cv.wait(timeout=0.5)
                if not self._lease_q:
                    if self._stop.is_set():
                        return
                    continue
                op, payload, done_ev = self._lease_q.pop(0)
            try:
                if op == "pool_lease_start":
                    self._run_pool_lease_start(payload)
                elif op == "pool_lease_reset":
                    self._run_pool_lease_reset(payload)
            except Exception as e:  # noqa: BLE001
                _log("串行租约执行器执行 %s 异常：%s" % (op, e))
                is_uncertain = bool(getattr(e, "uncertain", False))
                with self._lease_cv:
                    aid = payload["attempt_id"]
                    slot = self._active_slots.get(aid)
                    if not slot or slot["lease_gen"] != payload["gen"]:
                        continue
                    failed = "start_uncertain" if is_uncertain else "start_failed"
                    state = failed if op == "pool_lease_start" else "reset_blocked"
                    slot.update(stage=state, warm_state=state, reset_error=str(e), start_safe=not is_uncertain)
                    if state == "start_failed":
                        try:
                            self._drop_workspace(aid)
                            marker = os.path.join(self._safe_lease_dir(aid), "public.json")
                            if os.path.isfile(marker):
                                with open(marker, encoding="utf-8") as stream:
                                    ref = json.load(stream)
                                if all(slot[k] == ref.get(k) for k in ("attempt_id", "lease_id", "lease_gen")):
                                    os.unlink(marker)
                        except (OSError, ValueError) as err:
                            self._lease_reset_error = str(err)
                            self._warm_state = self._lease_stage = "reset_blocked"
                            slot.update(stage="reset_blocked", warm_state="reset_blocked", reset_error=str(err))
                            continue
                        if len(self._active_slots) > 1:
                            self._remember_completed_slot(self._slot_report(slot))
                        self._last_lease_identity = self._active_slots.pop(aid)
                    if len(self._active_slots) > int(aid in self._active_slots):
                        self._warm_state = "busy"
                        continue
                    self._lease_reset_error = str(e)
                    self._warm_state = self._lease_stage = state
                    self._start_safe = not is_uncertain
                    if op == "pool_lease_reset":
                        self._drained = False
                        self._release_waiting = self._want_unassign = False
                        self._release_confirm_deadline = None
            finally:
                if done_ev is not None:
                    done_ev.set()
                with self._lease_cv:
                    self._lease_cv.notify_all()
                self._wake_sync.set()

    @staticmethod
    def _norm_jobs_rel(raw: str, *, root_dir: Optional[str] = None) -> str:
        """规范化清单相对路径（保留嵌套子目录如 sub/jobs.txt，阻断 .. 与绝对路径穿越，P1-L）。"""
        s = str(raw or "jobs.txt").strip()
        if root_dir and os.path.isabs(s):
            try:
                rel = os.path.relpath(s, root_dir)
                s = rel if not rel.startswith("..") else os.path.basename(s)
            except ValueError:
                s = os.path.basename(s)
        parts = [seg for seg in s.replace("\\", "/").lstrip("/").split("/") if seg not in ("", ".")]
        if not parts or any(seg == ".." for seg in parts):
            parts = ["jobs.txt"]
        rel_out = "/".join(parts)
        return rel_out if rel_out.endswith(".txt") else (rel_out + ".txt")

    def _slot_ack_state(self, aid):
        """重试和同步等待均返回本槽完成时的状态，避免把后来整机空闲误报给早先清理的槽。"""
        slot = self._completed_slots.get(aid) or self._active_slots.get(aid) or {}
        result = dict(stage=slot.get("stage", self._lease_stage or "accepted"),
                      warm_state=slot.get("warm_state", self._warm_state),
                      start_safe=slot.get("start_safe", self._start_safe))
        if result["stage"] in ("start_failed", "start_uncertain"):
            result.update(unexecuted=result["start_safe"], uncertain=not result["start_safe"])
        return result

    def _enqueue_pool_op(self, op: str, p: dict) -> dict:
        """通信线程快速校验并入队池租约操作，立即返回 ACK（校验 instance_id、完整身份、严格单调代次、语义幂等键与空租约 reset 拦截，#1171 / P1-B）。"""
        req_iid = str(p.get("instance_id") or "").strip()
        if req_iid and req_iid != self.instance_id:
            return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "instance_mismatch"}, "error": "实例身份不匹配（%s != %s）" % (req_iid, self.instance_id)}
        lid = str(p.get("lease_id") or "").strip()
        aid = str(p.get("attempt_id") or "").strip()
        raw_gen = p.get("gen")
        if not isinstance(raw_gen, int) or isinstance(raw_gen, bool) or raw_gen <= 0:
            return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "invalid_params"}, "error": "%s 缺少合法正整数租约代次 gen" % op}
        gen = int(raw_gen)
        if not lid or not aid or not _ATTEMPT_ID_RE.fullmatch(aid):
            return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "invalid_params"}, "error": "%s 缺少合法 lease_id 或 attempt_id" % op}
        done_ev = threading.Event() if p.get("sync_wait") else None
        op_key = (op, lid, aid, gen)
        op_sig = (bool(p.get("release")), bool(p.get("idle_only")), p.get("submitted_by"), str(p.get("project") or "").strip(), str(p.get("job_name") or "").strip())
        with self._lease_cv:
            cur = self._active_slots.get(aid)
            last_key, last_sig = self._slot_ops.get(aid, (None, None))
            retry = (last_key == op_key and last_sig == op_sig and op == "pool_lease_reset"
                     and cur is not None and cur.get("warm_state") == "reset_blocked" and cur["lease_gen"] == gen)
            if last_key == op_key and not retry:
                if last_sig != op_sig:
                    return {"ok": False, "rc": 2, "data": {"unexecuted": False, "stale_gen": True}, "error": "同操作身份（%s/%s/gen=%d）参数不一致，拒绝覆盖" % (lid, aid, gen)}
                self._refresh_idle_policy(p)
                ack_dup: Dict[str, Any] = {
                    "accepted": True, "idempotent": True, **self._slot_ack_state(aid),
                    "lease_id": lid, "attempt_id": aid, "gen": gen, "instance_id": self.instance_id,
                }
                if op == "pool_lease_start":
                    ack_dup["work_dir"] = os.path.join(self._safe_lease_dir(aid), "work")
                    ack_dup["jobs_name"] = self._norm_jobs_rel(str(p.get("jobs_name") or "jobs.txt"))
                return {"ok": True, "rc": 0, "data": ack_dup}
            # 保卡清理回执丢失后，只允许同一末槽的紧邻下一代升级释卡。
            last = self._last_lease_identity or {}
            if (op == "pool_lease_reset" and p.get("release") and req_iid == self.instance_id
                    and not self._active_slots and self._warm_state == "warm_idle" and self._lease_stage == "cleaned"
                    and last.get("lease_id") == lid and last.get("attempt_id") == aid
                    and last.get("lease_gen") == self._lease_gen == gen - 1):
                self._slot_ops[aid] = op_key, op_sig
                self._lease_gen = last["lease_gen"] = gen
                self._begin_clean_release(p, self._mono())
                return {"ok": True, "rc": 0, "data": dict(last, gen=gen, instance_id=req_iid, accepted=True,
                        stage="cleaned", warm_state="releasing", drained=True)}
            floor = cur["lease_gen"] if cur else self._lease_gen
            if op == "pool_lease_start" and p.get("append_slot") and self._active_slots:
                floor = max(slot["lease_gen"] for slot in self._active_slots.values())
            if gen <= floor and not retry:
                return {"ok": False, "rc": 2, "data": {"unexecuted": False, "stale_gen": True, "current_gen": floor}, "error": "租约代次必须严格递增"}
            if op == "pool_lease_start":
                proj = str(p.get("project") or "").strip()
                jname = str(p.get("job_name") or "").strip()
                line = str(p.get("line") or p.get("cmd") or "").strip()
                if self._pool_stopping():
                    return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "releasing"}, "error": "实例正在释放"}
                owner = p.get("submitted_by")
                if owner is not None and not (isinstance(owner, str) and HOST_ID_RE.fullmatch(owner)):
                    return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "invalid_params"}, "error": "提交者身份非法"}
                if not (proj and HOST_ID_RE.fullmatch(proj) and jname and line):
                    return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "invalid_params"}, "error": "pool_lease_start 缺少合法 project/job_name/line"}
                if self._active_slots:
                    if (not p.get("append_slot") or req_iid != self.instance_id or cur or aid in self._completed_slots
                            or self._warm_state != "busy" or any(slot["lease_id"] != lid or slot.get("stage", "running") != "running"
                                                               for slot in self._active_slots.values())):
                        return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "busy_reject"}, "error": "热卡忙或槽位身份不匹配"}
                elif p.get("append_slot") or aid in self._pending_slots or self._warm_state not in ("warm_idle", "start_failed") or self._lease_q:
                    return {"ok": False, "rc": 2, "data": {"unexecuted": True, "reason": "state_reject"}, "error": "当前热卡状态禁止启动"}
                else:
                    self._slot_ops.clear()
                    for retired in self._completed_slots.keys() - self._pending_slots.keys():
                        try:
                            os.unlink(os.path.join(self._completion_dir, retired + ".acked"))
                        except FileNotFoundError:
                            pass
                        del self._completed_slots[retired]
                    self._warm_state = "starting"
                self._start_safe = True
                self._active_slots[aid] = dict(lease_id=lid, attempt_id=aid, lease_gen=gen, project=proj,
                                               job_name=jname, submitted_by=owner, stage="accepted", warm_state="starting",
                                               work_dir=os.path.join(self._safe_lease_dir(aid), "work"),
                                               lease_dir=self._safe_lease_dir(aid), ckpt_dir=os.path.join(self._safe_lease_dir(aid), "ckpt"),
                                               sync_mode=p.get("sync_mode"), require_drive_sync=bool(p.get("require_drive_sync")))
            else:
                if not cur or cur.get("lease_id") != lid or (p.get("release") and len(self._active_slots) > 1):
                    return {"ok": False, "rc": 2, "error": "租约身份不匹配或仍有其他活跃槽位"}
                cur.pop("reset_error", None)
                cur.update(lease_gen=gen, stage="accepted", warm_state="resetting")
                if p.get("autonomous_timeout"):
                    cur.update(autonomous_timeout=True, prev_gen=p.get("prev_gen", gen-1))
                if len(self._active_slots) == 1 and self._warm_state != "releasing":
                    self._warm_state = "resetting"
            self._refresh_idle_policy(p)
            self._lease_gen = max(self._lease_gen, gen)
            self._slot_ops[aid] = op_key, op_sig
            self._lease_stage = "accepted"
            self._lease_reset_error = None
            q_item = dict(p)
            q_item["lease_id"] = lid
            q_item["attempt_id"] = aid
            q_item["gen"] = gen
            self._lease_q.append((op, q_item, done_ev))
            self._ensure_lease_executor()
            self._lease_cv.notify_all()
            ack_data: Dict[str, Any] = {
                "accepted": True,
                "stage": "accepted",
                "lease_id": lid,
                "attempt_id": aid,
                "gen": gen,
                "warm_state": self._warm_state,
                "instance_id": self.instance_id,
            }
            if op == "pool_lease_start":
                ack_data["work_dir"] = os.path.join(self._safe_lease_dir(aid), "work")
                ack_data["jobs_name"] = self._norm_jobs_rel(str(p.get("jobs_name") or "jobs.txt"))
        if done_ev is not None:
            done_ev.wait(timeout=max(5.0, float(p.get("wait_timeout_s") or 30.0)))
            with self._lease_cv:
                ack_data.update(self._slot_ack_state(aid))
                if self._lease_reset_error:
                    ack_data["reset_error"] = self._lease_reset_error
        return {"ok": True, "rc": 0, "data": ack_data}

    def _safe_lease_dir(self, attempt_id: str) -> str:
        base = os.path.realpath(self.leases_root)
        target = os.path.realpath(os.path.join(base, attempt_id))
        if os.path.dirname(target) != base or os.path.basename(target) != attempt_id:
            raise ValueError("非法租约工作目录：%s" % target)
        return target

    def _worker_running(self) -> Optional[bool]:
        """临时 Agent 和独立看门狗共用本机探活，无法读取身份时保留未知态。"""
        try:
            common, _ = _slot_worker()
            pid = common.read_pid(os.path.join(self._host_dir(), "worker.pid"), strict=True)
            return common.alive(pid, ("labmon_worker",), strict=True)
        except (ImportError, OSError, ValueError, OverflowError, subprocess.SubprocessError):
            return None

    def _withdraw_slot(self, work_dir, previous=None):
        """撤登记成功后取同机时刻，供双方与 worker 状态时间比较。"""
        # 与 Worker.start 核登记至写 current 共用短锁，撤销返回后旧登记不可能再启动。
        with _slot_queue().reg_lock(home=self.worker_home, required=True):
            removed = self._clear_lease_queue_regs(work_dir, strict=True)
            # 未出现新登记时，重试不能把 worker 已跨过的结转边界往后推。
            return time.monotonic() if removed or previous is None else previous

    def _clear_lease_queue_regs(self, target_work_dir: Optional[str] = None, *, strict=False) -> bool:
        """仅清理归属当前槽位的队列注册，避免误清无关配置（P2-B）。"""
        qdir = os.path.join(self._host_dir(), "queues")
        if not target_work_dir:
            return False
        tw = os.path.realpath(target_work_dir)
        removed = False
        try:
            names = os.listdir(qdir)
        except FileNotFoundError:
            return False
        for fn in names:
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(qdir, fn)
            try:
                with open(fp, "r", encoding="utf-8") as fh:
                    qobj = json.load(fh)
                if isinstance(qobj, dict) and qobj.get("root") and os.path.realpath(qobj["root"]) == tw:
                    os.unlink(fp)
                    removed = True
            except FileNotFoundError:
                continue
            except (OSError, ValueError):
                if strict:
                    raise
        return removed

    def _slot_public(self, slot, key):
        """只接受已准备的本槽绑定，追加任务不继承首槽缓存。"""
        marker = os.path.join(self._safe_lease_dir(slot["attempt_id"]), "public.json")
        with open(marker, encoding="utf-8") as stream:
            ref = json.load(stream)
            if (os.fstat(stream.fileno()).st_nlink < 2 or not re.fullmatch("[a-f0-9]{32}", key) or ref["key"] != key
                    or any(slot[k] != ref[k] for k in ("attempt_id", "lease_id", "lease_gen"))):
                raise ValueError("公共缓存与租约不符")
        root = os.path.join(os.path.dirname(os.path.realpath(self.leases_root)), "public", key)
        if not ref["items"] or not all(os.path.exists(os.path.join(root, item)) for item in ref["items"]):
            raise ValueError("公共资源尚未就绪")
        return root

    @staticmethod
    def _lease_tmp(directory):
        path = os.path.join(os.path.realpath(directory), "tmp")
        os.makedirs(path, mode=0o700, exist_ok=True)
        if os.path.realpath(path) != os.path.abspath(path):
            raise ValueError("租约临时目录不能经链接改道")
        return path

    def _prepare_workspace(self, slot, *, cold=False):
        """新协议直接使用尝试根。旧版把输入移交同项目工作区，清单和环境留在原队列。"""
        queue = slot["work_dir"]
        owner = slot.get("submitted_by")
        if not owner:
            return queue
        if os.path.realpath(queue) != os.path.join(self._safe_lease_dir(slot["attempt_id"]), "work"):
            raise ValueError("输入目录不能经符号链接改道")
        if getattr(self, "_private_workspace", False):
            # 新协议输入随整份尝试移交，不把相对路径写入其他任务的项目根。
            marker = os.path.join(slot["lease_dir"], "input.json")
            if os.path.isfile(marker):
                with open(marker, encoding="utf-8") as stream:
                    if json.load(stream).get("shared"):
                        raise ValueError("共享输入无法确定归属")
            os.makedirs(queue, mode=0o700, exist_ok=True)
            stat = os.stat(slot["lease_dir"])
            slot["workspace_id"] = (stat.st_dev, stat.st_ino)
            return queue
        workspace = project_work_dir(owner, slot["project"], self.leases_root)
        if os.path.isdir(workspace):
            return workspace
        marker = os.path.join(slot["lease_dir"], "input.json")
        if os.path.isfile(marker):
            with open(marker, encoding="utf-8") as stream:
                if json.load(stream).get("shared"):
                    raise RuntimeError("准备期间原项目已退出，需重新拉取输入")
        os.makedirs(os.path.dirname(workspace), mode=0o700, exist_ok=True)
        if not os.path.isdir(queue):
            os.mkdir(workspace, mode=0o700)
            return workspace
        os.rename(queue, workspace)
        os.mkdir(queue, mode=0o700)
        if cold:
            jobs = slot["jobs_name"]
            for rel in (jobs, re.sub(r"\.txt$", ".env", jobs)):
                src = os.path.join(workspace, rel)
                dst = os.path.join(queue, rel)
                if os.path.isfile(src):
                    os.makedirs(os.path.dirname(dst), mode=0o700, exist_ok=True)
                    os.rename(src, dst)
        return workspace

    def _drop_workspace(self, aid):
        """调用方持有租约锁。已受理、启动中、运行中和待交付的同项目任务都持有引用。"""
        slot = self._active_slots.get(aid) or {}
        owner, project = slot.get("submitted_by"), slot.get("project")
        if getattr(self, "_private_workspace", False) or not owner or any(key != aid and other.get("submitted_by") == owner and other["project"] == project
                            for key, other in self._active_slots.items()):
            return
        workspace = project_work_dir(owner, project, self.leases_root)
        if os.path.isdir(workspace):
            shutil.rmtree(workspace)

    def _cleanup_lease_dir(self, ldir: str, work_dir: Optional[str] = None, *, expected=None) -> Tuple[bool, str]:
        """严格清理租约目录并核对目录与工作目录均已移除（P2-B）。"""
        if ldir and os.path.exists(ldir):
            try:
                self._drop_workspace(os.path.basename(ldir))
                shutil.rmtree(ldir)
            except (OSError, ValueError) as e:
                return False, "清理租约目录失败（%s）：%s" % (ldir, e)
            if os.path.exists(ldir):
                return False, "租约目录清理后仍存在（%s）" % ldir
        if work_dir and os.path.exists(work_dir):
            return False, "租约工作目录未随租约根目录清除（%s）" % work_dir
        return True, ""

    def _init_single_lease_sched(self, project: str) -> None:
        hdir = self._host_dir()
        os.makedirs(hdir, exist_ok=True)
        sf = os.path.join(hdir, "sched.json")
        cur: Dict[str, Any] = {}
        if os.path.isfile(sf):
            try:
                with open(sf, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read())
                if isinstance(raw, dict):
                    cur = raw
            except (OSError, ValueError):
                cur = {}
        cur["t"] = int(self._clock())
        cur["standalone"] = True
        cur["allowed_projects"] = [project]
        if "lease_deadline" not in cur:
            cur["lease_deadline"] = int(self.started_at + MAX_RUN_S)
        _write_atomic(sf, json.dumps(cur, ensure_ascii=False, separators=(",", ":")) + "\n")

    def _materialize_lease_job_line(self, jname: str, p: dict) -> str:
        """按原生 worker 唯一 `名称|命令` 规范物化单任务行并经 parse_job_lines 严格校验（P1-02）。"""
        raw_line = str(p.get("line") or "").strip()
        raw_cmd = str(p.get("cmd") or "").strip()
        if raw_line and "|" in raw_line:
            cand_line = raw_line
        elif raw_cmd:
            cand_line = "%s|%s" % (jname, raw_cmd)
        elif raw_line:
            cand_line = "%s|%s" % (jname, raw_line)
        else:
            raise RuntimeError("租约缺少可执行任务行或命令")
        if "\n" in cand_line or "\r" in cand_line:
            raise RuntimeError("租约单任务行禁止包含换行符")
        # 固化池/任务有效硬超时到行尾注释：复用 worker.pure 唯一入口绝不改命令正文（P1-K / P2-04）
        tm_eff = p.get("timeout_min")
        if isinstance(tm_eff, (int, float)) and not isinstance(tm_eff, bool) and float(tm_eff) > 0.0:
            wp_h = _load_worker_pure(self.worker_home, require="inject_tail_hint")
            tm_s = "%g" % float(tm_eff)
            if wp_h is not None:
                cand_line = wp_h.inject_tail_hint(cand_line, "timeout_min", tm_s)
            else:
                from labmon.worker import pure as _wp_fb  # pragma: no cover
                cand_line = _wp_fb.inject_tail_hint(cand_line, "timeout_min", tm_s)
        wp = _load_worker_pure(self.worker_home, require="parse_job_lines")
        if wp is not None:
            parsed = wp.parse_job_lines(cand_line + "\n")
            if len(parsed) != 1 or parsed[0][1] != jname:
                raise RuntimeError("租约清单行校验失败（期望唯一任务 %r，实得 %r）" % (jname, [x[1] for x in parsed]))
        else:
            head, sep, body = cand_line.partition("|")
            if not sep or head.strip() != jname or not body.strip():
                raise RuntimeError("租约清单行格式非法（须为 任务名|命令）：%r" % (cand_line[:80],))
        return cand_line

    def _pool_stopping(self):
        return (self._remote_stop.is_set() or self._stop.is_set() or self._closing or self._drained
                or self._release_waiting or self._want_unassign or self._warm_state == "releasing")

    def _clear_pool_drain(self):
        """只撤旧版保卡收尾写出的无署名、无期限整机排空。与 worker 的读改写互斥。"""
        common, _ = _slot_worker()
        path = os.path.join(self._host_dir(), "overrides.json")
        if not os.path.isdir(self._host_dir()):
            return
        with common.flock(path, required=True):
            try:
                with open(path, encoding="utf-8") as stream:
                    rows = json.load(stream)
            except FileNotFoundError:
                return
            keep = [o for o in rows if o["kind"] != "drain" or o.get("by") or o.get("target") or o.get("until")]
            if len(keep) != len(rows):
                _write_atomic(path, json.dumps(keep, ensure_ascii=False))
            if any(o["kind"] == "drain" and (not o.get("until") or o["until"] > self._clock()) for o in keep):
                raise RuntimeError("主机仍在排空，禁止接单")

    def _register_lease_queue(self, aid, wpath, work_dir, jobs_name, proj, w_env):
        if self._pool_stopping():
            raise RuntimeError("实例正在释放，禁止登记")
        if len(self._active_slots) == 1:
            self._clear_pool_drain()
        try:
            return _run_child(
                [_prefer_console_python(self.python_bin), wpath, "add", work_dir, jobs_name, "--project", proj, "--host", self.host_id],
                env=w_env, timeout=25,
            )
        except Exception as exc:  # noqa: BLE001 — 只有实际调用 add 后才可能已登记。
            setattr(exc, "uncertain", True)
            self._clear_lease_queue_regs(work_dir)
            raise

    def _run_pool_lease_start(self, p: dict) -> None:
        """在独立目录 /tmp/labmon/leases/<attempt_id>/ 物化单任务清单并交容器原生 labmon/worker/ 执行。"""
        lid = str(p["lease_id"]).strip()
        aid = str(p["attempt_id"]).strip()
        gen = int(p["gen"])
        proj = str(p["project"]).strip()
        jname = str(p["job_name"]).strip()
        with self._lease_cv:
            if self._active_slots.get(aid, {}).get("lease_gen") != gen:
                return
        jobs_name = self._norm_jobs_rel(str(p.get("jobs_name") or "jobs.txt"))
        mat_line = self._materialize_lease_job_line(jname, p)
        os.makedirs(self.leases_root, mode=0o700, exist_ok=True)
        lease_dir = self._safe_lease_dir(aid)
        work_dir = os.path.join(lease_dir, "work")
        workspace = self._prepare_workspace(self._active_slots[aid])
        out_dir = os.path.join(lease_dir, "out")
        ckpt_dir = os.path.join(lease_dir, "ckpt")
        # 将 QUEUE_STATE / QUEUE_LOGS 放于受控 work_dir 下（.state / .logs），严格满足 op_job_log 目录围栏（P1-12）
        st_dir = os.path.join(work_dir, ".state")
        log_dir = os.path.join(work_dir, ".logs")
        jobs_path = os.path.join(work_dir, jobs_name)
        for d in (lease_dir, work_dir, out_dir, ckpt_dir, st_dir, log_dir, os.path.dirname(jobs_path)):
            os.makedirs(d, mode=0o700, exist_ok=True)

        _write_atomic(jobs_path, "# labmon: par=1\n%s\n" % mat_line)
        hm_flag = self.high_mem if p.get("high_mem") is None else bool(p.get("high_mem"))
        pool_id = str(p.get("pool_id") or self.colab_pool or "")
        tmp_dir = self._lease_tmp(lease_dir)
        if not p.get("append_slot"):
            self.project = proj
            self.ckpt_dir = ckpt_dir
            self._require_drive_sync = bool(p.get("require_drive_sync"))
        lease_env = {
            "TMPDIR": tmp_dir,
            "LABMON_COLAB_POOL": pool_id,
            "LABMON_HIGH_MEM": "1" if hm_flag else "0",
            "LABMON_WORK_DIR": workspace,
            "LABMON_OUT_DIR": out_dir,
            "LABMON_CKPT_DIR": ckpt_dir,
            "LABMON_LEASE_ID": lid,
            "LABMON_ATTEMPT_ID": aid,
            "LABMON_LEASE_GEN": str(gen),
        }
        env_fields = dict(lease_env, QUEUE_STATE=st_dir, QUEUE_LOGS=log_dir)
        extra_env = p.get("env") if isinstance(p.get("env"), dict) else {}
        if extra_env.get("PIP_CACHE_DIR"):
            env_fields["PIP_CACHE_DIR"] = str(extra_env["PIP_CACHE_DIR"])
        env_path = re.sub(r"\.txt$", ".env", jobs_path)
        _write_atomic(env_path, "".join("%s=%s\n" % (key, shlex.quote(val)) for key, val in env_fields.items()))
        if p.get("public_key"):
            lease_env["LABMON_PUBLIC_ROOT"] = self._slot_public(self._active_slots[aid], p["public_key"])
        if not p.get("append_slot"):
            self._lease_env = lease_env
            # 单槽热启动沿用首单兜底。追加槽等看板下发完整策略，避免先于暂停和权重放行。
            self._init_single_lease_sched(proj)
        self._clear_lease_queue_regs(work_dir)

        wpath = os.path.join(self.worker_home, "labmon_worker.py")
        if not os.path.isfile(wpath):
            raise RuntimeError("缺少原生 labmon_worker.py（%s），无法启动租约任务" % wpath)
        # 登记追加槽时从显式挂载开始，避免复用首槽的公共根。
        w_env = self._build_worker_env(include_lease=False)
        w_env.setdefault("LABMON_PUBLIC_ROOT", "")
        w_env.update(lease_env)
        r_add = self._register_lease_queue(aid, wpath, work_dir, jobs_name, proj, w_env)
        if r_add.returncode != 0:
            self._clear_lease_queue_regs(work_dir)
            raise RuntimeError("登记租约清单失败：%s" % (r_add.stderr or r_add.stdout).strip())
        spawn_explicit_fail = False
        try:
            online = self._worker_running()
            if online is None:
                raise RuntimeError("无法核实 worker 是否在线")
            if not online:
                st_res = self._op_worker_start({"deploy": "if_missing", "standalone": True, "worker_home": self.worker_home, "python": self.python_bin})
                if not isinstance(st_res, dict) or not st_res.get("ok"):
                    spawn_explicit_fail = True
                    err_s = (st_res.get("error") or st_res.get("out") or "未知错误") if isinstance(st_res, dict) else "返回格式异常"
                    raise RuntimeError("拉起原生 worker 失败：%s" % err_s)
                if not self._worker_running():
                    raise RuntimeError("原生 worker 启动后未存活，拒绝上报 running")
        except Exception as start_exc:  # noqa: BLE001
            # P0-E：add 成功后失败默认 uncertain 隔离，仅当拉起明确返回 ok=False、无存活 worker 且无状态/日志产物才可判未执行
            self._clear_lease_queue_regs(work_dir)
            has_art = any(os.path.isdir(d) and bool(os.listdir(d)) for d in (st_dir, log_dir))
            if (not spawn_explicit_fail) or has_art or self._worker_running() is not False:
                setattr(start_exc, "uncertain", True)
            raise
        self._worker_ever_started = True
        dl_s = p.get("task_deadline_s")
        is_cpu = bool(p.get("is_cpu_only")) or (p.get("ngpu") == 0) or (str(self.accel or "").strip().upper() == "CPU")
        with self._lease_cv:
            # P1-B：写回 busy 前复检代次与待启动租约未被并发 reset 推进
            if self._active_slots.get(aid, {}).get("lease_gen") != gen:
                return
            self._gpu_used |= not is_cpu
            self._active_slots[aid] = {
                "env": lease_env, "submitted_by": p.get("submitted_by"),
                "workspace_id": self._active_slots[aid].get("workspace_id"),
                "stage": "running",
                "lease_id": lid,
                "attempt_id": aid,
                "lease_gen": gen,
                "project": proj,
                "job_name": jname,
                "jobs_name": jobs_name,
                "work_dir": work_dir,
                "out_dir": out_dir,
                "ckpt_dir": ckpt_dir,
                "lease_dir": lease_dir,
                "is_cpu_only": is_cpu,
                "sync_mode": p.get("sync_mode"), "require_drive_sync": bool(p.get("require_drive_sync")),
            }
            self._last_lease_identity = {
                "lease_id": lid,
                "attempt_id": aid,
                "lease_gen": gen,
                "project": proj,
            }
            self._warm_state = "busy"
            self._keepalive_idle = False
            self._lease_reset_error = None
            self._lease_stage = "running"
            self._start_safe = True
            self._idle_deadline = None
            self._active_slots[aid]["deadline"] = (self._mono() + float(dl_s)) if (isinstance(dl_s, (int, float)) and float(dl_s) > 0.0) else None
            if not p.get("append_slot"):
                self._task_deadline = self._active_slots[aid]["deadline"]
            self._saw_work = True

    def _remember_slot_groups(self, jobs, groups, aid):
        """出生时钟缺失的原组只能等它消失。先记全所有组，再逐一尝试停止。"""
        valid = True
        for job in jobs:
            pid = job.get("pid")
            if (aid and job.get("attempt_id") != aid) or type(pid) is not int or pid <= 1:
                valid = False
                continue
            birth = job.get("pstart")
            verified = type(birth) is int and birth > 0
            group = dict(attempt_id=job.get("attempt_id"), pid=pid, pstart=birth if verified else None)
            if group not in groups:
                groups.append(group)
                valid &= verified
        return valid

    def _stop_slot_groups(self, jobs, groups, grace=None, checked=0, aid=None):
        if not self._remember_slot_groups(jobs, groups, aid):
            return False
        opts = {} if grace is None else {"grace_s": grace}
        for group in groups[checked:]:
            if not group.get("pstart"):
                if _slot_worker()[1].is_pgrp_alive(group["pid"]):
                    return False
                continue
            if not _kill_pgrp(group["pid"], pstart=group["pstart"], worker_home=self.worker_home, **opts):
                return False
        return True

    def _stop_slot_compute(self, p, al, aid, shared):
        """保卡只撤目标登记，真正释卡才整机排空。两者均核对退出和结转证据。"""
        try:
            withdrawn = self._withdraw_slot(al["work_dir"], al.get("withdrawn_at"))
            with self._lease_cv:
                if aid in self._active_slots:
                    self._active_slots[aid]["withdrawn_at"] = withdrawn
            if not shared and p.get("release"):
                result = self._op_override({"action": "add", "kind": "drain", "worker_home": self.worker_home})
                if isinstance(result, dict) and result.get("ok") is False:
                    return False, "下发 drain 失败：%s" % (result.get("error") or result.get("out") or "")
        except Exception as e:  # noqa: BLE001
            return False, "下发 drain 异常：%s" % e

        online = self._worker_running()
        if online is None:
            return False, "无法核实 worker 是否在线"
        tick = self.worker_tick_s or 10.0
        window = min(25.0, max(2.0, tick + 5.0)) if tick >= 1 else max(0.5, tick * 3)
        deadline = time.monotonic() + window
        groups = al.setdefault("stop_groups", [])
        checked = 0
        while True:
            status = self._read_status_local()
            try:
                jobs = _slot_evidence(status if _valid_slot_status(status) else {}, aid, al, al["work_dir"])
            except (OSError, ValueError):
                return False, "无法核实槽位 current"
            # 截止回排只撤登记。若采样后已起跑，等待自然退出，不向进程组发信号。
            if p.get("idle_only") and jobs:
                return False, "截止回排时发现任务已启动，等待退出"
            if not self._stop_slot_groups(jobs, groups, float(p.get("grace_s") or self.grace_s), checked, aid):
                return False, "目标进程组未确认退出"
            if not _valid_slot_status(status):
                # 独占冷启动在拉起 worker 前撤回，没有可供结转的快照。
                if (not groups and not online and not shared and not getattr(self, "_worker_ever_started", False)
                        and not os.path.exists(os.path.join(self._host_dir(), "status.json"))):
                    return True, ""
                return False, "缺少有效 status.json，无法确认 drain 生效"
            if checked < len(groups):
                checked = len(groups)
                status = self._read_status_local()
            if not online and self._worker_running() is not False:
                return False, "worker 存活状态已变化，等待重新核验"
            state = _slot_compute_state(status, aid, shared=shared, work_dir=al["work_dir"], worker_alive=online,
                                        withdrawn_at=withdrawn, groups=groups,
                                        cleaned_ids=self._completed_slots)
            if state == "ended":
                if not shared:
                    retired = [al["work_dir"]] + [os.path.join(self._safe_lease_dir(key), "work") for key in self._completed_slots]
                    if not self._vm_queues_clear(status, retired):
                        return False, "整机仍有活动队列或无法核实的登记"
                return True, ""
            if not online:
                return False, "worker 已退出，目标进程组仍未确认退出"
            if time.monotonic() >= deadline:
                if self._worker_running() is not False:
                    return False, "等待本代 drain 或目标进程组退出超时"
                online = False
                continue
            time.sleep(0.1)

    def _prepare_slot_cleanup(self, aid, al, expected, reason):
        """独立看门狗可在确认撤权后隔离未交付结果。旧协议保持阻断。"""
        return False, reason

    def _run_pool_lease_reset(self, p: dict) -> None:
        """按代次撤登记，确认进程退出、结转与交付。末任务复核显存后保卡或释放。"""
        lid = str(p.get("lease_id") or "").strip()
        aid = str(p.get("attempt_id") or "").strip()
        gen = int(p.get("gen") or self._lease_gen)
        with self._lease_cv:
            slot = self._active_slots.get(aid, {})
            expected = (p.get("instance_id") or self.instance_id, aid, lid, gen)

            def matches():
                current = self._active_slots.get(aid, {})
                return expected == (self.instance_id, current.get("attempt_id"), current.get("lease_id"), current.get("lease_gen"))

            if not matches():
                return
            slot.setdefault("stop_groups", [])
            al = dict(slot)
            shared = len(self._active_slots) > 1
        if shared and al.get("stage") == "exited" and not getattr(self, "_private_workspace", False):
            proc_ok, proc_err = True, ""
        else:
            proc_ok, proc_err = self._stop_slot_compute(p, al, aid, shared)
        if proc_ok:
            with self._lease_cv:
                if not matches():
                    return
                self._lease_stage = "exited"
                self._active_slots[aid]["stage"] = "exited"
            self._wake_sync.set()

        # P0-D：强制等待 C1 断点/产物同步收敛（启用 require_drive_sync 时缺少状态文件也视为未确认，绝不默认 True 删目录）
        sync_ok, sync_err = True, ""
        if proc_ok:
            sync_ok, sync_err = self._wait_slot_delivery(aid, al, required=p.get("require_drive_sync"))
            if sync_ok is None:
                self._schedule_slot_retry(p)
                return
        isolate = not sync_ok and not p.get("release") and getattr(self, "_private_workspace", False)
        # 先让本槽以 exited 身份送完尾记录，再允许看门狗删目录、看板按 cleaned 撤权。
        if proc_ok and (sync_ok or isolate) and not self._flush_pending_tails(budget_s=15.0, include_log=False, shared=shared):
            if shared:
                self._schedule_slot_retry(p)
                return
            proc_ok = False
            proc_err = "旧租约增量记录未排空确认，阻断复用"
        if proc_ok and isolate:
            try:
                sync_ok, sync_err = self._prepare_slot_cleanup(aid, al, expected, sync_err)
            except (OSError, ValueError):
                sync_ok, sync_err = False, "隔离目录写入或归属核验失败"
            if sync_ok is None:
                self._schedule_slot_retry(p)
                return

        # 核查显存归零防 OOM（纯 CPU 任务按显式标志跳过；GPU 任务未知/N/A/不可解析/非零残留一律阻断，P1-A）
        is_cpu = al.get("is_cpu_only") is True
        skip_gpu = shared or (is_cpu and not self._gpu_used)
        vram_ok, vram_err = (True, "") if (skip_gpu or not proc_ok) else self._vram_check_fn()

        self._clear_lease_queue_regs(al.get("work_dir"))
        if not shared and not p.get("release") and not self._pool_stopping() and proc_ok and sync_ok:
            try:
                self._clear_pool_drain()
            except (OSError, ValueError, RuntimeError) as exc:
                proc_ok, proc_err = False, "无法撤销旧排空指令：%s" % exc
        # 按原指令四元组核验。清理、撤销身份与代次升级共用一把锁。
        with self._lease_cv:
            if not matches():
                return
            # 严守 P0-D & P2-B：sync_ok=False 严禁删目录；清理租约目录须核对成功且工作目录一并清除
            dir_ok, dir_err = True, ""
            cleaned_ok = bool(proc_ok and sync_ok and vram_ok)
            if cleaned_ok:
                aid_clean = str(aid or (al.get("attempt_id") if al else "") or "").strip()
                ldir_target = str(al.get("lease_dir") or "").strip()
                if not ldir_target and aid_clean and _ATTEMPT_ID_RE.fullmatch(aid_clean):
                    try:
                        cand_ld = self._safe_lease_dir(aid_clean)
                        if os.path.isdir(cand_ld):
                            ldir_target = cand_ld
                    except ValueError:
                        ldir_target = ""
                if ldir_target or al.get("work_dir"):
                    dir_ok, dir_err = self._cleanup_lease_dir(ldir_target, work_dir=al.get("work_dir"), expected=expected)
                if dir_ok and not shared:
                    self._lease_env = {}
                    self.ckpt_dir = None
                    self._require_drive_sync = False

            want_release = bool(p.get("release"))
            mnow = self._mono()
            ident: Dict[str, Any] = {
                "lease_id": lid or al.get("lease_id"),
                "attempt_id": aid or al.get("attempt_id"),
                "lease_gen": gen,
                "project": al.get("project") or self.project,
            }
            if al.get("autonomous_timeout"):
                ident.update(autonomous_timeout=True, prev_gen=al["prev_gen"])
            if shared:
                if not (proc_ok and sync_ok and dir_ok):
                    self._active_slots[aid].update(warm_state="reset_blocked", stage="reset_blocked" if sync_ok else "sync_failed",
                                                   reset_error=proc_err or sync_err or dir_err)
                    return
                self._remember_completed_slot(dict(self._slot_report(dict(ident, stage="cleaned")), **self._active_slots[aid].get("guard_report", {})))
                self._active_slots.pop(aid)
                self._warm_state = "busy"
                first = self._active_lease or {}
                self._lease_env = first.get("env") or {}
                self.project = first.get("project", self.project)
                self._task_deadline = first.get("deadline")
                self.ckpt_dir = first.get("ckpt_dir")
                self._require_drive_sync = bool(first.get("require_drive_sync"))
                return
            if not (proc_ok and sync_ok and vram_ok and dir_ok):
                # 保留原槽、目录和代次。未确认的交付或清理不能进入释放等待。
                self._lease_stage = "reset_blocked" if sync_ok else "sync_failed"
                self._warm_state = "reset_blocked"
                self._lease_reset_error = sync_err or proc_err or vram_err or dir_err
                self._active_slots[aid].update(warm_state=self._warm_state, stage=self._lease_stage,
                                               reset_error=self._lease_reset_error)
                self._keepalive_idle = self._drained = self._want_unassign = self._release_waiting = False
                self._release_confirm_deadline = None
                return
            self._active_slots.pop(aid)
            self._gpu_used = False
            self._lease_gen = gen
            self._last_lease_identity = ident
            self._task_deadline = None
            if want_release:
                self._begin_clean_release(p, mnow)
            else:
                self._lease_stage = "cleaned"
                self._warm_state = "warm_idle"
                self._keepalive_idle = True
                self._lease_reset_error = None
                self._release_waiting = False
                self._release_confirm_deadline = None
                self._idle_deadline = None

    def _refresh_idle_policy(self, data):
        # 仅投影看板确认的空闲时长。配置变化不重启计时，离线不凭本地时钟申请停机。
        if self.colab_pool and data.get("idle_release_s") is not None:
            self.idle_release_s = float(data["idle_release_s"])
            elapsed = data.get("idle_elapsed_s")
            self._idle_deadline = (self._mono() + self.idle_release_s - elapsed
                                   if self._warm_state == "warm_idle" and elapsed is not None else None)

    def _begin_clean_release(self, p, mnow):
        self._lease_stage = "cleaned"
        self._warm_state = "releasing"
        self._keepalive_idle = False
        self._lease_reset_error = None
        self._drained = True
        self._want_unassign = True
        self._finish_reason = str(p.get("reason") or "停止任务并释放热卡")
        self._release_confirm_deadline = mnow + self.release_confirm_s
        self._release_waiting = True
        if not self._managed_release:
            self._remote_stop.set()

    def _schedule_slot_retry(self, payload):
        retry = threading.Timer(5, self._retry_slot_delivery, args=(payload,))
        retry.daemon = True
        retry.start()

    def _retry_slot_delivery(self, payload):
        """供给端尚未确认交付时只重查当前槽。最后一槽仍需整机排空。"""
        with self._lease_cv:
            slot = self._active_slots.get(payload["attempt_id"])
            if not self._stop.is_set() and slot and slot["lease_gen"] == payload["gen"] and slot["stage"] == "exited":
                self._lease_q.append(("pool_lease_reset", payload, None))
                self._lease_cv.notify_all()

    def _check_pool_deadlines(self) -> bool:
        """本地仅执行任务截止和明确释卡后的确认截止。"""
        if not self.colab_pool:
            return False
        mnow = self._mono()
        timeouts = []
        should_exit = False
        with self._lease_cv:
            if self._release_confirm_deadline is not None and mnow >= self._release_confirm_deadline:
                self._finish_reason = self._finish_reason or "收尾释卡确认超时，退出守护"
                self._want_unassign = True
                should_exit = True
            elif self._warm_state == "busy":
                for aid, slot in self._active_slots.items():
                    deadline = slot.get("deadline", self._task_deadline)
                    if deadline is not None and mnow >= deadline and slot.get("stage", "running") == "running":
                        gen = slot["lease_gen"]
                        timeouts.append(dict(lease_id=slot["lease_id"], attempt_id=aid, gen=gen+1, prev_gen=gen,
                                             autonomous_timeout=True, release=False, reason="任务执行超过截止时间"))
        for reset in timeouts:
            self._enqueue_pool_op("pool_lease_reset", reset)
        return should_exit

    def execute_op(self, op: str, payload: dict) -> dict:
        """临时 Agent 仅托管本实例唯一的 worker_home / data_root：将远端控制指令的目录与解释器字段对齐本实例实际目录，
        杜绝预颁发令牌场景两端路径漂移导致停止/暂停/队列终止落到旧目录（#739）；
        Colab 池托管实例额外允许白名单 pool_lease_start / pool_lease_reset 经串行租约执行器异步处理（#1171）。"""
        p = dict(payload) if isinstance(payload, dict) else {}
        if op in COLAB_POOL_OPS:
            if not self.colab_pool:
                return {"ok": False, "rc": 2, "error": "拒绝执行池租约指令（当前非 Colab 池托管实例）：%s" % op}
            return self._enqueue_pool_op(op, p)
        if "worker_home" in p or op in (
            "worker_start", "worker_stop", "worker_cmd", "override",
            "clear_stopped", "clear_overrides", "reset_hist", "project_worker_state", "queue_kill",
        ):
            p["worker_home"] = self.worker_home
        if ("data_root" in p and p.get("data_root")) or op in ("ping", "project_init"):
            p["data_root"] = self.data_root
        if "python" in p:
            p["python"] = self.python_bin
        return super().execute_op(op, p)

    def _extra_sync_fields(self, *, status: Optional[dict] = None, probe: Optional[dict] = None) -> Dict[str, Any]:
        self._refresh_phase(status=status, probe=probe)
        with self._lease_cv:
            meta = self._build_ephemeral_meta()
            if status and self._completed_slots:
                self._prune_retired_status(status, meta["pool_lease"], list(self._completed_slots.values()))
        if status is not None:
            self._initial_gpus = []
        elif self._initial_gpus:
            meta["gpus"] = self._initial_gpus
        return {"ephemeral_meta": meta}

    @staticmethod
    def _prune_retired_status(status, lease, done):
        """worker 的作废历史、磁盘映射等可能跨轮缓存。只裁本次上传副本，增量文件仍须逐条送达。"""
        # 同项目可同时占多槽，旧快照不能把已撤权尝试当成邻槽的运行记录。
        if not lease["active_slots"] and lease.get("stage") == "cleaned":
            done.append(lease)
        retired = {s["project"] for s in done if s.get("project")}
        retired.difference_update(s.get("project") for s in lease["active_slots"])
        completed = {s["attempt_id"] for s in done if s.get("attempt_id")}
        for rows in list(status.values()) + [(status.get("plan") or {}).get("lanes")]:
            if isinstance(rows, list):
                rows[:] = [r for r in rows if not isinstance(r, dict)
                           or (r.get("project") not in retired and r.get("attempt_id") not in completed)]
        if status.get("overrides"):
            status["overrides"] = [r for r in status["overrides"]
                                   if r.get("kind") not in ("pause", "focus") or r.get("target") not in retired]
        storage = status.get("storage") or {}
        if storage.get("projects"):
            storage["projects"] = {k: p for k, p in storage["projects"].items() if p not in retired}

    def _resolve_job_logs_dir(self, root: str, jobs_rel: str) -> Optional[str]:
        """从清单旁 .env 解析 QUEUE_LOGS（与 probe.py 同口径），供未跑 probe 时直接读取任务日志 PHASE。"""
        osutil = _load_worker_osutil(self.worker_home)
        if not hasattr(osutil, "queue_dirs"):
            return None
        env_rel = re.sub(r"\.txt$", ".env", jobs_rel)
        ep = os.path.join(root, env_rel)
        env_txt = ""
        try:
            with open(ep, "r", encoding="utf-8", errors="replace") as fh:
                env_txt = fh.read()
        except FileNotFoundError:
            pass
        except OSError:
            return None
        return osutil.queue_dirs(root, env_txt)[1]

    def _refresh_phase(self, *, status: Optional[dict] = None, probe: Optional[dict] = None) -> None:
        """从在跑任务日志汇总当前实例级 phase（#786）：
        - 保修期（_grace_until 有效）优先保持 grace；
        - 优先复用本轮 probe 已解析的在跑任务 phase；未跑 probe 时从 status.running 对应日志用 worker/pure.py 唯一实现读取；
        - 多路混排经 worker.pure.aggregate_phases 汇总，确保有任意 running 路时实例级绝不误豁免。"""
        if self._grace_until is not None:
            self._phase = "grace"
            return
        wp = _load_worker_pure(self.worker_home, require="aggregate_phases")
        if wp is None:
            return
        phases: List[Optional[str]] = []
        found_from_probe = False
        if isinstance(probe, dict) and isinstance(probe.get("queues"), dict):
            for qv in probe["queues"].values():
                if not isinstance(qv, dict):
                    continue
                for cur in qv.get("current") or ():
                    if isinstance(cur, dict) and cur.get("alive"):
                        found_from_probe = True
                        phases.append(cur.get("phase") or "running")
        if not found_from_probe and isinstance(status, dict):
            for r in status.get("running") or ():
                if not isinstance(r, dict):
                    continue
                name = r.get("name")
                root = r.get("root")
                qrel = r.get("queue")
                if not (isinstance(name, str) and name and isinstance(root, str) and root and isinstance(qrel, str) and qrel):
                    phases.append("running")
                    continue
                ldir = self._resolve_job_logs_dir(root, qrel)
                ph = self._read_cached_log_phase(wp, os.path.join(ldir, name + ".log")) if ldir else None
                phases.append(ph or "running")
        self._phase = wp.aggregate_phases(phases)

    def request_remote_stop(self) -> None:
        self._remote_stop.set()
        self._wake_sync.set()

    def _on_sync_response(self, resp: dict) -> None:
        with self._lease_cv:
            self._refresh_idle_policy(resp)
            if resp.get("ok") is True:
                self._ack_completed_slots(resp.get("completed_slot_acks"))
        if isinstance(resp, dict) and resp.get("action") == "stop":
            if not self._remote_stop.is_set():
                _log("收到看板远程停止指令（sync），准备优雅终止并释放实例")
            self.request_remote_stop()

    def _on_poll_response(self, resp: dict) -> bool:
        if isinstance(resp, dict) and resp.get("action") == "stop":
            if not self._remote_stop.is_set():
                _log("收到看板远程停止指令（poll），立即触发优雅终止并释放实例")
            self.request_remote_stop()
            return True
        return False

    def register(self) -> Dict[str, Any]:
        """向看板 POST /api/ephemeral/register 注册临时 Agent 实例并切换为临时受限 Agent 令牌。"""
        if self._registered:
            return {"ok": True, "host_id": self.host_id, "instance_id": self.instance_id}
        gpus, auto_accel = _detect_local_gpus()
        if not self.accel:
            self.accel = auto_accel
        body: Dict[str, Any] = {
            "kind": "ephemeral",  # 托管 Colab 由供给端预发实例令牌，不走公开注册。
            "project": self.project,
            "host_id": self.host_id,
            "instance_id": self.instance_id,
            "label": self.label,
            "worker_home": self.worker_home,
            "data_root": self.data_root,
            "local_dir": self.local_dir,
            "python": self.python_bin,
            "ttl_s": self.ttl_s,
            "started_at": self.started_at,
            "client_t": self._clock(),
            "accel": self.accel,
            "gpus": gpus,
            "storage": _statvfs_storage(self.drive_root, self.data_root),
        }
        if self.cu_rate is not None:
            body["cu_rate"] = self.cu_rate
        if self.artifact_dir:
            body["artifact_dir"] = self.artifact_dir
        code, resp = self.http.request("POST", "/api/ephemeral/register", body=body, timeout=30.0)
        if code != 200 or not isinstance(resp, dict) or not resp.get("agent_token"):
            err = resp.get("error") if isinstance(resp, dict) else ""
            raise RuntimeError("注册临时 Agent 主机失败（HTTP %s）：%s" % (code, err or "未知错误"))
        self.http.set_token(str(resp["agent_token"]))
        self._reg_token = None
        self._registered = True
        if isinstance(resp.get("init_put"), dict):
            self._init_put = dict(resp["init_put"])
        elif isinstance(resp.get("hist_shared"), dict):
            self._init_put = {"hist_shared.json": resp["hist_shared"]}
        os.environ.pop("LABMON_TOKEN", None)
        return resp

    def _ensure_local_sched(self) -> None:
        """启动 worker 前原子落盘服务端初始化 put 载荷（完整 sched.json 含项目 pause/focus/weight、hist_shared.json、deps_board.json 等），
        绝不在暂停配置生效前抢跑任务（#739）。"""
        hdir = self._host_dir()
        os.makedirs(hdir, exist_ok=True)
        wrote_sched = False
        for fname, content in (self._init_put or {}).items():
            if not isinstance(fname, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", fname):
                continue
            if not isinstance(content, dict):
                continue
            _write_atomic(os.path.join(hdir, fname), json.dumps(content, ensure_ascii=False, separators=(",", ":")) + "\n")
            if fname == "sched.json":
                wrote_sched = True
        sf = os.path.join(hdir, "sched.json")
        local_dl = int(self.started_at + MAX_RUN_S)
        if not wrote_sched and not os.path.isfile(sf):
            self._init_single_lease_sched(self.project)
        elif os.path.isfile(sf):
            # 预颁发令牌由本机预注册时，服务端初始 lease_deadline 可能按预注册时刻暂算；
            # 保留服务端下发的完整 pause/focus/weight/allowed_projects，仅在本地实测开机时刻更早时收紧 lease_deadline（#851）
            try:
                with open(sf, "r", encoding="utf-8") as fh:
                    cur = json.loads(fh.read())
                if isinstance(cur, dict):
                    cur_dl = cur.get("lease_deadline")
                    if not isinstance(cur_dl, (int, float)) or isinstance(cur_dl, bool) or cur_dl > local_dl:
                        cur["lease_deadline"] = local_dl
                        _write_atomic(sf, json.dumps(cur, ensure_ascii=False, separators=(",", ":")) + "\n")
            except (OSError, ValueError):
                pass

    def _check_drive_mount(self):
        wp = _load_worker_pure(self.worker_home, require="check_drive_mount")
        if wp is None or not self.drive_root:
            raise RuntimeError("无法核验 --drive-root，请指定已挂载的目录并使用完整的 worker 包")
        wp.check_drive_mount(self.drive_root)

    def _prepare_initial_queue(self) -> Tuple[str, str]:
        """解析初始 --jobs 清单，保证 QUEUE_STATE 与队列锁落容器本地盘，绝不依赖 Drive FUSE 锁。"""
        assert self.jobs_file
        raw_j = self.jobs_file.strip()
        if self.root_dir:
            root = self.root_dir
            if os.path.isabs(raw_j):
                rel = os.path.relpath(_expand(raw_j), root)
            else:
                rel = raw_j
            jp = os.path.abspath(os.path.join(root, rel))
        else:
            jp = _expand(raw_j)
            root = os.path.dirname(jp)
            rel = os.path.basename(jp)
        if not os.path.isfile(jp):
            raise RuntimeError("找不到初始任务清单文件：%s" % jp)
        if self.par is not None:
            ops_mod = _load_worker_ops(self.worker_home)
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            if ops_mod is not None:
                new_txt = ops_mod.rewrite_par_header(txt, int(self.par))
            else:
                new_txt = "# labmon: par=%d\n%s" % (int(self.par), txt)
            _write_atomic(jp, new_txt)
        # 若清单旁无 .env，或 .env 中的 QUEUE_STATE/QUEUE_LOGS 是旧实例自动生成的外置运行目录，
        # 统一复用 worker.pure.external_run_dirs + rewrite_queue_env 指向当前实例的容器本地盘目录，
        # 同时完整保留 .env 中用户自定义的其余环境变量（#739）
        env_rel = re.sub(r"\.txt$", ".env", rel)
        ep = os.path.join(root, env_rel)
        wp = _load_worker_pure(self.worker_home, require="external_run_dirs")
        if wp is None:
            raise RuntimeError("缺少 worker/pure.py（external_run_dirs），无法生成容器本地盘队列运行目录")
        st_dir, log_dir, _slug = wp.external_run_dirs(self.data_root, self.project, root, rel)
        auto_mark = "# labmon-auto-ext-runs"
        if not os.path.isfile(ep):
            os.makedirs(st_dir, exist_ok=True)
            os.makedirs(log_dir, exist_ok=True)
            env_body, _, _ = wp.rewrite_queue_env(auto_mark + "\n", st_dir, log_dir)
            _write_atomic(ep, env_body)
        else:
            try:
                with open(ep, "r", encoding="utf-8", errors="replace") as fh:
                    old_env = fh.read()
            except OSError:
                old_env = ""
            need_rewrite = auto_mark in old_env
            if not need_rewrite:
                # 已有自定义 .env 但缺少 QUEUE_STATE / QUEUE_LOGS 时同样补齐指向容器本地盘，
                # 防止默认落回 Drive FUSE 引发文件锁失败，同时完整保留用户自定义变量（#739）；
                # 以及兼容先前未带标记自动生成的外置运行目录
                runs_seg = "/runs/%s/" % self.project
                osutil = _load_worker_osutil(self.worker_home)
                if not hasattr(osutil, "queue_dirs"):
                    raise RuntimeError("缺少 worker/osutil.py（queue_dirs），无法核对清单运行目录")
                for val in osutil.queue_dirs("", old_env, state="", logs=""):
                    if not val:
                        need_rewrite = True
                        break
                    if wp.is_abs_path(val) and runs_seg in wp.norm_path(val) and not wp.path_under(val, root) and not wp.path_under(val, self.data_root):
                        need_rewrite = True
                        break
            if need_rewrite:
                os.makedirs(st_dir, exist_ok=True)
                os.makedirs(log_dir, exist_ok=True)
                base_txt = old_env if auto_mark in old_env else (auto_mark + "\n" + old_env)
                env_body, _, _ = wp.rewrite_queue_env(base_txt, st_dir, log_dir)
                _write_atomic(ep, env_body)
        # 冷启动清单也固化独立环境，worker 重启时不能继承后来者的尝试身份。
        if getattr(self, "colab_pool", "") and (getattr(self, "_active_lease", None) or {}).get("submitted_by"):
            with open(ep, encoding="utf-8") as stream:
                body = stream.read()
            values = ["%s=%s" % (key, shlex.quote(value)) for key, value in self._lease_env.items()]
            _write_atomic(ep, body.rstrip() + "\n" + "\n".join(values) + "\n")
        return root, rel

    def start_local_worker(self) -> None:
        """在容器本地盘拉起统一 labmon_worker.py 并按需登记初始 --jobs 清单。"""
        os.makedirs(self.data_root, exist_ok=True)
        os.makedirs(self.worker_home, exist_ok=True)
        os.makedirs(self.local_dir, exist_ok=True)
        wpath = os.path.join(self.worker_home, "labmon_worker.py")
        if not os.path.isfile(wpath):
            ok, msg = self.ensure_bundle(force=True)
            if not ok or not os.path.isfile(wpath):
                raise RuntimeError("准备统一 worker 代码失败：%s" % msg)
        self._ensure_local_sched()
        env = self._build_worker_env()
        if self.jobs_file:
            root, rel = self._prepare_initial_queue()
            r_add = _run_child(
                [_prefer_console_python(self.python_bin), wpath, "add", root, rel, "--project", self.project, "--host", self.host_id],
                env=env, timeout=25,
            )
            if r_add.returncode != 0:
                raise RuntimeError("登记初始清单失败：%s" % (r_add.stderr or r_add.stdout).strip())
        res = self._op_worker_start({
            "deploy": "if_missing",
            "standalone": True,
            "worker_home": self.worker_home,
            "python": self.python_bin,
        })
        if not res.get("ok"):
            raise RuntimeError("启动统一 worker 失败：%s" % (res.get("error") or res.get("out") or ""))
        self._worker_ever_started = True

    def _read_status_local(self) -> Optional[dict]:
        sp = os.path.join(self._host_dir(), "status.json")
        if not os.path.isfile(sp):
            return None
        try:
            with open(sp, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            return json.loads(raw) if raw else None
        except (OSError, ValueError):
            return None

    def _vm_queues_clear(self, status, retired=()):
        """仅忽略已撤登记的旧快照。实时登记始终参与检查，读不到或结果缺项也阻断释放。"""
        roots = {os.path.realpath(root) for root in retired if root}
        try:
            waits = {os.path.realpath(w["root"]) for w in status.get("waiting", []) if w.get("root")}
            queues = []
            for q in status.get("queues", []):
                if not isinstance(q, dict) or not q.get("root"):
                    return False
                root = os.path.realpath(q["root"])
                # 清表后可能还留有本轮已核准的等待项。单凭目录相同不能忽略非空重排清单。
                if not q.get("empty") and not (root in roots and root in waits):
                    return False
                if root not in roots:
                    queues.append(q)
            return not self._inspect_live_queues(dict(status, queues=queues), strict=True)[0]
        except (OSError, TypeError, ValueError):
            return False

    def _inspect_live_queues(self, st: dict, *, strict=False) -> Tuple[bool, bool]:
        """实时核对磁盘上全部已登记队列（合并 status.queues 与本地 queues/*.json），返回 (has_active, has_failed)：
        - has_active：存在任意 pending / running / verify 任务（消除 queue retry / queue add / worker add 后，
          磁盘标记已变但 worker 尚未刷新 status.json 的空窗期误释放，#739）；
        - has_failed：存在任意未清除的 .failed 失败任务。"""
        seen = set()
        items: List[Dict[str, str]] = []
        for q in list(st.get("queues") or []) + list(self._read_local_regs(self._host_dir(), strict=strict) or []):
            if not isinstance(q, dict) or not q.get("root") or not q.get("jobs"):
                if strict:
                    return True, False
                continue
            key = (str(q["root"]), str(q["jobs"]))
            if key in seen:
                continue
            seen.add(key)
            items.append({"root": key[0], "jobs": key[1]})
        if not items:
            return False, False
        ops_mod = _load_worker_ops(self.worker_home)
        if ops_mod is None:
            return strict, False
        res = ops_mod.run_op("queue_ls", {"items": items}, allow_shared=False)
        if strict and (not res.get("ok") or len(res.get("items") or []) != len(items)):
            return True, False
        has_active = False
        has_failed = False
        for it in res.get("items") or []:
            if strict and (not isinstance(it, dict) or it.get("error") or not isinstance(it.get("rows"), list)):
                return True, False
            if not isinstance(it, dict):
                continue
            if it.get("running"):
                has_active = True
            for row in it.get("rows") or []:
                if isinstance(row, dict) and row.get("status") in ("pending", "running", "verify"):
                    has_active = True
                    break
            if it.get("failed"):
                has_failed = True
        return has_active, has_failed

    def _check_lifecycle(self) -> bool:
        """检查临时实例生命周期状态机；返回 True 表示应退出主循环进入收尾释放。"""
        if self._remote_stop.is_set() or self._stop.is_set():
            return True
        if self._check_pool_deadlines():
            return True
        if self.colab_pool and self._warm_state in ("warm_idle", "resetting"):
            return False
        if self.ckpt_dir:
            cur_tok = str((self._read_drive_sync_state() or {}).get("observed_token") or "")
            if cur_tok != self._last_sync_tok:
                self._last_sync_tok = cur_tok
                self._wake_sync.set()
        if self.colab_pool or not self._auto_exit:
            return False
        st = self._read_status_local()
        if not isinstance(st, dict):
            return False
        running = st.get("running") or []
        waiting = st.get("waiting") or []
        queues = st.get("queues") or []
        if running or waiting or any(isinstance(q, dict) and not q.get("empty") for q in queues):
            self._saw_work = True
            changed = (self._grace_until is not None) or (self._handover_until is not None) or (self._unassign_at is not None)
            self._grace_until = None
            self._handover_until = None
            self._unassign_at = None
            if self._phase == "grace":
                self._phase = "running"
            if changed:
                self._wake_sync.set()
            return False
        # 检查是否已有完成的 usage 记录（极短任务在两次轮询间已完成）
        if not self._saw_work:
            uf = os.path.join(self._host_dir(), "usage.jsonl")
            if os.path.isfile(uf) and os.path.getsize(uf) > 0:
                self._saw_work = True
            elif self.jobs_file and queues and all(isinstance(q, dict) and q.get("empty") for q in queues):
                self._saw_work = True
        if not self._saw_work:
            return False
        if not queues or not all(isinstance(q, dict) and q.get("empty") for q in queues):
            return False

        now = self._clock()
        has_live_active, has_failed = self._inspect_live_queues(st)
        if has_live_active:
            # 实时磁盘队列已有 pending/running/verify 任务（如刚执行完 queue retry / queue add / worker add，
            # worker 尚未跑下一轮 tick 刷新 status.json）：取消保修/交棒/释放判定，等待 worker 接续执行（#739）
            changed = (self._grace_until is not None) or (self._handover_until is not None) or (self._unassign_at is not None)
            self._grace_until = None
            self._handover_until = None
            self._unassign_at = None
            if self._phase == "grace":
                self._phase = "running"
            if changed:
                self._wake_sync.set()
            return False
        if has_failed and self.fail_grace > 0.0:
            if self._grace_until is None:
                self._grace_until = now + self.fail_grace
                self._phase = "grace"
                _log("存在失败任务，进入 %.0f 秒失败热停保修期（可原地修复后 queue retry 或远程停止）" % self.fail_grace)
                self._wake_sync.set()
            if now >= self._grace_until:
                self._finish_reason = "任务失败，保修期满自动释放"
                self._want_unassign = True
                return True
            return False

        if self.keep_vm:
            if self._handover_until is None:
                self._handover_until = now + self.handover_grace
                _log("当前队列已跑完，开启 --keep-vm 进入 %.0f 秒交棒待命（可继续 queue add 或远程停止）" % self.handover_grace)
                self._wake_sync.set()
            if now >= self._handover_until:
                self._finish_reason = "交棒待命超时自动释放"
                self._want_unassign = True
                return True
            return False

        if self.unassign_delay > 0.0:
            if self._unassign_at is None:
                self._unassign_at = now + self.unassign_delay
                _log("全部任务已结束，将在 %.0f 秒后自动释放实例" % self.unassign_delay)
            if now >= self._unassign_at:
                self._finish_reason = "队列任务已全部完成，延迟宽限结束自动释放"
                self._want_unassign = True
                return True
            return False

        if self.unassign:
            self._want_unassign = True
        self._finish_reason = "队列任务已全部完成，自动释放" if self.unassign else "队列任务已全部完成"
        return True

    def _tail_sizes(self) -> Optional[List[int]]:
        sizes: List[int] = []
        for fname in ("events.jsonl", "usage.jsonl"):
            try:
                sizes.append(os.path.getsize(os.path.join(self._host_dir(), fname)))
            except FileNotFoundError:
                sizes.append(0)
            except OSError:
                return None
        return sizes

    def _has_pending_tail(self) -> bool:
        """文件截短或大小不明也须重查，不能把读取失败视作已确认。"""
        sizes = self._tail_sizes()
        return sizes is None or any(size > 0 and size != off for size, off in zip(sizes, (self._ev_offset, self._usage_offset)))

    def _flush_pending_tails(self, *, budget_s: float = 15.0, max_rounds: int = 64, include_log: bool = True,
                             shared: bool = False) -> bool:
        """共享槽只等游标覆盖退出时的文件末尾，邻槽持续追加的记录由后续同步接续。末槽仍须整机排空。"""
        deadline = time.monotonic() + max(0.05, float(budget_s))
        fails = 0
        log_pending = bool(include_log and os.path.isfile(os.path.join(self._host_dir(), "worker.log")))
        ends = self._tail_sizes() if shared else None
        if shared and ends is None:
            return False
        if ends and (0 < ends[0] < self._ev_offset or 0 < ends[1] < self._usage_offset):
            ends = None  # 文件已截短，按常规排空路径重读新文件

        def drained():
            if ends is not None:
                return self._ev_offset >= ends[0] and self._usage_offset >= ends[1]
            return not log_pending and not self._has_pending_tail() and not self._last_sync_has_more

        for _ in range(max_rounds):
            if drained():
                return time.monotonic() <= deadline
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                return False
            degraded = self._skip_probe_once or self._minimal_sync_once
            if not self._sync_lock.acquire(timeout=rem):
                return False
            prev_to = self._sync_req_timeout
            try:
                rem2 = deadline - time.monotonic()
                if rem2 <= 0.0:
                    return False
                self._sync_req_timeout = max(0.05, rem2)
                ok, code = self.sync_once()
            except Exception:  # noqa: BLE001
                _log("收尾排空增量历史异常")
                ok, code = False, 0
            finally:
                self._sync_req_timeout = prev_to
                self._sync_lock.release()
            if time.monotonic() > deadline:
                return False
            if ok:
                fails = 0
                log_pending = degraded
                continue
            if code == 401:
                _log("收尾排空增量历史时令牌失效（401），停止续传")
                return False
            if code == 413:
                continue
            fails += 1
            if fails >= 3:
                _log("收尾排空增量历史连续失败 %d 次（最后 HTTP %s）" % (fails, code))
                return False
            rem_s = deadline - time.monotonic()
            if rem_s <= 0.0:
                return False
            time.sleep(min(1.0, 0.2 * fails, rem_s))
        return time.monotonic() <= deadline and drained()

    def _stop_vm_groups(self, status, slots, grace=None):
        """整机逐槽核实。一个槽无法核实时继续处理其余槽，整机仍不得宣布排空。"""
        jobs = status.get("running", [])
        ok = all(j.get("attempt_id") in slots for j in jobs)
        for aid, slot in slots.items():
            try:
                work = slot.get("work_dir") or os.path.join(os.path.dirname(slot["ckpt_dir"]), "work")
                slot["withdrawn_at"] = self._withdraw_slot(work, slot.get("withdrawn_at"))
                evidence = _slot_evidence(status, aid, slot, work)
                ok &= self._stop_slot_groups(evidence, slot.setdefault("stop_groups", []), grace, aid=aid)
            except (OSError, ValueError):
                ok = False
        return ok

    def _wait_slot_delivery(self, aid, slot, *, required=False):
        """逐槽清理和整机排空使用同一交付证明。"""
        required = bool(required or slot.get("require_drive_sync") or slot.get("sync_mode") == "auto")
        directory = slot.get("ckpt_dir")
        if not directory or not os.path.isdir(directory):
            return (False, "缺少本槽同步目录") if required else (True, "")
        if not required and not any(os.path.isfile(os.path.join(directory, name))
                                    for name in (".sync_state.json", ".sync_token")):
            return True, ""
        return self._wait_drive_sync_converged(expected_aid=aid, strict_aid=required)

    def _wait_vm_delivery(self, slots):
        if not slots:
            return self._wait_drive_sync_converged()
        errors = []
        for aid, slot in slots.items():
            ok, error = self._wait_slot_delivery(aid, slot)
            if not ok:
                errors.append("%s 同步未完成（%s）" % (aid, error or "等待最终交付"))
        return not errors, "，".join(errors)

    def _shutdown(self, *, remote_stop: bool = False, auth_failed: bool = False) -> None:
        """收尾流程：远程停止时先 drain + 优雅停在跑任务，再停 worker，先排空增量历史再发 closing sync，按需调用 unassign()。
        若因意外 401 退出（auth_failed=True），绝不强杀在跑实验或调用 runtime.unassign() 误释放计费实例。"""
        self._stop.set()
        with self._lease_cv:
            self._lease_cv.notify_all()
        if auth_failed and not remote_stop:
            _log("因鉴权失效（401）退出守护：保留容器内运行状态，不自动调用 runtime.unassign() 避免误释放仍在跑的实验")
            return
        st = self._read_status_local()
        groups_ok = True
        with self._lease_cv:
            slots = self._active_slots.copy()
        if remote_stop and (isinstance(st, dict) or self._active_slots):
            # 1. 先 drain 防止 worker 拉新任务，再按进程组优雅终止在跑任务
            try:
                self._op_override({"action": "add", "kind": "drain", "worker_home": self.worker_home})
            except Exception:  # noqa: BLE001
                pass
            status = st if _valid_slot_status(st) else {}
            jobs = status.get("running", [])
            killed_any = bool(jobs)
            if slots:
                groups_ok = self._stop_vm_groups(status, slots, self.grace_s) and bool(status)
            elif jobs:
                groups_ok = not self._managed_release and self._stop_slot_groups(jobs, [], grace=self.grace_s)
            if not groups_ok:
                _log("进程身份或退出状态未核实，等待 worker 结转")
            # 1b. 等本地 worker 在下一轮 tick 执行 finish() 结转被杀任务并落盘 usage.jsonl，
            # 避免提前停 worker 导致已跑时长与 CU 永久漏计（#739）
            settled_ok = True
            if killed_any:
                tick_est = float(self.worker_tick_s) if (self.worker_tick_s and self.worker_tick_s > 0) else 10.0
                settle_deadline = time.monotonic() + min(15.0, max(3.0, tick_est * 1.5))
                settled_ok = False
                while time.monotonic() < settle_deadline:
                    cur_st = self._read_status_local()
                    if isinstance(cur_st, dict) and not (cur_st.get("running") or []):
                        settled_ok = True
                        break
                    time.sleep(0.2)
        else:
            settled_ok = True
        # 2. 停本地 worker，确保终态 usage.jsonl / events.jsonl 全部刷盘；核验停止结果并短暂等待原 worker 进程真正退出
        wpid = st.get("pid") if isinstance(st, dict) and isinstance(st.get("pid"), int) and st["pid"] > 1 else None
        if wpid is None:
            try:
                raw_pid = open(os.path.join(self._host_dir(), "worker.pid"), encoding="utf-8").read().strip()
                if raw_pid.isdigit() and int(raw_pid) > 1:
                    wpid = int(raw_pid)
            except OSError:
                pass
        if wpid is not None:
            self._worker_ever_started = True
        worker_stopped = True
        stop_res: Any = None
        try:
            stop_res = self._op_worker_stop({"worker_home": self.worker_home, "reason": "ephemeral_end"})
            if isinstance(stop_res, dict) and stop_res.get("ok") is False:
                worker_stopped = False
        except Exception:  # noqa: BLE001
            worker_stopped = False
        if worker_stopped and wpid and wpid != os.getpid():
            w_end = time.monotonic() + float(getattr(self, "_worker_stop_wait_s", 10.0))
            while time.monotonic() < w_end:
                try:
                    os.kill(wpid, 0)
                except ProcessLookupError:
                    break
                except OSError:
                    pass
                time.sleep(0.2)
            else:
                worker_stopped = False
        elif worker_stopped and wpid is None and getattr(self, "_worker_ever_started", False):
            # 曾启动过 worker 但既无状态 PID 也无 worker.pid，无法证实进程已退出
            if not (isinstance(stop_res, dict) and stop_res.get("out") == "worker 未安装"):
                worker_stopped = False
        # 3a. 等待断点 Seqlock 与最终产物收敛，并在非 closing 状态下排空全部增量 events / usage
        self._closing = False
        self._grace_until = None
        self._handover_until = None
        if remote_stop and worker_stopped and groups_ok and settled_ok:
            with self._lease_cv:
                for slot in slots.values():
                    slot["stage"] = "exited"
        sync_ok, sync_err = self._wait_vm_delivery(slots)
        flushed = self._flush_pending_tails(budget_s=15.0)
        self._drained = bool(worker_stopped and groups_ok and settled_ok and flushed and sync_ok)
        self._closing = True
        self._released = False
        self._want_unassign = bool(remote_stop or self._want_unassign)
        if not self._want_unassign:
            self._release_reason = (sync_err if not sync_ok else self._finish_reason) or "守护进程已退出（未释放计费实例）"
            self._sync_closing()
            return
        self._release_reason = "释卡未确认，实例可能仍在计费，请核对 colab stop"
        if not worker_stopped:
            self._release_reason = "停止 worker 未确认，" + self._release_reason
        elif not settled_ok:
            self._release_reason = "在跑任务结转超时，" + self._release_reason
        elif not sync_ok:
            self._release_reason = sync_err + "，" + self._release_reason
        elif not flushed:
            self._release_reason = "增量历史未排空，" + self._release_reason
        confirmed = self._sync_closing()
        if not self._drained or not confirmed or self._managed_release:
            if not self._drained or not confirmed:
                _log(self._release_reason)
            return
        try:
            self._unassigned = bool(self._unassign_fn())
        except Exception:
            self._unassigned = False
        if not self._unassigned:
            _log(self._release_reason)
            return
        self._released = True
        self._lease_stage = "released"
        self._release_reason = "看板远程停止实例" if remote_stop else self._finish_reason or "已正常释放"
        self._sync_closing()

    def _sync_closing(self) -> bool:
        """只重传收尾心跳，释放动作本身不重试。"""
        closed_ok = False
        last_code = 0
        for attempt in range(3):
            try:
                ok, code = self.sync_once()
            except Exception:  # noqa: BLE001
                _log("发送终态释放 sync 异常（第 %d 次）" % (attempt + 1))
                ok, code = False, 0
            last_code = code
            if ok:
                closed_ok = True
                break
            if code == 401:
                break
            if attempt < 2:
                time.sleep(0.3 * (attempt + 1))
        if not closed_ok:
            _log("终态释放 sync 未获服务端确认（HTTP %s）" % last_code)
        return closed_ok

    def run_ephemeral(self) -> int:
        """完整临时 Agent 运行闭环：注册 →（预颁发令牌先同步一次拉取完整 sched.json，未成功前绝不拉起 worker）→ 启统一 worker → 首跳 sync（含网络异常重试与 try/finally 收尾保护）→ 双线程守护与生命周期收尾。"""
        guard_t0 = time.monotonic()
        guard_box: List[Optional[dict]] = [_parent_guard_from_env(self.worker_home, now=guard_t0)]

        def guard_stopped() -> bool:
            why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
            if not why:
                return False
            _log("临时 Agent 守卫退出：%s" % why)
            self.stop()
            return True

        pre_registered = self._registered
        self.register()
        if pre_registered:
            self._initial_gpus, auto_accel = _detect_local_gpus()
            if not self.accel:
                self.accel = auto_accel
            if not self._init_put:
                # 预颁发 --agent-token（含本机自动预换与显式传入）跳过 register() 时，
                # 必须先完成首次同步拿到服务端完整 sched.json（含项目 pause 等设置），
                # 同步成功前绝不拉起本地 worker，防止网络超时或 5xx 绕过暂停约束抢跑任务（#739、#851）
                pre_backoff = 1.0
                while not self._stop.is_set() and not self._remote_stop.is_set():
                    if guard_stopped():
                        break
                    ok_pre, code_pre = False, 0
                    try:
                        ok_pre, code_pre = self.sync_once()
                    except Exception as e:  # noqa: BLE001
                        _log("预颁发令牌启动前同步调度配置异常（暂不启动 worker，%.0f 秒后重试）：%s" % (pre_backoff, e))
                    if code_pre == 401:
                        _log("预颁发临时 Agent 令牌已失效或已撤销（401），拒绝启动本地 worker")
                        return 2
                    if self._remote_stop.is_set() or self._stop.is_set():
                        _log("启动前已收到停止信号，跳过启动本地 worker 并收尾")
                        self._shutdown(remote_stop=self._remote_stop.is_set(), auth_failed=False)
                        return 0
                    if ok_pre:
                        break
                    if code_pre:
                        _log("预颁发令牌启动前同步调度配置未成功（HTTP %s），暂不启动 worker，%.0f 秒后重试" % (code_pre, pre_backoff))
                    has_guard = bool(guard_box[0] or _has_parent_guard_env())
                    if has_guard:
                        wait_end = time.monotonic() + pre_backoff
                        while not self._stop.is_set() and not self._remote_stop.is_set():
                            if guard_stopped():
                                break
                            rem_w = wait_end - time.monotonic()
                            if rem_w <= 0.0:
                                break
                            self._stop.wait(min(rem_w, 1.0))
                    else:
                        self._stop.wait(pre_backoff)
                    pre_backoff = min(15.0, pre_backoff * 2.0)
                if self._stop.is_set() or self._remote_stop.is_set():
                    _log("启动前已收到停止信号，跳过启动本地 worker 并收尾")
                    self._shutdown(remote_stop=self._remote_stop.is_set(), auth_failed=False)
                    return 0
        auth_failed = False
        try:
            # 将 start_local_worker() 纳入 try/finally：即使 --jobs 缺失、worker add/start 抛错，
            # 也必然经 _shutdown(remote_stop=False) 发 closing=True 主动下线并吊销令牌，不留幽灵在线主机（#851）
            self.start_local_worker()
            t_poll = threading.Thread(target=self._poll_loop, name="ephemeral-agent-poll", daemon=True)
            t_poll.start()
            # worker 异步写首份状态，最多等两秒，停止信号可随时打断。
            status_path = os.path.join(self._host_dir(), "status.json")
            for _ in range(20):
                if guard_stopped():
                    return 0
                if os.path.isfile(status_path):
                    break
                if self._remote_stop.is_set() or self._stop.wait(0.1):
                    return 0
            backoff = 2.0
            try:
                ok, code = self.sync_once()
            except Exception as e:  # noqa: BLE001
                _log("首次状态同步网络异常（将在后台重试）：%s" % e)
                ok, code = False, 0
            if ok:
                print("%s host_id=%s instance_id=%s" % (ONLINE_MARK, self.host_id, self.instance_id), flush=True)
                self._online_printed = True
                self._next_sync_mono = time.monotonic() + float(self.interval)
            elif code == 401:
                _log("首次状态同步鉴权失效（401），结束运行")
                auth_failed = True
            else:
                self._next_sync_mono = time.monotonic() + backoff
                backoff = min(30.0, backoff * 2.0)
            while not auth_failed and not self._stop.is_set() and not self._remote_stop.is_set():
                if guard_stopped():
                    break
                if self._check_lifecycle():
                    break
                has_guard = bool(guard_box[0] or _has_parent_guard_env())
                wait_s = min(float(self.interval), 1.0 if (self._auto_exit or has_guard or self.colab_pool) else float(self.interval))
                self._wake_sync.wait(wait_s)
                woke = self._wake_sync.is_set()
                self._wake_sync.clear()
                if self._stop.is_set() or self._remote_stop.is_set():
                    break
                if guard_stopped():
                    break
                if self._check_lifecycle():
                    break
                if woke or not self._online_printed or (time.monotonic() >= getattr(self, "_next_sync_mono", 0.0)):
                    try:
                        ok, code = self.sync_once()
                    except Exception as e:  # noqa: BLE001
                        _log("临时 Agent 同步异常：%s" % e)
                        ok, code = False, 0
                    if ok:
                        backoff = 2.0
                        self._next_sync_mono = time.monotonic() + float(self.interval)
                        if not self._online_printed:
                            print("%s host_id=%s instance_id=%s" % (ONLINE_MARK, self.host_id, self.instance_id), flush=True)
                            self._online_printed = True
                    elif code == 401:
                        _log("临时 Agent 令牌已失效（401），结束运行")
                        auth_failed = True
                        break
                    else:
                        self._next_sync_mono = time.monotonic() + backoff
                        backoff = min(30.0, backoff * 2.0)
        finally:
            remote_stop = self._remote_stop.is_set()
            self._shutdown(remote_stop=remote_stop, auth_failed=auth_failed)
        return 0


def build_ephemeral_parser(ap: Optional[argparse.ArgumentParser] = None) -> argparse.ArgumentParser:
    """构造临时 Agent 统一 worker 模式参数解析器（labmon_agent ephemeral）。"""
    p = ap if ap is not None else argparse.ArgumentParser(
        prog="labmon_agent ephemeral",
        description="在 Colab 等临时实例内以临时出站 Agent 模式运行统一 labmon/worker/",
        allow_abbrev=False,
    )
    p.add_argument("--url", "--server", dest="url", default=None, help="看板公网/边缘入口地址（多个地址逗号分隔；缺省读 LABMON_URL）")
    p.add_argument("--project", required=True, help="项目 id（与 monitor.toml 一致）")
    p.add_argument("--host-id", "--host", dest="host_id", required=True, help="临时主机标识（不能与 hosts.toml 重名）")
    p.add_argument("--token", default=None, help="project 令牌（缺省读 LABMON_TOKEN；注册换取临时 Agent 令牌后即刻抹除）")
    p.add_argument("--agent-token", default=None, help="可选：已预先颁发的临时 Agent 令牌（lma_...）")
    p.add_argument("--instance-id", default=None, help="本次实例唯一标识（缺省自动生成）")
    p.add_argument("--label", default=None, help="页面显示名")
    p.add_argument("--ca", default=None, help="自定义服务端 CA 证书路径（缺省读 LABMON_CA）")
    p.add_argument("--tls-server-name", default=os.environ.get("LABMON_TLS_SERVER_NAME") or None, help="可选 HTTPS SNI / 证书校验主机名")
    p.add_argument("--worker-dir", default=None, help="容器本地盘工作根目录（缺省 /tmp/labmon/<host-id>，绝不放 Drive FUSE）")
    p.add_argument("--worker-home", default=None, help="容器本地盘 worker 目录（缺省 <worker-dir>/labmon）")
    p.add_argument("--python", default=None, help="启动 worker 与探针使用的 Python 路径")
    p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="状态同步间隔秒数（默认 15）")
    p.add_argument("--ttl", type=int, default=DEFAULT_EPHEMERAL_TTL, help="服务端失联超时秒数（90–600，默认 180）")
    p.add_argument("--started-at", type=float, default=None, help="实例启动 Unix 时间戳（缺省自动取当前时刻）")
    p.add_argument("--accel", default=None, help="硬件规格标签（如 T4 / L4 / A100，缺省自动探测）")
    p.add_argument("--cu-rate", type=float, default=None, help="可选估算 CU/hr 消耗速率")
    p.add_argument("--drive-root", default=None, help="Google Drive 目录，须已真实挂载，用于采集容量和设置任务共享根 $LABMON_SHARED")
    p.add_argument("--artifact-dir", default=None, help="可选产物落盘目录（用于 S8 落盘位置与失联恢复提示）")
    p.add_argument("--ckpt-dir", default=None, help="断点目录")
    p.add_argument("--sync-wait", type=float, default=60.0, help="收尾等待同步秒数")
    p.add_argument("--jobs", default=None, help="可选初始任务清单路径（启动后自动经 worker add 登记，支持 par=/after=/gang=/vram= 全部语法）")
    p.add_argument("--root", default=None, help="可选项目工作目录（供 --jobs 相对路径与 $LABMON_PROJ 使用）")
    p.add_argument("--par", type=int, default=None, help="可选覆盖初始 --jobs 清单的并行度 par=N")
    p.add_argument("--unassign", action="store_true", help="队列任务全部跑完后自动调用 google.colab.runtime.unassign() 释放计费实例")
    p.add_argument("--unassign-delay", type=float, default=0.0, help="任务全部结束后延迟释放的宽限秒数（>0 隐含 --unassign；远程 stop 跳过延迟）")
    p.add_argument("--fail-grace", type=float, default=0.0, help="有任务失败时的热停保修秒数（>0 隐含超时自动释放；保修期内可 queue retry 续跑）")
    p.add_argument("--keep-vm", action="store_true", help="队列跑完后不立刻释放，进入交棒待命态等待新 queue add / worker add")
    p.add_argument("--handover-grace", type=float, default=DEFAULT_HANDOVER_GRACE, help="--keep-vm 交棒待命超时秒数（默认 600）")
    p.add_argument("--grace", type=float, default=DEFAULT_STOP_GRACE, help="收到远程停止指令后等待在跑任务优雅退出的宽限秒数（默认 15）")
    p.add_argument("--worker-tick", type=float, default=None, help="可选覆盖 worker tick 周期秒数（缺省 10）")
    p.add_argument("--colab-pool", default=None, help="可选：所属 Colab 池 id（如 colab:alice），启用互信热卡连续复用执行器")
    p.add_argument("--high-mem", action="store_true", help="可选：标记当前实例为高内存配置（注入 LABMON_HIGH_MEM=1）")
    p.add_argument("--idle-release-s", type=float, default=0.0, help="可选：热卡空机未接活自动进入两阶段释放的兜底秒数")
    p.add_argument("--lease-id", default=None, help="可选：初始租约 lease_id")
    p.add_argument("--attempt-id", default=None, help="可选：初始执行尝试 attempt_id")
    p.add_argument("--lease-gen", type=int, default=0, help="可选：初始租约代次")
    p.add_argument("--work-dir", default=None, help="可选：任务工作目录（注入 LABMON_WORK_DIR）")
    p.add_argument("--out-dir", default=None, help="可选：产物输出目录（注入 LABMON_OUT_DIR）")
    p.add_argument("--lease-dir", default=None, help="可选：当前租约根目录（与热复用统一清理）")
    p.add_argument("--require-drive-sync", action="store_true", help="可选：强制重置前确认 Drive C1 断点/产物同步")
    p.add_argument("--task-deadline-s", type=float, default=0.0, help="可选：当前任务执行截止秒数")
    p.add_argument("--release-confirm-s", type=float, default=DEFAULT_RELEASE_CONFIRM_S, help="可选：收尾释卡确认截止秒数")
    p.add_argument("--is-cpu-only", action="store_true", help="可选：显式标记当前为纯 CPU 任务（重置时跳过显存归零检查）")
    return p


# ---------------- 常驻安装/卸载（macOS launchd / Linux systemd --user / Windows Task Scheduler） ----------------
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _validate_host_id(host_id: str) -> str:
    hid = str(host_id or "").strip()
    if not HOST_ID_RE.match(hid):
        raise ValueError("主机 id 格式不合法：%r（仅允许字母、数字、_、.、-，且以字母或数字开头，长度 1–64）" % (host_id,))
    return hid


_WIN_SID_RE = re.compile(r"^S-\d+(?:-\d+)+$")
# 与 labmon.dist.resolve_fixed 同一口径：解析 Windows 固定命令入口（labmon.exe / .labmon-target / 历史回退 labmon.cmd）
_LABMON_CMD_RE = re.compile(r'"([^"]+(?:labmon(?:\.exe)?))"', re.IGNORECASE)
_WIN_TARGET_MARK = ".labmon-target"


def _token_file_path(host_id: str) -> str:
    return _expand(os.path.join("~/.config/labmon", "agent-%s.token" % host_id))


def _agent_state_dir() -> str:
    return _expand("~/.local/state/labmon")


def _pid_file_path(host_id: str) -> str:
    return os.path.join(_agent_state_dir(), "agent-%s.pid" % host_id)


def _stop_file_path(host_id: str) -> str:
    return os.path.join(_agent_state_dir(), "agent-%s.stop" % host_id)


def _default_log_file_path(host_id: str) -> str:
    return os.path.join(_agent_state_dir(), "agent-%s.log" % host_id)


def _read_pid_info(path: str) -> Optional[Dict[str, Any]]:
    """读取 agent-<hid>.pid 元数据（兼容纯数字与 JSON，保留 host / t / proc_start 供防 PID 复用核验）。"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        return {"pid": val, "host": None, "t": None, "proc_start": None} if val > 0 else None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("pid"), int) and obj["pid"] > 0:
            ps = obj.get("proc_start")
            ts = obj.get("t")
            return {
                "pid": int(obj["pid"]),
                "host": str(obj["host"]) if obj.get("host") else None,
                "t": float(ts) if isinstance(ts, (int, float)) else None,
                "proc_start": int(ps) if isinstance(ps, (int, float)) else None,
            }
    except ValueError:
        pass
    return None


def _read_pid_file(path: str) -> Optional[int]:
    info = _read_pid_info(path)
    return int(info["pid"]) if info else None


def _stop_file_matches(path: str, my_pid: int, started_at: float) -> bool:
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return False
    if raw.isdigit():
        return int(raw) == my_pid
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                if isinstance(obj.get("pid"), int):
                    return int(obj["pid"]) == my_pid
                if isinstance(obj.get("t"), (int, float)):
                    return float(obj["t"]) >= started_at - 1.0
        except ValueError:
            pass
    try:
        return os.path.getmtime(path) >= started_at - 1.0
    except OSError:
        return False


def _has_parent_guard_env(env: Optional[Dict[str, str]] = None) -> bool:
    """快速判断是否设置了任意测试守卫环境变量（生产未设时零模块加载与零系统调用）。"""
    src = os.environ if env is None else env
    return bool((src.get("LABMON_PARENT_PID") or "").strip() or (src.get("LABMON_MAX_LIFE_S") or "").strip())


def _parent_guard_from_env(worker_home: Optional[str] = None, env: Optional[Dict[str, str]] = None, now: Optional[float] = None) -> Optional[dict]:
    """解析测试显式注入的父进程存活与最长存活守卫：严格委托唯一实现 worker.osutil.parent_guard_from_env，不维护第二份规则。"""
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "parent_guard_from_env"):
        try:
            return osutil.parent_guard_from_env(env=env, now=now)
        except Exception:  # noqa: BLE001
            return None
    return None


def _parent_guard_reason(guard: Optional[dict], worker_home: Optional[str] = None, now: Optional[float] = None) -> Optional[str]:
    """检测测试守卫是否触发退出：严格委托唯一实现 worker.osutil.parent_guard_reason，不维护第二份规则。"""
    if not guard:
        return None
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "parent_guard_reason"):
        try:
            return osutil.parent_guard_reason(guard, now=now)
        except Exception:  # noqa: BLE001
            return None
    return None


def _poll_parent_guard(guard_box: List[Optional[dict]], worker_home: Optional[str], start_mono: float) -> Optional[str]:
    """若共享 worker.osutil 在启动后（如 ensure_bundle 落盘）才就绪，则以最初启动单调时刻 start_mono 补建守卫并检查退出条件。"""
    g = guard_box[0]
    if g is None:
        if not _has_parent_guard_env():
            return None
        g = _parent_guard_from_env(worker_home, now=start_mono)
        if g is None:
            return None
        guard_box[0] = g
    return _parent_guard_reason(g, worker_home)


def _win_pid_alive_fallback(pid: int) -> bool:
    """单文件脱离 worker/osutil.py 运行且 os.name == 'nt' 时的薄 Win32 探活兜底（绝不调用 os.kill）。"""
    global _WIN_K32_CACHE
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0 or pid > 0xFFFFFFFF:
        return False
    try:
        import ctypes
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        use_last_err = False
        k32 = None
        if win_dll_cls is not None:
            use_cache = getattr(win_dll_cls, "__module__", None) == "ctypes"
            if use_cache and _WIN_K32_CACHE is not None:
                k32 = _WIN_K32_CACHE
            else:
                k32 = win_dll_cls("kernel32", use_last_error=True)
                try:
                    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
                    k32.OpenProcess.restype = ctypes.c_void_p
                    k32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
                    k32.GetExitCodeProcess.restype = ctypes.c_int
                    k32.CloseHandle.argtypes = [ctypes.c_void_p]
                    k32.CloseHandle.restype = ctypes.c_int
                except AttributeError:
                    pass
                if use_cache:
                    _WIN_K32_CACHE = k32
            use_last_err = use_cache and isinstance(win_dll_cls, type) and isinstance(k32, win_dll_cls)
        else:
            windll = getattr(ctypes, "windll", None)
            k32 = getattr(windll, "kernel32", None) if windll is not None else None
        if k32 is None:
            return False
        if use_last_err:
            set_err = getattr(ctypes, "set_last_error", None)
            if callable(set_err):
                set_err(0)
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            err = 0
            get_err = getattr(ctypes, "get_last_error", None)
            if use_last_err and callable(get_err):
                err = int(get_err())
            else:
                gle = getattr(k32, "GetLastError", None)
                if callable(gle):
                    err = int(gle())
                elif callable(get_err):
                    err = int(get_err())
            return err == 5  # ERROR_ACCESS_DENIED
        try:
            code = ctypes.c_uint32(0)
            if k32.GetExitCodeProcess(ctypes.c_void_p(h), ctypes.byref(code)):
                return int(code.value) == 259  # STILL_ACTIVE
            return False
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return False


def _pid_alive(pid: int, worker_home: Optional[str] = None) -> bool:
    """检查单个 PID 是否存活：优先复用唯一实现 worker.osutil.is_pid_alive，仅独立单文件无共享模块时薄兜底。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "is_pid_alive"):
        try:
            return bool(osutil.is_pid_alive(pid))
        except Exception:  # noqa: BLE001
            pass
    if os.name == "nt":
        return _win_pid_alive_fallback(pid)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _win_proc_start(pid: int, worker_home: Optional[str] = None) -> Optional[int]:
    """获取 Windows 进程创建时刻（整型 epoch 秒）：优先复用唯一实现 worker.osutil.win_proc_start，无共享模块时薄兜底。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "win_proc_start"):
        try:
            return osutil.win_proc_start(pid)
        except Exception:  # noqa: BLE001
            pass
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _FT(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            ct, et, kt, ut = _FT(), _FT(), _FT(), _FT()
            if not k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            v = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
            diff = 116444736000000000
            if v <= diff:
                return None
            return int((v - diff) // 10000000)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return None


def _win_proc_cmdline(pid: int, worker_home: Optional[str] = None) -> str:
    """获取 Windows 进程命令行或可执行路径：优先复用唯一实现 worker.osutil.win_cmdline，无共享模块时回退 QueryFullProcessImageNameW。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return ""
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "win_cmdline"):
        try:
            return str(osutil.win_cmdline(pid) or "")
        except Exception:  # noqa: BLE001
            pass
    if os.name != "nt":
        return ""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            sz = ctypes.c_uint32(len(buf))
            if k32.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf, ctypes.byref(sz)):
                return str(buf.value or "")
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        pass
    return ""


def _verify_win_agent_pid(info: Optional[Dict[str, Any]], host_id: str, worker_home: Optional[str] = None) -> bool:
    """强杀/停止前核实 PID 仍属于目标 host_id 的 Agent 实例（防崩溃/重启后 PID 复用误杀训练任务或其他程序，fail-closed）：
    1. host 字段（若存在）必须匹配；
    2. 进程必须存活；
    3. 进程创建时间（GetProcessTimes）必须与记录的 proc_start（误差 <=5s）或写入时刻 t 吻合；
    4. 进程命令行/映像名必须属于该 Agent 实例（完整命令行匹配 labmon_agent/agent-launcher-<hid> 与 host_id；
       回退为仅可执行路径时至少须为 python.exe / pythonw.exe）。"""
    if not isinstance(info, dict):
        return False
    pid = info.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if info.get("host") and str(info["host"]) != str(host_id):
        return False
    if not _pid_alive(pid, worker_home):
        return False
    cur_start = _win_proc_start(pid, worker_home)
    if cur_start is None:
        return False
    rec_start = info.get("proc_start")
    rec_t = info.get("t")
    if isinstance(rec_start, (int, float)):
        if abs(int(cur_start) - int(rec_start)) > 5:
            return False
    elif isinstance(rec_t, (int, float)):
        if cur_start > float(rec_t) + 15.0 or (float(rec_t) - cur_start) > 300.0:
            return False
    else:
        return False
    cmd = _win_proc_cmdline(pid, worker_home).strip()
    if not cmd:
        return False
    cmd_low = cmd.lower()
    hid_low = str(host_id).lower()
    launcher_tag = ("agent-launcher-%s" % hid_low)
    # 若因跨位宽仅回退拿到纯可执行文件路径（无任何命令行参数），须为单个 python.exe / pythonw.exe 映像路径
    stripped_path = cmd.strip('"')
    norm_low = stripped_path.replace("\\", "/").lower()
    is_plain_py_image = (
        '"' not in stripped_path
        and " -" not in stripped_path
        and " /" not in stripped_path
        and norm_low.count(".exe") == 1
        and os.path.basename(norm_low) in ("python.exe", "pythonw.exe")
    )
    if is_plain_py_image:
        return True
    has_agent_entry = ("labmon_agent" in cmd_low) or (launcher_tag in cmd_low)
    has_host = bool(re.search(r"(?:^|[\s=\"'\\/-])%s(?:$|[\s\"'.])" % re.escape(hid_low), cmd_low))
    return has_agent_entry and has_host


def _norm_python_arg(py_arg: str) -> str:
    """规范化用户显式传入的 --python 参数：路径/波浪号绝对化，纯命令名（如 python3.11）原样保留。"""
    raw = str(py_arg).strip()
    if not raw:
        return raw
    if raw.startswith("~") or os.path.sep in raw or (os.path.altsep and os.path.altsep in raw) or (len(raw) >= 2 and raw[1] == ":"):
        return _expand(raw)
    return raw


def _dist_root() -> str:
    """客户端安装根目录（与 labmon.dist._data_root 同口径）。"""
    if os.environ.get("XDG_DATA_HOME"):
        return _expand(os.path.join(os.environ["XDG_DATA_HOME"], "labmon"))
    if sys.platform != "win32":
        return _expand("~/.local/share/labmon")
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return _expand(os.path.join(base, "labmon"))


def _win_launcher_path(host_id: str) -> str:
    return os.path.join(_dist_root(), "agent-launcher-%s.py" % host_id)


def _stable_agent_script_path() -> str:
    return _expand(os.path.join("~/.local/share/labmon", "labmon_agent.py"))


def _win_task_name(host_id: str) -> str:
    return "labmon-agent-%s" % host_id


def _is_in_dist_versions(script_path: str, dist_root: Optional[str] = None) -> bool:
    root = dist_root or _dist_root()
    if sys.platform != "win32":
        return os.path.abspath(script_path).startswith(os.path.abspath(os.path.join(root, "versions")) + os.sep)
    ver_dir = os.path.abspath(os.path.join(root, "versions")).replace("\\", "/").rstrip("/").lower() + "/"
    scr = os.path.abspath(script_path).replace("\\", "/").lower()
    return scr.startswith(ver_dir)


def _agent_path_from_fixed_exe(exe_raw: str) -> Optional[str]:
    """从 versions/<commit>/{Scripts,bin}/labmon(.exe) 路径定位同版本 labmon_agent.py。"""
    raw = str(exe_raw or "").strip()
    if not raw:
        return None
    if "\\" in raw and "/" not in raw and os.name != "nt":
        # 兼容在 POSIX 离线测试中读取含反斜杠的模拟路径
        parts = [p for p in raw.rstrip("\\").split("\\")]
        venv_dir = "\\".join(parts[:-2]) if len(parts) > 2 else ""
    else:
        venv_dir = os.path.dirname(os.path.dirname(os.path.abspath(raw)))
    if not venv_dir:
        return None
    cand = os.path.join(venv_dir, "Lib", "site-packages", "labmon", "labmon_agent.py")
    if os.path.isfile(cand):
        return cand
    # 兼容非常规 POSIX 样式测试布局
    lib_dir = os.path.join(venv_dir, "lib")
    if os.path.isdir(lib_dir):
        try:
            for nm in sorted(os.listdir(lib_dir)):
                if nm.startswith("python"):
                    c2 = os.path.join(lib_dir, nm, "site-packages", "labmon", "labmon_agent.py")
                    if os.path.isfile(c2):
                        return c2
        except OSError:
            pass
    return None


def _resolve_agent_from_dist_bin(bin_dir: str) -> Optional[str]:
    """解析 Windows 客户端固定入口目录（bin/）指向的最新版本 labmon_agent.py（与 dist._win_fixed_entry / dist.resolve_fixed 同口径）：
    优先解析原生 labmon.exe（软链或同目录 .labmon-target），兼容历史/回退 labmon.cmd。"""
    exe_p = os.path.join(bin_dir, "labmon.exe")
    if os.path.islink(exe_p):
        got = _agent_path_from_fixed_exe(os.path.realpath(exe_p))
        if got:
            return got
    if os.path.isfile(exe_p):
        mark = os.path.join(bin_dir, _WIN_TARGET_MARK)
        if os.path.isfile(mark):
            try:
                with open(mark, "r", encoding="utf-8", errors="ignore") as fh:
                    raw = fh.read().strip()
                if raw:
                    got = _agent_path_from_fixed_exe(raw)
                    if got:
                        return got
            except OSError:
                pass
    cmd_p = os.path.join(bin_dir, "labmon.cmd")
    if os.path.isfile(cmd_p):
        try:
            with open(cmd_p, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            m = _LABMON_CMD_RE.search(text)
            if m:
                got = _agent_path_from_fixed_exe(m.group(1))
                if got:
                    return got
        except OSError:
            pass
    return None


def _win_service_python(in_dist_venv: bool) -> str:
    """为 Windows Task Scheduler 选取无窗 pythonw.exe（缺省回退 python.exe）：
    - 客户端 versions/<commit> venv 安装场景优先取 sys.base_prefix 基础 Python，避免被 labmon update 清理或锁住旧 venv；
    - 独立单文件场景优先取 sys.executable 同目录 pythonw.exe。"""
    def _pick_dir(d: Optional[str]) -> Optional[str]:
        if not d:
            return None
        for name in ("pythonw.exe", "python.exe"):
            cand = os.path.join(d, name)
            if os.path.isfile(cand):
                return cand
        return None

    exe = sys.executable or "python.exe"
    if in_dist_venv:
        bp = getattr(sys, "base_prefix", None)
        for cand_dir in (bp, os.path.join(bp, "Scripts") if bp else None):
            found = _pick_dir(cand_dir)
            if found:
                return found
        real_dir = os.path.dirname(os.path.realpath(exe))
        found = _pick_dir(real_dir)
        if found:
            return found
    exe_dir = os.path.dirname(os.path.abspath(exe)) if exe else ""
    pyw = os.path.join(exe_dir, "pythonw.exe") if exe_dir else ""
    if pyw and os.path.isfile(pyw):
        return pyw
    return exe


def _win_launcher_prelude(bin_dir: str, fallback_script: str) -> str:
    """生成极薄纯标准库 Windows 稳定启动器：启动时动态解析 bin/ 固定入口（labmon.exe / .labmon-target / labmon.cmd）指向的最新版本 labmon_agent.py，供 Agent 与 Colab 守护定位包目录。"""
    tmpl = (
        '# -*- coding: utf-8 -*-\n'
        '"""labmon Windows 出站 Agent 稳定入口（跨 labmon update 动态解析最新版本）。"""\n'
        'import os\n'
        'import re\n'
        'import runpy\n'
        'import sys\n'
        '\n'
        'LABMON_BIN_DIR = __LABMON_BIN_DIR__\n'
        'FALLBACK_AGENT = __FALLBACK_AGENT__\n'
        '_CMD_RE = re.compile(r\'"([^"]+(?:labmon(?:\\.exe)?))"\', re.IGNORECASE)\n'
        '\n'
        '\n'
        'def _agent_from_exe(exe_raw):\n'
        '    if not exe_raw:\n'
        '        return None\n'
        '    venv_dir = os.path.dirname(os.path.dirname(os.path.abspath(exe_raw)))\n'
        '    cand = os.path.join(venv_dir, "Lib", "site-packages", "labmon", "labmon_agent.py")\n'
        '    if os.path.isfile(cand):\n'
        '        return cand\n'
        '    lib_dir = os.path.join(venv_dir, "lib")\n'
        '    if os.path.isdir(lib_dir):\n'
        '        for nm in sorted(os.listdir(lib_dir)):\n'
        '            if nm.startswith("python"):\n'
        '                c2 = os.path.join(lib_dir, nm, "site-packages", "labmon", "labmon_agent.py")\n'
        '                if os.path.isfile(c2):\n'
        '                    return c2\n'
        '    return None\n'
        '\n'
        '\n'
        'def _resolve_agent_script():\n'
        '    exe_p = os.path.join(LABMON_BIN_DIR, "labmon.exe")\n'
        '    if os.path.islink(exe_p):\n'
        '        got = _agent_from_exe(os.path.realpath(exe_p))\n'
        '        if got:\n'
        '            return got\n'
        '    if os.path.isfile(exe_p):\n'
        '        mark = os.path.join(LABMON_BIN_DIR, ".labmon-target")\n'
        '        if os.path.isfile(mark):\n'
        '            try:\n'
        '                with open(mark, "r", encoding="utf-8", errors="ignore") as fh:\n'
        '                    raw = fh.read().strip()\n'
        '                got = _agent_from_exe(raw)\n'
        '                if got:\n'
        '                    return got\n'
        '            except OSError:\n'
        '                pass\n'
        '    cmd_p = os.path.join(LABMON_BIN_DIR, "labmon.cmd")\n'
        '    if os.path.isfile(cmd_p):\n'
        '        try:\n'
        '            with open(cmd_p, "r", encoding="utf-8", errors="ignore") as fh:\n'
        '                text = fh.read()\n'
        '            m = _CMD_RE.search(text)\n'
        '            if m:\n'
        '                got = _agent_from_exe(m.group(1))\n'
        '                if got:\n'
        '                    return got\n'
        '        except OSError:\n'
        '            pass\n'
        '    if os.path.isfile(FALLBACK_AGENT):\n'
        '        return FALLBACK_AGENT\n'
        '    return None\n'
        '\n'
        '\n'
    )
    return (
        tmpl.replace("__LABMON_BIN_DIR__", json.dumps(bin_dir, ensure_ascii=False))
            .replace("__FALLBACK_AGENT__", json.dumps(fallback_script, ensure_ascii=False))
    )


def _build_win_launcher_source(bin_dir: str, fallback_script: str) -> str:
    return _win_launcher_prelude(bin_dir, fallback_script) + (
        'def _main():\n'
        '    target = _resolve_agent_script()\n'
        '    if not target:\n'
        '        log_p = None\n'
        '        for i, a in enumerate(sys.argv[1:]):\n'
        '            if a == "--log-file" and i + 2 < len(sys.argv):\n'
        '                log_p = sys.argv[i + 2]\n'
        '                break\n'
        '        msg = "[labmon-agent] 无法定位最新版本 labmon_agent.py（未找到 %s 或 %s）\\n" % (LABMON_BIN_DIR, FALLBACK_AGENT)\n'
        '        if log_p:\n'
        '            try:\n'
        '                parent = os.path.dirname(log_p)\n'
        '                if parent:\n'
        '                    os.makedirs(parent, exist_ok=True)\n'
        '                with open(log_p, "a", encoding="utf-8") as fh:\n'
        '                    fh.write(msg)\n'
        '            except OSError:\n'
        '                pass\n'
        '        elif sys.stderr is not None:\n'
        '            sys.stderr.write(msg)\n'
        '        raise SystemExit(1)\n'
        '    sys.argv = [target] + sys.argv[1:]\n'
        '    runpy.run_path(target, run_name="__main__")\n'
        '\n'
        '\n'
        'if __name__ == "__main__":\n'
        '    _main()\n'
    )


def _decode_win_output(raw: Any) -> str:
    """解码 Windows 原生系统工具输出（不受 PYTHONUTF8 控制，兼容 UTF-8 / 系统代码页 / mbcs / gbk）。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw)
    data = bytes(raw)
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16", errors="replace")
    tried: List[str] = []
    pref: Optional[str] = None
    try:
        pref = locale.getpreferredencoding(False)
    except Exception:  # noqa: BLE001
        pref = None
    for enc in ("utf-8", pref, "mbcs", "gbk"):
        if not enc:
            continue
        key = enc.lower()
        if key in tried:
            continue
        tried.append(key)
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _run_win_cmd(argv: List[str], *, timeout: int = 30) -> Tuple[int, str, str]:
    """统一执行 Windows 原生系统工具（whoami/icacls/schtasks/taskkill）并按系统代码页安全解码输出。"""
    # 任务管理工具超时只回收直接子进程，不对进程树执行 taskkill。
    r = _run_child(argv, timeout=timeout, binary=True, kill_tree=False)
    return r.returncode, _decode_win_output(r.stdout), _decode_win_output(r.stderr)


def _win_env_account() -> Optional[str]:
    """通过宽字符 Unicode 环境变量读取当前 Windows 账号名（无控制台代码页乱码风险）。"""
    uname = (os.environ.get("USERNAME") or "").strip()
    dom = (os.environ.get("USERDOMAIN") or os.environ.get("COMPUTERNAME") or "").strip()
    if uname:
        return "%s\\%s" % (dom, uname) if dom else uname
    return None


def _win_current_user() -> Tuple[Optional[str], Optional[str]]:
    """解析当前 Windows 账号名（DOMAIN\\User）与纯 ASCII SID；兼容中文用户名与非 UTF-8 代码页（绝不返回含 \\ufffd 的损坏账号名）。"""
    acct: Optional[str] = None
    sid: Optional[str] = None
    try:
        rc, out, _ = _run_win_cmd(["whoami", "/user", "/fo", "csv", "/nh"], timeout=10)
        if rc == 0 and out.strip():
            rows = list(csv.reader(io.StringIO(out.strip())))
            if rows and len(rows[0]) >= 2:
                cand_acct = rows[0][0].strip() or None
                cand_sid = rows[0][1].strip() or None
                if cand_sid and _WIN_SID_RE.match(cand_sid):
                    sid = cand_sid
                if cand_acct and "\ufffd" not in cand_acct:
                    acct = cand_acct
    except (OSError, subprocess.SubprocessError):
        pass
    if acct is None and sid is None:
        try:
            rc2, out2, _ = _run_win_cmd(["whoami"], timeout=10)
            if rc2 == 0 and out2.strip():
                cand = out2.strip().splitlines()[0].strip()
                if cand and "\ufffd" not in cand:
                    acct = cand
        except (OSError, subprocess.SubprocessError):
            pass
    if acct is None:
        acct = _win_env_account()
    return acct, sid


def _secure_win_file(path: str) -> None:
    """在 Windows 上用 icacls 收紧令牌文件 NTFS ACL：移除继承，仅允许当前用户访问（优先纯 ASCII SID）。"""
    acct, sid = _win_current_user()
    principal = ("*" + sid) if sid else acct
    if not principal:
        raise RuntimeError("无法识别当前 Windows 用户名，未能收紧令牌文件 NTFS 权限")
    rc, out, err = _run_win_cmd(["icacls", path, "/inheritance:r", "/grant:r", "%s:(F)" % principal], timeout=15)
    if rc != 0:
        raise RuntimeError(
            "收紧令牌文件 NTFS 权限失败（icacls 退出码 %d）：%s"
            % (rc, (err or out).strip())
        )


def _build_win_task_xml(
    host_id: str,
    python_exe: str,
    args: List[str],
    work_dir: str,
    *,
    user_id: Optional[str] = None,
    at_startup: bool = False,
    description: Optional[str] = None,
) -> str:
    """构造 Windows Task Scheduler v1.2 XML（UTF-16 声明）：
    - 默认 AtLogOn（InteractiveToken / LeastPrivilege，免提权）；
    - 可选 at_startup（BootTrigger / S4U / HighestAvailable，当前用户无人登录开机自启，需提权）；
    - PT0S 永不超时、异常退出每 1 分钟重试最多 999 次、电池不中断、IgnoreNew 防重复实例；
    - 直接以 pythonw.exe（回退 python.exe）启动，无 .vbs / wscript.exe。"""
    from xml.sax.saxutils import escape as _xml_escape
    args_str = subprocess.list2cmdline(args)
    if at_startup:
        trigger_xml = "    <BootTrigger>\n      <Enabled>true</Enabled>\n    </BootTrigger>"
        logon_type = "S4U"
        run_level = "HighestAvailable"
    else:
        uid_line = ("\n      <UserId>%s</UserId>" % _xml_escape(user_id)) if user_id else ""
        trigger_xml = "    <LogonTrigger>\n      <Enabled>true</Enabled>%s\n    </LogonTrigger>" % uid_line
        logon_type = "InteractiveToken"
        run_level = "LeastPrivilege"
    principal_uid = ("      <UserId>%s</UserId>\n" % _xml_escape(user_id)) if user_id else ""
    desc = description or "labmon 出站 HTTPS Agent（主机 %s）" % host_id
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <RegistrationInfo>\n'
        '    <Description>%s</Description>\n'
        '  </RegistrationInfo>\n'
        '  <Triggers>\n'
        '%s\n'
        '  </Triggers>\n'
        '  <Principals>\n'
        '    <Principal id="Author">\n'
        '%s'
        '      <LogonType>%s</LogonType>\n'
        '      <RunLevel>%s</RunLevel>\n'
        '    </Principal>\n'
        '  </Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
        '    <AllowHardTerminate>true</AllowHardTerminate>\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\n'
        '    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n'
        '    <IdleSettings>\n'
        '      <StopOnIdleEnd>false</StopOnIdleEnd>\n'
        '      <RestartOnIdle>false</RestartOnIdle>\n'
        '    </IdleSettings>\n'
        '    <AllowStartOnDemand>true</AllowStartOnDemand>\n'
        '    <Enabled>true</Enabled>\n'
        '    <Hidden>false</Hidden>\n'
        '    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n'
        '    <WakeToRun>false</WakeToRun>\n'
        '    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n'
        '    <Priority>7</Priority>\n'
        '    <RestartOnFailure>\n'
        '      <Interval>PT1M</Interval>\n'
        '      <Count>999</Count>\n'
        '    </RestartOnFailure>\n'
        '  </Settings>\n'
        '  <Actions Context="Author">\n'
        '    <Exec>\n'
        '      <Command>%s</Command>\n'
        '      <Arguments>%s</Arguments>\n'
        '      <WorkingDirectory>%s</WorkingDirectory>\n'
        '    </Exec>\n'
        '  </Actions>\n'
        '</Task>\n'
    ) % (
        _xml_escape(desc),
        trigger_xml,
        principal_uid,
        logon_type,
        run_level,
        _xml_escape(python_exe),
        _xml_escape(args_str),
        _xml_escape(work_dir),
    )


def _task_denied(detail):
    return any(s in detail.lower() for s in ("拒绝访问", "access is denied", "0x80070005"))


def _win_task_error(message: str, rc: int, out: str, err: str, *,
                    at_startup: bool = False, skip_missing: bool = False) -> str:
    """仅卸载时可跳过明确的任务不存在错误，其他失败保留退出码和原文。"""
    detail = (err or out).strip()
    lower = detail.lower()
    denied = _task_denied(detail)
    if skip_missing and not denied and any(s in lower for s in (
        "系统找不到指定的文件", "the system cannot find the file specified", "0x80070002",
        "指定的任务不存在", "the specified task does not exist",
    )):
        return ""
    result = f"{message}（退出码 {rc}）"
    if detail:
        result += "：" + detail
    if denied or at_startup:
        result += " 请以管理员身份打开 PowerShell 后重试"
    return result


def _win_task(name: str, action: str, xml: Optional[str] = None) -> Tuple[int, str, str]:
    """共用计划任务操作。注册前关闭临时文件，允许 Windows 任务计划程序读取。"""
    argv = ["schtasks", action, "/TN", name]
    if xml is not None:
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "task.xml")
            with open(path, "wb") as fh:
                fh.write(xml.encode("utf-16"))
            return _run_win_cmd(argv + ["/XML", path, "/F"], timeout=30)
    if action == "/QueryXML":
        argv[1] = "/Query"
        argv.append("/XML")
    if action == "/Delete":
        argv.append("/F")
    return _run_win_cmd(argv, timeout=15 if action == "/End" else 30)


def _stop_win_agent(host_id: str, task_name: str, *, wait_s: float = 5.0, worker_home: Optional[str] = None) -> None:
    """优雅停止 Windows 上正在运行的 labmon-agent-<host_id> 进程（强杀前严格核验进程创建时间与身份，绝不误杀 PID 复用的无关进程或在跑任务）。"""
    pid_file = _pid_file_path(host_id)
    stop_file = _stop_file_path(host_id)
    info = _read_pid_info(pid_file)
    pid = int(info["pid"]) if info else None
    verified = info is not None and _verify_win_agent_pid(info, host_id, worker_home)
    pid_identity = _file_id(Path(pid_file)) if verified else None
    stop_identity = None
    if verified:
        try:
            _checked_file(Path(stop_file))
            _write_atomic(stop_file, json.dumps({"pid": pid, "t": time.time()}))
            stop_identity = _file_id(Path(stop_file))
        except OSError:
            pass
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while time.monotonic() < deadline:
            if not _verify_win_agent_pid(info, host_id, worker_home):
                break
            time.sleep(0.2)
    try:
        _win_task(task_name, "/End")
    except (OSError, subprocess.SubprocessError):
        pass
    # 强杀前二次复核 PID 身份与创建时间，防止等待/schtasks /End 间隙 PID 复用或陈旧记录误杀其他进程
    if info is not None and _verify_win_agent_pid(info, host_id, worker_home):
        try:
            # 仅结束已核验的 Agent 自身 PID，严禁加 /T 避免误杀已独立进程组运行的 worker 与训练子进程
            _run_win_cmd(["taskkill", "/PID", str(pid), "/F"], timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    for fp, identity in ((stop_file, stop_identity), (pid_file, pid_identity)):
        with contextlib.suppress(OSError):
            if identity and identity == _file_id(Path(fp)):
                os.unlink(fp)


def _resolve_token(explicit: Optional[str], token_file: Optional[str], host_id: str) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    env_tok = (os.environ.get("LABMON_AGENT_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    cand = _expand(token_file) if token_file else _token_file_path(host_id)
    if os.path.isfile(cand):
        with open(cand, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        if val:
            return val
    raise RuntimeError("未找到 Agent 令牌：请设置 LABMON_AGENT_TOKEN 或提供 --token-file")


def _ensure_linux_linger() -> Optional[str]:
    """Linux：确保当前账号已开启 systemd linger（无人登录也能开机自启，参考 service.linger_hint）；失败返回温和提示。"""
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or (str(os.getuid()) if hasattr(os, "getuid") else "")
    if not user:
        return "未能识别当前用户名：若需无人登录时开机自启，请执行 sudo loginctl enable-linger <用户名>"
    try:
        r = _run_child(["loginctl", "show-user", user, "--property=Linger"], timeout=10)
        if r.returncode == 0 and r.stdout.strip() == "Linger=yes":
            return None
        r2 = _run_child(["loginctl", "enable-linger", user], timeout=10)
        if r2.returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "未能自动开启 linger（无人登录时开机可能不会自启）；如需开机常驻，请管理员运行：sudo loginctl enable-linger %s" % user


AGENT_UNINSTALLED_EXIT_CODE = 78
_UNINSTALL_DELAYS = (2, 5, 15, 60, 300)
_UNINSTALL_STATES = ("active", "uninstalling", "autostart_disabled", "files_cleaned", "service_removed", "completed")


class _UninstallError(Exception):
    """只传固定原因码，禁止将系统输出写入清单。"""


def _service_identity(host):
    if sys.platform == "win32":
        return "windows_task", _win_task_name(host)
    if sys.platform == "darwin":
        return "launchd", "com.labmon.agent." + host
    if sys.platform.startswith("linux"):
        return "systemd_user", _win_task_name(host) + ".service"
    return "manual", ""


def _manifest_path(host):
    return Path(_agent_state_dir()) / ("agent-%s.install.json" % _validate_host_id(host))


def _owned_paths(host):
    # 清单只有用途，没有可供调用方指定的路径。稳定入口可能被其他主机或启动器引用。
    store = _UpdateStore(host)
    paths = dict(token=Path(_token_file_path(host)), update=store.ledger, pid=Path(_pid_file_path(host)),
                 source=store.path, backup=store.backup,
                 lock=Path(_agent_state_dir()) / ("agent-%s.lock" % host))
    paths["revocation"] = paths["token"].with_suffix(".revocation")
    kind, name = _service_identity(host)
    if kind == "windows_task":
        paths["launcher"] = Path(_win_launcher_path(host))
    elif kind == "launchd":
        paths["service"] = Path.home() / "Library/LaunchAgents" / (name + ".plist")
    elif kind == "systemd_user":
        paths["service"] = Path.home() / ".config/systemd/user" / name
    return paths


def _checked_file(path):
    # 用户目录之上可能有系统链接（如 macOS 的 /var）。从可信根逐段核验，拒绝目录替换和硬链接。
    root = Path.home()
    if root not in path.parents:
        root = Path(_dist_root()).parent
    if root not in path.parents or ".." in path.parts:
        raise _UninstallError("unsafe_path")
    try:
        current = root
        _safe_path(current)
        for part in path.relative_to(root).parts:
            current = current / part
            _safe_path(current)
        info = path.lstat()
    except FileNotFoundError:
        return None
    except PermissionError as exc:
        if getattr(exc, "winerror", None) in (32, 33):
            raise
        raise _UninstallError("unsafe_path") from None
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _UninstallError("unsafe_path")
    return info


def _file_id(path):
    info = _checked_file(path)
    if info is None:
        return None
    # 同名替换、原地改写、目录迁移均须重新确认归属。令牌不单独存摘要。
    meta = (str(path), info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size)
    digest = hashlib.sha256(repr(meta).encode())
    if path.suffix != ".lock":
        with path.open("rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                raise _UninstallError("file_changed")
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
    return digest.hexdigest()


def _install_lock_path(host):
    # 避免与主机名以 .install 结尾的实例锁重名。
    return _manifest_path(host).with_suffix(".lck")


def _install_lock(host, *, nonblocking=False):
    path = _install_lock_path(host)
    _checked_file(path)
    return _FileLock(str(path), nonblocking=nonblocking)


def _new_manifest(host):
    import secrets
    kind, name = _service_identity(host)
    return dict(schema=1, host_id=host, install_id=secrets.token_hex(16),
                service_kind=kind, service_name=name, owned_files={}, shared_script=True,
                uninstall_state="active", deletion_id=None, retry_count=0, retry_at=0,
                last_error_code=None)


_UNINSTALL_ERRORS = (
    None, "unsafe_path", "file_changed", "task_mismatch", "task_permission", "task_query_failed",
    "task_present", "task_delete_failed", "service_missing", "service_mismatch", "service_error",
    "disable_failed", "bootout_pending", "bootout_failed", "stop_failed", "reload_failed",
    "worker_same_cgroup", "cgroup_unknown", "cgroup_busy", "sharing_violation", "file_error",
)


def _valid_progress(data):
    return (data.get("uninstall_state") in _UNINSTALL_STATES
            and data.get("last_error_code") in _UNINSTALL_ERRORS
            and type(data.get("retry_count")) is int and 0 <= data["retry_count"] <= len(_UNINSTALL_DELAYS)
            and type(data.get("retry_at")) in (int, float) and 0 <= data["retry_at"] < 1e12
            and isinstance(data.get("shared_script"), bool))


def _valid_ownership(host, files):
    if not isinstance(files, dict) or files.keys() - _owned_paths(host).keys():
        return False
    return all(isinstance(item, dict) and isinstance(item.get("created"), bool)
               and _valid_target(item.get("identity"), 1) for item in files.values())


def _read_manifest(host):
    path = _manifest_path(host)
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    _checked_file(path)
    try:
        data = json.loads(path.read_bytes())
    except ValueError:
        raise _UninstallError("invalid_manifest") from None
    if not isinstance(data, dict) or data.get("schema") != 1 or data.get("host_id") != host:
        raise _UninstallError("invalid_manifest")
    if (data.get("service_kind"), data.get("service_name")) != _service_identity(host):
        raise _UninstallError("service_mismatch")
    if (not _revocation_hex(data.get("install_id"))
            or ("host_gen" in data and not _revocation_hex(data["host_gen"]))
            or (data.get("deletion_id") is not None and not _revocation_hex(data["deletion_id"]))
            or not _valid_progress(data) or not _valid_ownership(host, data.get("owned_files"))):
        raise _UninstallError("invalid_manifest")
    return data


def _save_manifest(data, **changes):
    path = _manifest_path(data["host_id"])
    _checked_file(path)
    data.update(changes)
    _publish_bytes(path, json.dumps(data, allow_nan=False).encode())


def _record_file(data, role, path, created):
    data["owned_files"][role] = dict(identity=_file_id(path), created=created)


def _install_file(data, role, contents):
    path = _owned_paths(data["host_id"])[role]
    created = _checked_file(path) is None
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _publish_bytes(path, contents, private=role == "revocation")
    _record_file(data, role, path, created)
    return str(path)


def _check_install_locations(args, host):
    # 自定义输入不能与安装器写入或收回的文件重合，包括经过软链的别名。
    paths = list(_owned_paths(host).values()) + [_manifest_path(host), Path(_stop_file_path(host)),
                                                _install_lock_path(host)]
    reserved = {path.resolve() for path in paths}
    if Path(__file__).resolve() in reserved:
        raise _UninstallError("unsafe_path")
    for arg in ("token_file", "revocation_key_file", "ca", "log_file"):
        value = getattr(args, arg, None)
        if value and Path(_expand(value)).resolve() in reserved:
            raise _UninstallError("unsafe_path")
    for arg in ("worker_home", "data_root"):
        value = getattr(args, arg, None)
        if value:
            root = Path(_expand(value)).resolve()
            if any(root == path or root in path.parents for path in reserved):
                raise _UninstallError("unsafe_path")


def _revocation_hex(value, size=32):
    return isinstance(value, str) and len(value) == size and re.fullmatch("[0-9a-f]+", value) is not None


def _private_key_input(path):
    path = Path(_expand(path))
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise _UninstallError("unsafe_path")
    _safe_path(path)
    if os.name != "nt" and info.st_mode & 0o077:
        raise _UninstallError("unsafe_path")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise _UninstallError("file_changed")
        raw = stream.read(67)
    if not re.fullmatch(b"[0-9a-f]{64}(?:\r?\n)?", raw):
        raise ValueError("卸载认证密钥文件格式不正确")
    return raw.strip().decode("ascii")


def _confirmation_settings(args):
    # 延迟收尾时服务定义可能已删除。只在专属私密文件内保存确认所需的连接设置。
    urls = [v.strip() for v in args.url.split(",") if v.strip()]
    if not urls:
        raise ValueError("缺少可信安装入口")
    for url in urls:
        parsed = urllib.parse.urlsplit(url)
        if (not parsed.hostname or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.scheme != "https"):
            raise ValueError("可信安装须使用不含凭据的 HTTPS 入口")
    return dict(urls=urls, ca_path=_expand(args.ca) if args.ca else None,
                tls_server_name=_validate_tls_server_name(getattr(args, "tls_server_name", None)))


def _install_binding(args, data, previous, token):
    generation = getattr(args, "host_gen", None)
    iid = getattr(args, "install_id", None)
    source = getattr(args, "revocation_key_file", None)
    dest = _owned_paths(data["host_id"])["revocation"]
    if previous and "revocation" in previous["owned_files"]:
        old = _owned_file(previous, "revocation")
    else:
        old = None
    if all(value is None for value in (generation, iid, source)):
        if old:
            old.unlink()
        return
    if not source or not _revocation_hex(generation) or not _revocation_hex(iid):
        raise ValueError("可信安装须同时提供主机代次、新安装编号和卸载认证密钥文件")
    if previous and previous["install_id"] == iid:
        raise ValueError("重装须使用新的安装编号")
    if not old and _checked_file(dest):
        raise _UninstallError("file_changed")
    key = _private_key_input(source)
    if key == token:
        raise ValueError("卸载认证密钥必须独立于主机令牌")
    settings = _confirmation_settings(args)
    data.update(install_id=iid, host_gen=generation)
    _install_file(data, "revocation", json.dumps(dict(key=key, settings=settings)).encode("utf-8"))


def _load_binding(data):
    if not data or not _revocation_hex(data.get("host_gen")):
        return None
    try:
        path = _owned_file(data, "revocation")
        token = _owned_file(data, "token")
        if not path or not token or (os.name != "nt" and path.stat().st_mode & 0o077):
            return None
        private = json.loads(path.read_text(encoding="utf-8"))
        identity = {k: data[k] for k in ("host_id", "host_gen", "install_id")}
        return _RevocationBinding(identity, private["key"], token.read_text(encoding="utf-8").strip(),
                                  private["settings"])
    except (_UninstallError, OSError, ValueError, KeyError, TypeError):
        return None


def _revocation_proof(key, fields):
    import hmac
    raw = json.dumps(fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hmac.new(bytes.fromhex(key), raw, hashlib.sha256).hexdigest()


def _unique_receipt(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("删除回执字段重复")
    return obj


class _RevocationBinding:
    def __init__(self, identity, key, token, settings):
        self.identity = identity
        self.key = key
        self.token = token
        self.settings = settings

    def challenge(self, req):
        nonce = os.urandom(16).hex()
        req.add_header("X-Labmon-Agent-Revocation", "1")
        req.add_header("X-Labmon-Agent-Nonce", nonce)
        for name, value in self.identity.items():
            req.add_header("X-Labmon-" + name.replace("_", "-"), value)
        return nonce

    def verify(self, status, body, nonce, *, now=None):
        import hmac
        if status != 410 or not isinstance(body, dict) or not _revocation_hex(nonce):
            return False
        issued, expires = body.get("issued_at"), body.get("expires_at")
        if type(issued) is not int or type(expires) is not int or expires != issued + 300:
            return False
        # 最多容忍签发方快 30 秒，不延长截止时间。
        if not issued - 30 <= (time.time() if now is None else now) < expires:
            return False
        deletion, proof = body.get("deletion_id"), body.get("proof")
        if not _revocation_hex(deletion) or not _revocation_hex(proof, 64) or type(body.get("protocol")) is not int:
            return False
        fields = dict(self.identity, protocol=1, code="host_deleted", nonce=nonce,
                      deletion_id=deletion, issued_at=issued, expires_at=expires)
        return body == dict(fields, proof=proof) and hmac.compare_digest(_revocation_proof(self.key, fields), proof)

    def confirm(self, deletion):
        client = _HttpClient(token=self.token, redirect_handler=_NoRedirect(), **self.settings)
        for attempt in range(2):
            url = client.urls[attempt % len(client.urls)] + "/api/agent/ack"
            req = urllib.request.Request(url, method="POST", headers={
                "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
            fields = dict(self.identity, protocol=1, code="uninstall_completed", deletion_id=deletion,
                          nonce=self.challenge(req))
            req.data = json.dumps(dict(fields, proof=_revocation_proof(self.key, fields))).encode("utf-8")
            try:
                with client._opener.open(req, timeout=3) as response:
                    if response.status == 200 and json.loads(response.read(256)) == {"ok": True}:
                        return
            except urllib.error.HTTPError as exc:
                exc.close()
            except (OSError, ValueError, http.client.HTTPException):
                continue
        _log("卸载确认未送达，继续清理本机凭据")


class _RevocationTransport:
    """仅包裹常驻 _HttpClient 的单次发送。轮转、重载和压缩回退各自生成挑战。"""

    def __init__(self, client, binding, deleted):
        self.opener = client._opener
        self.binding = binding
        self.deleted = deleted
        self.revoked = False
        client._opener = self

    def open(self, req, timeout):
        # 增量同步遇到非 200 会回退全量。删除已确认时不再发第二次业务请求。
        if self.revoked:
            raise urllib.error.HTTPError(req.full_url, 410, "Gone", {}, io.BytesIO(b"{}"))
        path = urllib.parse.urlsplit(req.full_url).path
        if (not path.endswith(("/api/agent/poll", "/api/agent/sync", "/api/agent/bundle", "/api/agent/ack"))
                or req.get_header("Authorization") != "Bearer " + self.binding.token):
            return self.opener.open(req, timeout=timeout)
        nonce = self.binding.challenge(req)
        try:
            return self.opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code != 410:
                raise
            with exc:
                try:
                    raw = exc.read(4097)
                    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_receipt) if len(raw) <= 4096 else None
                except (ValueError, RecursionError):
                    body = None
            if self.binding.verify(exc.code, body, nonce):
                self.revoked = True
                self.deleted(body, nonce)
            # 普通错误处理无需读取证明，也不能把代理返回的原文写入日志。
            raise urllib.error.HTTPError(req.full_url, 410, "Gone", exc.headers, io.BytesIO(b"{}")) from None


def _install_service(args: argparse.Namespace) -> int:
    host = _validate_host_id(args.host)
    _check_install_locations(args, host)
    with _install_lock(host):
        previous = _read_manifest(host)
        data = _new_manifest(host)
        if previous:
            # 同机重装只接续尚未被替换的控制副本。重装前的辅助进程不能操作新代次。
            for role in ("source", "backup", "update", "lock"):
                old = previous["owned_files"].get(role)
                if old and _file_id(_owned_paths(host)[role]) == old["identity"]:
                    data["owned_files"][role] = old
        token = _resolve_token(args.token, args.token_file, host)
        _install_binding(args, data, previous, token)
        return _register_service(args, data, token)


def _register_service(args, data, tok):
    hid = data["host_id"]
    tf = _install_file(data, "token", (tok + "\n").encode())
    if sys.platform == "win32":
        _secure_win_file(tf)
    run_args = _service_run_args(args, data, tf)
    script = os.path.abspath(__file__)
    explicit_log = getattr(args, "log_file", None)
    log_file = _expand(explicit_log) if (explicit_log and str(explicit_log).strip()) else _default_log_file_path(hid)
    os.makedirs(os.path.dirname(log_file), exist_ok=True)
    in_dist = _is_in_dist_versions(script, _dist_root())
    if data["service_kind"] == "windows_task":
        return _install_windows(args, data, script, in_dist, run_args, log_file)
    entry = [sys.executable or "python3", script]
    if in_dist and data["service_kind"] != "manual":
        # 保留安装器切换的软链，不能解析到随更新清理的旧版 venv。
        entry = [os.path.join(_dist_root(), "bin", "labmon"), "agent"]
    argv = entry + run_args
    if data["service_kind"] == "launchd":
        return _install_launchd(data, argv, log_file)
    if data["service_kind"] == "systemd_user":
        if explicit_log and str(explicit_log).strip():
            argv.extend(["--log-file", log_file])
        return _install_systemd(data, argv)
    _save_manifest(data)
    print("[labmon-agent] 当前平台（%s）请使用对应平台任务计划运行：%s" % (sys.platform, " ".join(argv)))
    return 0


def _service_run_args(args, data, tf):
    hid, data_root = data["host_id"], _expand(args.data_root)
    run_args = [
        "run", "--url", args.url, "--host", hid, "--token-file", tf,
        "--data-root", data_root, "--interval", str(args.interval), "--install-id", data["install_id"],
    ]
    worker_home = getattr(args, "worker_home", None)
    if worker_home and str(worker_home).strip():
        run_args.extend(["--worker-home", _expand(worker_home)])
    py_arg = getattr(args, "python", None)
    if py_arg and str(py_arg).strip():
        run_args.extend(["--python", _norm_python_arg(py_arg)])
    if args.ca:
        run_args.extend(["--ca", _expand(args.ca)])
    tls_sni = _validate_tls_server_name(getattr(args, "tls_server_name", None))
    if tls_sni:
        run_args.extend(["--tls-server-name", tls_sni])
    return run_args


def _launch_target(label):
    return "gui/%d/%s" % (os.getuid(), label)


def _install_launchd(data, argv, log_file):
    label = data["service_name"]
    obj = dict(Label=label, ProgramArguments=argv, RunAtLoad=True, KeepAlive=True,
               StandardOutPath=log_file, StandardErrorPath=log_file)
    target = _launch_target(label)
    if _run_child(["launchctl", "bootout", target]).returncode:
        if _run_child(["launchctl", "print", target]).returncode == 0:
            _log("launchctl bootout 失败，旧服务仍已加载")
            return 1
    plist = _install_file(data, "service", plistlib.dumps(obj))
    _save_manifest(data)
    if _run_child(["launchctl", "enable", target]).returncode:
        _log("launchctl enable 失败")
        return 1
    if _run_child(["launchctl", "bootstrap", "gui/%d" % os.getuid(), plist]).returncode:
        _log("launchctl bootstrap 失败")
        return 1
    print("[labmon-agent] 已安装并启动 macOS LaunchAgent：%s（日志：%s）" % (label, log_file))
    return 0


def _install_systemd(data, argv):
    unit_name = data["service_name"]
    exec_s = " ".join('"%s"' % a.replace('"', '\\"') for a in argv)
    # 退出码只防重启。即使监督进程保护退出，也不能让服务管理器清空同组训练。
    unit = (
        "[Unit]\nDescription=labmon outbound HTTPS agent (%s)\nAfter=network-online.target\n\n"
        "[Service]\nType=simple\nExecStart=%s\nRestart=always\nRestartSec=5\n"
        "KillMode=process\nRestartPreventExitStatus=%d\n\n[Install]\nWantedBy=default.target\n"
    ) % (data["host_id"], exec_s, AGENT_UNINSTALLED_EXIT_CODE)
    _install_file(data, "service", unit.encode())
    _save_manifest(data)
    for cmd in (["daemon-reload"], ["enable", unit_name], ["restart", unit_name]):
        if _run_child(["systemctl", "--user"] + cmd).returncode:
            _log("systemctl --user %s 失败" % cmd[0])
            return 1
    print("[labmon-agent] 已安装并重启 systemd 用户服务：%s" % unit_name)
    hint = _ensure_linux_linger()
    if hint:
        print("[labmon-agent] 提示：%s" % hint)
    return 0


def _windows_entry(data, script, in_dist):
    stable = Path(_stable_agent_script_path())
    if in_dist:
        source = _build_win_launcher_source(os.path.join(_dist_root(), "bin"), str(stable))
        return _install_file(data, "launcher", source.encode())
    if Path(script) == stable:
        return script
    source = Path(script).read_bytes()
    if _checked_file(stable) is None:
        stable.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with _staged(stable, lambda stream: stream.write(source)) as tmp:
            try:
                os.link(tmp, stable)
            except OSError:
                pass
    # 其他安装可能仍在使用旧入口，不覆盖它。不同版本使用本机专属启动器。
    if _checked_file(stable) and stable.read_bytes() == source:
        return str(stable)
    data["shared_script"] = False
    return _install_file(data, "launcher", source)


def _install_windows(args, data, script, in_dist, run_args, log_file):
    hid, task_name = data["host_id"], data["service_name"]
    data_root, worker_home = _expand(args.data_root), getattr(args, "worker_home", None)
    at_startup = bool(getattr(args, "at_startup", False))
    entry_script = _windows_entry(data, script, in_dist)
    py_exe = _win_service_python(in_dist)
    os.makedirs(data_root, exist_ok=True)
    win_run_args = [entry_script] + list(run_args) + ["--log-file", log_file]
    acct, sid = _win_current_user()
    # Task Scheduler XML <UserId> 优先写纯 ASCII SID（微软 Schema 官方支持且免疫中文用户名/非 UTF-8 代码页乱码）
    task_user = sid or acct
    xml_text = _build_win_task_xml(
        hid, py_exe, win_run_args, data_root,
        user_id=task_user, at_startup=at_startup,
    )
    data["owner"] = hashlib.sha256((sid or "").encode()).hexdigest()
    data["task_identity"] = _task_identity(xml_text, task_user, data["install_id"], task_name)
    # 重装前先停掉旧实例，防止 IgnoreNew 挡住新令牌与新配置生效
    eff_wh = _expand(worker_home) if (worker_home and str(worker_home).strip()) else os.path.join(data_root, "labmon")
    _stop_win_agent(hid, task_name, worker_home=eff_wh)
    rc_cr, out_cr, err_cr = _win_task(task_name, "/Create", xml_text)
    if rc_cr != 0:
        message = "schtasks 注册开机自启（--at-startup / S4U）任务失败" if at_startup else "schtasks 注册计划任务失败"
        _log(_win_task_error(message, rc_cr, out_cr, err_cr, at_startup=at_startup))
        return 1
    _save_manifest(data)
    rc_run, out_run, err_run = _win_task(task_name, "/Run")
    if rc_run != 0:
        _log(_win_task_error(f"计划任务已注册但立即启动失败（{task_name}）", rc_run, out_run, err_run))
        return 1
    mode_desc = "开机自启（S4U）" if at_startup else "当前用户登录自启（免提权）"
    print("[labmon-agent] 已安装并启动 Windows 计划任务：%s（模式：%s，入口：%s，日志：%s）"
          % (task_name, mode_desc, entry_script, log_file))
    if not at_startup:
        print("[labmon-agent] 提示：默认仅在当前用户登录 Windows 后自启；如需无人登录开机自启，请以管理员身份运行并加 --at-startup。")
    return 0


def _service_status(host: str) -> int:
    hid = _validate_host_id(host)
    kind, name = _service_identity(hid)
    if kind == "windows_task":
        rc, out, err = _win_task(name, "/Query")
        print((out or err).strip())
        return rc
    if sys.platform == "darwin":
        cmd = ["launchctl", "print", _launch_target(name)]
    elif sys.platform.startswith("linux"):
        cmd = ["systemctl", "--user", "is-active", name]
    else:
        print("当前平台不支持查询 Agent 服务")
        return 1
    result = _run_child(cmd)
    out = result.stdout.strip()
    if sys.platform == "darwin":
        # launchctl 完整输出含环境变量，只显示服务状态。
        out = next((line.strip() for line in out.splitlines() if line.strip().startswith("state = ")), "")
    print(out or result.stderr.strip() or "未查到服务状态")
    return result.returncode


def _task_identity(xml, sid, install_id, task_name):
    import xml.etree.ElementTree as ET
    try:
        task = ET.fromstring(xml)
    except ET.ParseError:
        raise _UninstallError("task_mismatch") from None
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    uri = task.findtext("t:RegistrationInfo/t:URI", namespaces=ns)
    if uri and uri != "\\" + task_name:
        raise _UninstallError("task_mismatch")
    users = task.findall("t:Principals/t:Principal/t:UserId", ns)
    actions = task.findall("t:Actions/*", ns)
    if not sid or len(users) != 1 or users[0].text != sid or len(actions) != 1:
        raise _UninstallError("task_mismatch")
    fields = [task.findtext("t:Actions/t:Exec/t:" + k, namespaces=ns)
              for k in ("Command", "Arguments", "WorkingDirectory")]
    if not all(fields) or "--install-id " + install_id not in fields[1]:
        raise _UninstallError("task_mismatch")
    return hashlib.sha256(json.dumps([sid] + fields).encode()).hexdigest()


def _query_task(data, sid):
    rc, out, err = _win_task(data["service_name"], "/QueryXML")
    if rc:
        if not _win_task_error("", rc, out, err, skip_missing=True):
            return False
        raise _UninstallError("task_permission" if _task_denied(err or out) else "task_query_failed")
    if _task_identity(out, sid, data["install_id"], data["service_name"]) != data.get("task_identity"):
        raise _UninstallError("task_mismatch")
    return True


def _delete_task(data, self_uninstall):
    name = data["service_name"]
    _, sid = _win_current_user()
    if not sid or hashlib.sha256(sid.encode()).hexdigest() != data.get("owner"):
        raise _UninstallError("task_mismatch")
    if not _query_task(data, sid):
        if not self_uninstall:
            print("[labmon-agent] 未找到或已注销 Windows 计划任务（跳过）")
        return
    if data["uninstall_state"] != "uninstalling":
        raise _UninstallError("task_present")
    if not self_uninstall:
        _owned_file(data, "pid")
        _stop_win_agent(data["host_id"], name)
    rc, out, err = _win_task(name, "/Delete")
    if rc and _win_task_error("", rc, out, err, skip_missing=True):
        raise _UninstallError("task_permission" if _task_denied(err or out) else "task_delete_failed")
    if _query_task(data, sid):
        raise _UninstallError("task_present")


def _owned_file(data, role):
    path = _owned_paths(data["host_id"])[role]
    identity = _file_id(path)
    if identity is None:
        return None
    if identity != data["owned_files"].get(role, {}).get("identity"):
        raise _UninstallError("file_changed")
    return path


def _service_args(data):
    path = _owned_file(data, "service")
    if not path:
        raise _UninstallError("service_missing")
    if data["service_kind"] == "launchd":
        obj = plistlib.loads(path.read_bytes())
        if obj.get("Label") != data["service_name"]:
            raise _UninstallError("service_mismatch")
        argv = obj.get("ProgramArguments", [])
    else:
        lines = path.read_text(encoding="utf-8").splitlines()
        commands = [line.partition("=")[2] for line in lines if line.startswith("ExecStart=")]
        if len(commands) != 1:
            raise _UninstallError("service_mismatch")
        argv = shlex.split(commands[0])
    if argv[2:3] != ["run"]:
        raise _UninstallError("service_mismatch")
    opts = dict(zip(argv[3::2], argv[4::2]))
    if opts.get("--host") != data["host_id"] or opts.get("--install-id") != data["install_id"]:
        raise _UninstallError("service_mismatch")
    return opts


def _service_command(cmd, code):
    result = _run_child(cmd, timeout=30)
    if result.returncode:
        raise _UninstallError(code)
    return result.stdout


def _save_progress(data, **changes):
    current = _read_manifest(data["host_id"])
    if not current or current["install_id"] != data["install_id"]:
        raise _UninstallError("install_mismatch")
    _save_manifest(data, **changes)


def _disable_service(data, self_uninstall):
    kind, name = data["service_kind"], data["service_name"]
    if kind == "windows_task":
        _delete_task(data, self_uninstall)
    elif kind == "launchd":
        _service_args(data)
        _service_command(["launchctl", "disable", _launch_target(name)], "disable_failed")
    elif kind == "systemd_user":
        _service_args(data)
        # disable 默认隐式 reload，隔离检查通过前也要避免。
        _service_command(["systemctl", "--user", "disable", name, "--no-reload"], "disable_failed")
    _save_progress(data, uninstall_state="autostart_disabled")


def _proc_group(pid):
    lines = (Path("/proc") / str(pid) / "cgroup").read_text(encoding="utf-8").splitlines()
    groups = [line[3:] for line in lines if line.startswith("0::/")]
    if len(groups) != 1 or ".." in groups[0].split("/"):
        raise _UninstallError("cgroup_unknown")
    return groups[0]


def _check_group_members(group, main_pid):
    # 即使 worker.pid 已消失，训练或子控制组仍可能存活。只查本服务，不遍历系统进程。
    folder = Path("/sys/fs/cgroup") / group.lstrip("/")
    members = {int(s) for s in (folder / "cgroup.procs").read_text(encoding="utf-8").split()}
    if members - {main_pid} or any(p.is_dir() for p in folder.iterdir()):
        raise _UninstallError("cgroup_busy")
    if main_pid and main_pid not in members:
        raise _UninstallError("cgroup_unknown")


def _systemd_group(data, *, removed=False):
    name = data["service_name"]
    output = _service_command(["systemctl", "--user", "show", name, "--all",
                               "--property=MainPID,ControlGroup,FragmentPath,DropInPaths,KillMode"], "cgroup_unknown")
    values = dict(line.split("=", 1) for line in output.splitlines() if "=" in line)
    path = str(_owned_paths(data["host_id"])["service"])
    if removed:
        # unit 已删除，刷新前 systemd 仍可能保留原路径。
        if (values.get("MainPID") != "0" or values.get("ControlGroup") != ""
                or values.get("FragmentPath") not in ("", path) or values.get("DropInPaths")):
            raise _UninstallError("cgroup_unknown")
        return 0, ""
    if values.get("FragmentPath") != path or values.get("DropInPaths") or values.get("KillMode") != "process":
        raise _UninstallError("service_mismatch")
    return int(values["MainPID"]), values["ControlGroup"]


def _check_isolation(data, opts, self_uninstall):
    name = data["service_name"]
    pid, group = _systemd_group(data)
    own = _proc_group("self")
    if pid and _proc_group(pid) != group:
        raise _UninstallError("cgroup_unknown")
    if self_uninstall and pid and (pid != os.getpid() or group != own):
        raise _UninstallError("cgroup_unknown")
    if group and (not group.endswith("/" + name) or ".." in group.split("/")):
        raise _UninstallError("cgroup_unknown")
    home = Path(opts.get("--worker-home") or os.path.join(opts["--data-root"], "labmon"))
    _check_worker_group(home / "hosts" / data["host_id"] / "worker.pid", group or own)
    if group:
        _check_group_members(group, pid)
    elif pid or own.endswith("/" + name):
        raise _UninstallError("cgroup_unknown")
    return pid


def _check_worker_group(path, group):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise _UninstallError("cgroup_unknown")
    worker = _read_pid_file(str(path))
    if not worker:
        raise _UninstallError("cgroup_unknown")
    worker_group = _proc_group(worker)
    if worker_group == group or worker_group.startswith(group + "/"):
        raise _UninstallError("worker_same_cgroup")


def _quiesce_systemd(data, self_uninstall):
    opts = _service_args(data)
    try:
        pid = _check_isolation(data, opts, self_uninstall)
    except (OSError, ValueError, KeyError):
        raise _UninstallError("cgroup_unknown") from None
    if pid and not self_uninstall:
        if pid == os.getpid():
            raise _UninstallError("cgroup_unknown")
        _service_command(["systemctl", "--user", "stop", data["service_name"]], "stop_failed")


def _clean_owned(data):
    # 清单可能来自上一次中断。先核对整组，删除前再次核验，缺失文件按已清理处理。
    for role in data["owned_files"]:
        _owned_file(data, role)
    roles = ("backup", "source", "update", "pid", "lock", "launcher")
    if not data["deletion_id"]:
        roles += ("token", "revocation")
    _unlink_roles(data, roles)


def _unlink_roles(data, roles):
    for role in roles:
        if role in data["owned_files"]:
            path = _owned_file(data, role)
            if path:
                path.unlink()


def _finish_service(data, self_uninstall):
    kind = data["service_kind"]
    if kind == "launchd":
        if self_uninstall:
            raise _UninstallError("bootout_pending")
        target = _launch_target(data["service_name"])
        status = _run_child(["launchctl", "print", target], timeout=15)
        # 113 表示服务未加载，可能从未启动或上次已完成 bootout。
        if status.returncode != 113:
            if status.returncode or data["install_id"] not in status.stdout.split():
                raise _UninstallError("service_mismatch")
            _service_command(["launchctl", "bootout", target], "bootout_failed")
    elif kind == "systemd_user":
        _service_command(["systemctl", "--user", "daemon-reload"], "reload_failed")
    if data["deletion_id"]:
        _save_progress(data, uninstall_state="service_removed", last_error_code=None)
    _finish_credentials(data)


def _finish_credentials(data):
    if data["deletion_id"]:
        binding = _load_binding(data)
        if binding:
            try:
                binding.confirm(data["deletion_id"])
            except Exception:
                _log("卸载确认不可用，继续清理本机凭据")
        _unlink_roles(data, ("token", "revocation"))
    _save_progress(data, uninstall_state="completed", last_error_code=None, retry_at=0)


def _uninstall_steps(data, self_uninstall):
    kind = data["service_kind"]
    if data["uninstall_state"] == "service_removed":
        return _finish_credentials(data)
    resuming = data["uninstall_state"] == "files_cleaned"
    if data["uninstall_state"] == "active":
        _save_progress(data, uninstall_state="uninstalling")
    if data["uninstall_state"] == "uninstalling":
        _disable_service(data, self_uninstall)
    elif kind == "windows_task":
        _delete_task(data, self_uninstall)
    if data["uninstall_state"] == "autostart_disabled":
        if kind == "systemd_user":
            _quiesce_systemd(data, self_uninstall)
        _clean_owned(data)
        _save_progress(data, uninstall_state="files_cleaned", last_error_code=None)
    if kind in ("launchd", "systemd_user"):
        service = _owned_file(data, "service")
        if resuming and kind == "systemd_user":
            # 崩溃前核实的进程归属已过期，恢复时不能沿用。
            if service:
                _quiesce_systemd(data, self_uninstall)
            else:
                _systemd_group(data, removed=True)
        if service:
            service.unlink()
    _finish_service(data, self_uninstall)


def _uninstall_failure(data, code):
    count = data["retry_count"]
    retry_at = 0
    if code == "sharing_violation" and count < len(_UNINSTALL_DELAYS):
        retry_at = time.time() + _UNINSTALL_DELAYS[count]
    _save_progress(data, last_error_code=code, retry_at=retry_at)
    hint = "请以管理员身份打开 PowerShell 后重试" if code == "task_permission" else "可用 uninstall 继续"
    _log("Agent 卸载未完成（%s），%s" % (code, hint))
    return 1


def _uninstall_locked(data, self_uninstall, retry):
    if data["uninstall_state"] == "completed":
        return 0
    if retry:
        if (data["uninstall_state"] not in ("autostart_disabled", "service_removed")
                or data["last_error_code"] != "sharing_violation" or not data["retry_at"] or data["retry_count"] >= len(_UNINSTALL_DELAYS)):
            return 1
        _save_progress(data, retry_count=data["retry_count"] + 1, retry_at=0)
    try:
        _uninstall_steps(data, self_uninstall)
    except _UninstallError as exc:
        if str(exc) == "install_mismatch":
            raise
        return _uninstall_failure(data, str(exc))
    except OSError as exc:
        locked = getattr(exc, "winerror", None) in (32, 33)
        return _uninstall_failure(data, "sharing_violation" if locked else "file_error")
    except (ValueError, subprocess.SubprocessError):
        return _uninstall_failure(data, "service_error")
    return 0


def _uninstall_service(args, *, self_uninstall=False, install_id=None, retry=False):
    host = _validate_host_id(args.host)
    try:
        with _install_lock(host):
            data = _read_manifest(host)
            if data is None:
                raise _UninstallError("manifest_missing")
            if (self_uninstall or install_id is not None) and install_id != data["install_id"]:
                raise _UninstallError("install_mismatch")
            rc = _uninstall_locked(data, self_uninstall, retry)
            if not retry and data["service_kind"] == "windows_task" and data["retry_at"]:
                _start_cleanup_helper(data)
    except (_UninstallError, OSError, subprocess.SubprocessError) as exc:
        _log("Agent 卸载未完成（%s）" % (str(exc) if isinstance(exc, _UninstallError) else "file_error"))
        return 1
    if not rc and not self_uninstall:
        print("[labmon-agent] 已卸载：%s" % host)
    return rc


def _start_cleanup_helper(data):
    pid = os.getpid()
    stamp = _win_proc_start(pid)
    if not stamp:
        return
    # 固定程序经匿名管道交付，避免从待删目录重新加载代码或把清理路径交给子进程。
    cmd = _controller_command(_CLEANUP_HELPER, __file__, data["host_id"], data["install_id"], pid, stamp)
    source = _installed_source()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=LabmonAgent._clean_child_env(), close_fds=True, **_no_window_kwargs())
    with proc.stdin as stream:
        stream.write(source)


def _cleanup_after_exit(host, install_id, pid, stamp, *, sleep=time.sleep):
    for delay in _UNINSTALL_DELAYS:
        sleep(delay)
        current = _win_proc_start(pid)
        if current == stamp or (current is None and _pid_alive(pid)):
            continue
        try:
            data = _read_manifest(host)
            if not data or data["install_id"] != install_id or not data["retry_at"]:
                return 1
            if (data["uninstall_state"] not in ("autostart_disabled", "service_removed")
                    or data["last_error_code"] != "sharing_violation"):
                return 1
        except (OSError, _UninstallError):
            return 1
        if not _uninstall_service(argparse.Namespace(host=host), self_uninstall=True, install_id=install_id, retry=True):
            return 0
    return 1


def _resume_uninstall(host, install_id=None):
    try:
        if install_id:
            # 等待安装或卸载释放锁，再核对当前代次。
            with _install_lock(host):
                data = _read_manifest(host)
        else:
            data = _read_manifest(host)
        if install_id and (not data or data["install_id"] != install_id):
            raise _UninstallError("install_mismatch")
        if not data or data["uninstall_state"] == "active":
            return False
        if data["uninstall_state"] != "completed":
            if not data.get("last_error_code") or 0 < data["retry_at"] <= time.time():
                _uninstall_service(argparse.Namespace(host=host), self_uninstall=True,
                                   install_id=data["install_id"], retry=bool(data["retry_at"]))
            else:
                _log("Agent 卸载待收尾，请运行 uninstall")
    except (OSError, _UninstallError) as exc:
        _log("Agent 安装身份不可用（%s）" % (str(exc) if isinstance(exc, _UninstallError) else "file_error"))
    return True


# 以下常驻专用定义在构建临时运行时时整体排除。
AGENT_UPDATE_PROTOCOL = 1
AGENT_SOURCE_MAX_BYTES = 1024 * 1024
_DRAIN_SECONDS = 120
_HEALTH_SECONDS = 20
_SYNC_SECONDS = 30
_PENDING_PHASES = ("publishing", "preparing", "draining", "probation")
_BACKOFF = (60, 300, 1800, 7200)


class _Deferred(Exception):
    """入口、发布版本或控制权发生变化，本次延期。"""


class _BadSource(Exception):
    """候选未通过独立自检或启动即退出。"""


def _valid_target(sha, size):
    return (isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha) is not None
            and type(size) is int and 0 < size <= AGENT_SOURCE_MAX_BYTES)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    handler_order = 100

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _check_target(http, base, sha, size):
    """仅向本机配置且实际完成心跳的 HTTPS 入口发送凭据。"""
    if base not in http.urls or not base.startswith("https://") or not _valid_target(sha, size):
        raise ValueError("无效更新目标")
    url = urllib.parse.urlsplit(base)
    if not url.hostname or url.username is not None or url.query or url.fragment:
        raise ValueError("更新入口无效")


def _source_request(http, base, sha, size, stream=None):
    _check_target(http, base, sha, size)
    headers = {"Accept": "application/octet-stream", "Accept-Encoding": "identity",
               "X-Labmon-Agent-Update": str(AGENT_UPDATE_PROTOCOL), "X-Labmon-Agent-SHA256": sha}
    for attempt in range(2):
        headers["Authorization"] = "Bearer " + http._token
        req = urllib.request.Request(base + "/api/agent/source", headers=headers,
                                     method="HEAD" if stream is None else "GET")
        try:
            with http._opener.open(req, timeout=10 if stream is None else 30) as response:
                return _verify_response(response, sha, size, stream)
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code in (409, 412):
                raise _Deferred from None
            if exc.code != 401 or attempt or not http._reload_token():
                raise


def _source_headers(response, sha, size):
    headers = response.headers
    if (response.status != 200 or headers.get("Content-Encoding", "identity").lower() != "identity"
            or "Transfer-Encoding" in headers or headers.get_all("Content-Length") != [str(size)]
            or headers.get_all("X-Labmon-Agent-SHA256") != [sha]):
        raise ValueError("源码响应头不匹配")


def _verify_response(response, sha, size, stream):
    _source_headers(response, sha, size)
    if stream is None:
        return
    digest = hashlib.sha256()
    remaining = size
    deadline = time.monotonic() + 30
    while remaining >= 0:
        if time.monotonic() > deadline:
            raise TimeoutError
        chunk = response.read(min(65536, remaining + 1))
        if not chunk:
            break
        remaining -= len(chunk)
        digest.update(chunk)
        stream.write(chunk)
    if remaining or digest.hexdigest() != sha:
        raise ValueError("下载源码长度或摘要不匹配")


_LOAD_CONTROLLER = """
import sys, types
module = types.ModuleType('_agent_control')
module.__file__ = sys.argv[1]
sys.modules[module.__name__] = module
def load(source):
    exec(compile(source, module.__file__, 'exec'), vars(module))
"""
_CLEANUP_HELPER = _LOAD_CONTROLLER + """
load(sys.stdin.buffer.read())
raise SystemExit(module._cleanup_after_exit(sys.argv[2], sys.argv[3], int(sys.argv[4]), int(sys.argv[5])))
"""
_CHECK_CONTROLLER = _LOAD_CONTROLLER + """
import os, py_compile, tempfile
with tempfile.TemporaryDirectory() as tmp:
    py_compile.compile(module.__file__, cfile=os.path.join(tmp, 'check.pyc'), doraise=True)
with open(module.__file__, 'rb') as f:
    load(f.read())
if module.AGENT_UPDATE_PROTOCOL != int(sys.argv[2]) or not all(map(callable, (
        module.LabmonAgent, module.main, module._run_agent_controller))):
    raise SystemExit(1)
print('{"ok":true}')
"""
_START_CONTROLLER = _LOAD_CONTROLLER + """
source = sys.stdin.buffer.read(int(sys.argv[2]))
load(source)
raise SystemExit(module._run_agent_controller(source))
"""


def _controller_command(program, *args):
    exe = _win_service_python(_is_in_dist_versions(__file__)) if os.name == "nt" else sys.executable
    return [_prefer_console_python(exe), "-I", "-B", "-c", program, *map(str, args)]


def _check_controller(path):
    result = subprocess.run(_controller_command(_CHECK_CONTROLLER, path, AGENT_UPDATE_PROTOCOL),
                            env=LabmonAgent._clean_child_env(), timeout=10, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **_no_window_kwargs())
    if result.returncode or result.stdout.strip() != b'{"ok":true}':
        raise _BadSource


def _package_source(name: str) -> str:
    if not __package__:
        return (Path(__file__).parent / name).read_bytes().decode("utf-8")
    import pkgutil
    data = pkgutil.get_data(__package__, name)
    if data is None:
        raise FileNotFoundError(name)
    return data.decode("utf-8")


def _inline_amd(src: str, read: Callable[[str], str]) -> str:
    # 分开写，避免组装后的脚本仍含注入点。
    marker = "_amd = None  " "# 单文件注入点"
    if marker not in src:
        return src  # 已提交的旧版探针自带全部依赖。
    parser = read("worker/amd.py")
    inline = "import types\n_amd = types.ModuleType('amd')\nexec(%r, vars(_amd))" % parser
    return src.replace(marker, inline, 1)


def _installed_source():
    # Windows 启动器直接执行包内脚本。独立下载的脚本已内联解析器，保留原字节。
    if __package__:
        src = _package_source("labmon_agent.py")
    else:
        path = Path(__file__)
        data = path.read_bytes()
        if _amd is not None or not (path.parent / "worker/amd.py").is_file():
            return data
        src = data.decode("utf-8")
    return _inline_amd(src, _package_source).encode("utf-8")


def _safe_path(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise PermissionError("更新路径不能经过链接")
    if os.name != "nt" and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
        raise PermissionError("更新路径权限不可信")


def _win_elevated():
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def _check_update_dir(path):
    # 普通用户配置目录无法证明仅管理员可写，高权限任务只用安装入口。
    if os.name == "nt" and _win_elevated():
        raise PermissionError("高权限任务暂停自动更新")
    home = Path.home()
    current = home
    _safe_path(home)
    for component in path.relative_to(home).parts:
        current = current / component
        _safe_path(current)
        current.mkdir(mode=0o700, exist_ok=True)


def _replace_source(tmp, dest, *, wait=time.sleep):
    _safe_path(dest)
    for delay in (0.2, 0.5, 1.0, 2.0, None):
        try:
            _atomic_replace(str(tmp), str(dest))
            break
        except OSError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (32, 33):
                raise
            wait(delay * random.uniform(1, 1.1))
    if os.name != "nt":
        with contextlib.suppress(OSError):
            fd = os.open(dest.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


@contextlib.contextmanager
def _staged(dest, write, *, private=False):
    _safe_path(dest.parent)
    fd, name = tempfile.mkstemp(prefix=".agent-", suffix=".tmp", dir=str(dest.parent))
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            if private:
                if sys.platform == "win32":
                    _secure_win_file(str(tmp))
                else:
                    tmp.chmod(0o600)
            write(stream)
            stream.flush()
            os.fsync(stream.fileno())
        yield tmp
    finally:
        tmp.unlink(missing_ok=True)


def _publish_bytes(dest, data, *, private=False):
    with _staged(dest, lambda stream: stream.write(data), private=private) as tmp:
        if tmp.read_bytes() != data:
            raise ValueError("暂存内容不一致")
        _replace_source(tmp, dest)


def _verified_bytes(path, sha):
    _safe_path(path)
    with path.open("rb") as stream:
        data = stream.read(AGENT_SOURCE_MAX_BYTES + 1)
    if not _valid_target(sha, len(data)) or hashlib.sha256(data).hexdigest() != sha:
        raise ValueError("控制源码摘要不一致")
    return data


def _valid_failure(sha, record):
    return (_valid_target(sha, 1) and isinstance(record, dict)
            and type(record.get("count")) is int and 1 <= record["count"] <= 5
            and isinstance(record.get("blocked"), bool)
            and isinstance(record.get("retry_at"), (float, int)) and 0 <= record["retry_at"] < 1e12
            and record.get("kind") in ("startup", "update", "interrupted"))


def _valid_failures(failures):
    return (isinstance(failures, dict) and len(failures) <= 8
            and all(_valid_failure(k, v) for k, v in failures.items()))


def _valid_switches(switches):
    return (isinstance(switches, list) and len(switches) <= 3
            and all(type(t) in (float, int) and 0 <= t < 1e12 for t in switches))


def _valid_ledger(state):
    fields = {"schema", "phase", "active_sha", "previous_sha", "target_sha", "transaction_id",
              "failures", "switches", "last_transition_at"}
    if not isinstance(state, dict) or state.keys() - fields or state.get("schema") != 1:
        return False
    if not _valid_target(state.get("active_sha"), 1):
        return False
    failures, switches = state.get("failures"), state.get("switches")
    if not _valid_failures(failures):
        return False
    if not _valid_switches(switches):
        return False
    phase = state.get("phase")
    if phase in _PENDING_PHASES:
        return state.get("previous_sha") == state["active_sha"] and _valid_target(state.get("target_sha"), 1)
    return phase in ("committed", "backoff", "blocked")


def _active_install(host, install_id):
    data = _read_manifest(host)
    if not data or data["install_id"] != install_id or data["uninstall_state"] != "active":
        raise _UninstallError("install_mismatch")
    return data


@contextlib.contextmanager
def _managed_write(host, install_id, *roles):
    # 先锁后验代次，覆盖实际发布与登记。旧控制进程不能在重装或卸载后重建更新账本。
    if not install_id:
        yield
        return
    with _install_lock(host, nonblocking=True):
        data = _active_install(host, install_id)
        paths = _owned_paths(host)
        for role in roles:
            _checked_file(paths[role])
        yield
        for role in roles:
            _record_file(data, role, paths[role], False)
        _save_manifest(data)


class _UpdateStore:
    """仅启动器持有。active_sha 始终指向最后一次确认的健康版本。"""

    def __init__(self, host):
        host = _validate_host_id(host)
        self.host = host
        self.cancelled = False
        self.install_id = None
        self.path = Path.home() / ".local/share/labmon/agent" / host / "labmon_agent.py"
        self.backup = self.path.with_suffix(".py.bak")
        self.ledger = Path(_agent_state_dir()) / ("agent-%s.update.json" % host)
        self.state = {}
        self.origin = time.time() - time.monotonic()

    def now(self):
        return self.origin + time.monotonic()

    @contextlib.contextmanager
    def _write(self, role):
        # 管道线程收到删除时先取消写入，再等安装锁。已在途的一次原子替换可安全收尾。
        with _managed_write(self.host, self.install_id, role):
            if self.cancelled:
                raise _Deferred
            yield

    def save(self, phase, **fields):
        state = dict(self.state, phase=phase, last_transition_at=self.now(), **fields)
        with self._write("update"):
            _publish_bytes(self.ledger, json.dumps(state, allow_nan=False).encode())
        self.state = state

    def recover(self, installed):
        _check_update_dir(self.ledger.parent)
        _check_update_dir(self.path.parent)
        for path in (self.ledger, self.path, self.backup):
            _safe_path(path)
        if not self.ledger.exists():
            with self._write("source"):
                _publish_bytes(self.path, installed)
            self.save("committed", schema=1, active_sha=hashlib.sha256(installed).hexdigest(),
                      failures={}, switches=[])
        else:
            self.state = json.loads(self.ledger.read_bytes())
            if not _valid_ledger(self.state):
                raise ValueError("更新账本损坏")
            self._bound_clock()
            if self.state["phase"] in _PENDING_PHASES:
                self.rollback("interrupted")
        return _verified_bytes(self.path, self.state["active_sha"])

    def _bound_clock(self):
        now = self.now()
        self.state["switches"] = [min(t, now) for t in self.state["switches"]]
        for record in self.state["failures"].values():
            record["retry_at"] = min(record["retry_at"], now + _BACKOFF[min(record["count"]-1, 3)] * 1.2)

    def recent(self):
        return [t for t in self.state["switches"] if t > self.now() - 1800]

    def allowed(self, sha):
        failure = self.state["failures"].get(sha, {})
        return (sha != self.state["active_sha"] and len(self.recent()) < 3
                and not failure.get("blocked") and self.now() >= failure.get("retry_at", 0))

    def fail(self, sha, kind):
        failures = self.state["failures"].copy()
        count = failures.pop(sha, {}).get("count", 0) + 1
        blocked = count >= (3 if kind == "startup" else 5)
        delay = 0 if blocked else _BACKOFF[count - 1] * random.uniform(1, 1.2)
        failures[sha] = dict(count=count, blocked=blocked, retry_at=self.now() + delay, kind=kind)
        if len(failures) > 8:
            del failures[next(iter(failures))]
        self.save("blocked" if blocked else "backoff", failures=failures, target_sha=sha)

    def publish(self, tmp, sha, size, tx):
        data = _verified_bytes(tmp, sha)
        if len(data) != size:
            raise ValueError("源码长度不一致")
        old = self.state["active_sha"]
        with self._write("backup"):
            _publish_bytes(self.backup, _verified_bytes(self.path, old))
            _verified_bytes(self.backup, old)
        self.save("publishing", previous_sha=old, target_sha=sha, transaction_id=tx)
        with self._write("source"):
            _replace_source(tmp, self.path)
            if _verified_bytes(self.path, sha) != data:
                raise ValueError("发布后源码不一致")
        self.save("preparing")
        return data

    def rollback(self, kind):
        if self.state["phase"] in _PENDING_PHASES:
            previous = self.state["active_sha"]
            backup = _verified_bytes(self.backup, previous)
            with self._write("source"):
                _publish_bytes(self.path, backup)
                _verified_bytes(self.path, previous)
        if kind:
            self.fail(self.state["target_sha"], kind)
        else:
            self.save("committed")

    def commit(self):
        sha = self.state["target_sha"]
        _verified_bytes(self.path, sha)
        failures = self.state["failures"].copy()
        failures.pop(sha, None)
        self.save("committed", active_sha=sha, failures=failures)


def _sync_delay(agent, backoff):
    try:
        ok, code = agent.sync_once()
    except Exception as exc:
        _log("同步异常：%s，%.1f 秒后重试" % (exc, backoff))
        ok, code = False, 0
    if ok:
        return agent.interval, 2.0, True
    if code == 401:
        _log("同步认证失败（401），请核对令牌轮换、吊销或删机回执过期，60 秒后重试")
        return 60.0, backoff, False
    jitter = random.uniform(0.0, min(2.0, backoff * 0.25))
    return backoff + jitter, min(30.0, backoff * 2.0), False


def _send_message(stream, identity, event, **fields):
    payload = dict(fields, event=event, identity=identity)
    stream.write(json.dumps(payload).encode("ascii") + b"\n")
    stream.flush()


class _ResidentAgent(LabmonAgent):
    """仅常驻控制进程参与交接。管道线程只变更意图，同步线程负责确认安全点。"""

    def __init__(self, config, identity, enabled, output, install_id=None):
        self._redirect_handler = _NoRedirect()
        super().__init__(**config)
        self.identity = identity
        self.enabled = enabled
        self.output = output
        self.control = threading.Lock()
        self.ownership = contextlib.ExitStack()
        self._poll_stop = threading.Event()
        self.poll_done = threading.Event()
        self.poll_thread = None
        self.sync_thread = None
        self.drain = None
        self.paused = True
        self.synced = False
        self.offer = None
        self.normal = False
        self.cursors = {}
        self.read_ids = {}
        self._deleted_sent = False
        self.binding = _load_binding(_active_install(self.host_id, install_id)) if install_id else None
        if self.binding:
            _RevocationTransport(self.http, self.binding, self._deleted)

    def _deleted(self, receipt, nonce):
        with self.control:
            if self._deleted_sent:
                return
            self._deleted_sent = True
            self.stop()
            self._poll_stop.set()
            _send_message(self.output, self.identity, "HOST_DELETED", receipt=receipt, nonce=nonce)

    def _extra_sync_fields(self, **kwargs):
        if self.binding and self.http._token == self.binding.token:
            return dict(revocation_protocol=1, host_gen=self.binding.identity["host_gen"],
                        install_id=self.binding.identity["install_id"])
        return {}

    def _send_sync(self, base_body, status, probe, degraded):
        result = super()._send_sync(base_body, status, probe, degraded)
        # 401 热重载后的重试沿用旧请求体。新令牌未绑定时立即改用普通心跳。
        if (result[0] == 401 and self.binding and "install_id" in base_body
                and self.http._token != self.binding.token):
            plain = {k: v for k, v in base_body.items() if k not in ("revocation_protocol", "host_gen", "install_id")}
            return super()._send_sync(plain, status, probe, degraded)
        return result

    def _handle_and_ack(self, cmd):
        if not self._stop.is_set():
            super()._handle_and_ack(cmd)

    def _collect_meta(self, data_root=None, *, status=None):
        meta = super()._collect_meta(data_root, status=status)
        meta.update(agent_sha=self.identity[1], agent_update_protocol=AGENT_UPDATE_PROTOCOL,
                    agent_update_enabled=self.enabled)
        return meta

    def _apply_sync_response(self, resp, degraded):
        # 后续包请求或 ACK 也会改 last_base，必须在应用响应前取值。
        base = self.http.last_base()
        changed = super()._apply_sync_response(resp, degraded)
        self.normal = not degraded and not changed
        self.offer = None
        sha, size = resp.get("agent_sha"), resp.get("agent_size")
        protocol = resp.get("agent_update_protocol")
        if (self.enabled and type(protocol) is int and protocol == AGENT_UPDATE_PROTOCOL
                and _valid_target(sha, size) and base and base.startswith("https://")):
            self.offer = [base, sha, size]
        return changed

    def _read_tail_jsonl(self, path, offset_attr, *args, **kwargs):
        name = os.path.basename(path).split(".")[0]
        self.read_ids[name] = self._completion_cursor(name, 0)
        before = self._completion_cursor(name, getattr(self, offset_attr))
        if self.cursors.get(name) != before or before is None:
            setattr(self, offset_attr, 0)
        return super()._read_tail_jsonl(path, offset_attr, *args, **kwargs)

    def _snapshot(self):
        return dict(worker_home=self.worker_home, data_root=self.data_root,
                    cursors=self.cursors, batch=self._batch_bytes, first=self._first_sync)

    def _restore(self, state):
        self._apply_host_cfg({k: state[k] for k in ("worker_home", "data_root")})
        self._clear_sync_ack()
        self._bundle_sha = self._read_bundle_sha()
        self._first_sync = state["first"]
        self._put_sig = self._poll_seen_put_sig = ""
        self._batch_bytes = state["batch"]
        self.cursors = state["cursors"]
        for key, attr in (("events", "_ev_offset"), ("usage", "_usage_offset")):
            saved = self.cursors.get(key)
            valid = saved and saved == self._completion_cursor(key, saved[2])
            setattr(self, attr, saved[2] if valid else 0)

    def _poll_until_drained(self):
        try:
            self._poll_loop()
        finally:
            self.poll_done.set()
            self._wake_sync.set()

    def _start_poll(self):
        self._poll_stop.clear()
        self.poll_done.clear()
        self.poll_thread = threading.Thread(target=self._poll_until_drained, name="agent-poll")
        self.poll_thread.start()

    def _activate(self, state):
        if self.paused:
            # 启动器意外退出后，旧进程仍可能在完成命令。直到旧进程排空才允许新实例接单。
            path = os.path.join(_agent_state_dir(), "agent-%s.control.lock" % self.host_id)
            self.ownership.enter_context(_FileLock(path))
            if state:
                self._restore(state)
            if self.synced:
                self._start_poll()
        self.paused = False
        self.drain = None
        if self.sync_thread is None:
            self.sync_thread = threading.Thread(target=self._loop, name="agent-sync")
            self.sync_thread.start()

    def command(self, msg):
        with self.control:
            if self._stop.is_set():
                return
            event = msg["event"]
            if event == "DRAIN":
                self.drain = msg["identity"]
                self._poll_stop.set()
            elif event == "ACTIVATE":
                self._activate(msg.get("state"))
            elif event == "HEALTH":
                if self.synced and self.sync_thread.is_alive() and self.poll_thread and self.poll_thread.is_alive():
                    _send_message(self.output, self.identity, "HEALTHY")
                return
            self._wake_sync.set()

    def _can_sync(self):
        if self.paused:
            return False
        polling = self.poll_thread and not self.poll_done.is_set()
        if self.drain and not polling:
            self.paused = True
            self.ownership.close()
            _send_message(self.output, self.drain, "QUIESCED", state=self._snapshot())
            return False
        if self.synced and not polling and not self.drain:
            self._start_poll()
        return True

    def _after_sync(self):
        for name, offset in (("events", self._ev_offset), ("usage", self._usage_offset)):
            if name in self.read_ids:
                same_file = self.read_ids.pop(name) == self._completion_cursor(name, 0)
                self.cursors[name] = self._completion_cursor(name, offset) if same_file else None
        if self.normal and not self.synced and not self._stop.is_set():
            self.synced = True
            if not self.drain:
                self._start_poll()
            _send_message(self.output, self.identity, "ACTIVE", offer=self.offer)
        _send_message(self.output, self.identity, "SYNC", offer=self.offer, state=self._snapshot())

    def _loop(self):
        backoff = 2.0
        while True:
            with self.control:
                if self._stop.is_set():
                    return
                self._wake_sync.clear()
                active = self._can_sync()
            if not active:
                self._wake_sync.wait()
                continue
            delay, backoff, ok = _sync_delay(self, backoff)
            with self.control:
                if self._stop.is_set():
                    return
                if ok:
                    with contextlib.suppress(BrokenPipeError):
                        self._after_sync()
                if self.drain and not (self.poll_thread and self.poll_thread.is_alive()):
                    delay = 0
            self._wake_sync.wait(delay)

    def close(self):
        with self.control:
            self.stop()
            self._poll_stop.set()
        for thread in (self.sync_thread, self.poll_thread):
            if thread:
                thread.join()
        self.ownership.close()


def _run_agent_controller(source):
    """预启动期间仅复核发布入口，管道 EOF 与 RETIRE 都停止接单并等待在途请求。"""
    reader, writer = sys.stdin.buffer, sys.stdout.buffer
    msg = json.loads(reader.readline())
    identity = msg["identity"]
    if identity[1] != hashlib.sha256(source).hexdigest():
        return 1
    if msg.get("log_file"):
        _configure_log_file(msg["log_file"])
    agent = _ResidentAgent(msg["config"], identity, msg["enabled"], writer, msg.get("install_id"))
    try:
        if msg.get("base"):
            _source_request(agent.http, msg["base"], identity[1], len(source))
        _send_message(writer, identity, "READY", revocation_protocol=1)
        for line in reader:
            cmd = json.loads(line)
            if cmd["event"] == "RETIRE":
                break
            agent.command(cmd)
    except _Deferred:
        _send_message(writer, identity, "DEFER")
    except (OSError, ValueError, http.client.HTTPException):
        with contextlib.suppress(OSError):
            _send_message(writer, identity, "ERROR")
    finally:
        agent.close()
    return 0


class _ControllerProcess:
    """每个控制进程一对匿名管道。仅回收持有句柄的直接子进程。"""

    def __init__(self, source, path, tx, config, enabled, base=None, *, install_id=None, on_deleted=None):
        self.on_deleted = on_deleted
        self.identity = [tx, hashlib.sha256(source).hexdigest()]
        self.events = queue.Queue()
        self.offer = None
        self.state = None
        self.active = False
        self.proc = subprocess.Popen(
            _controller_command(_START_CONTROLLER, path, len(source)), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, env=LabmonAgent._clean_child_env(), close_fds=True,
            start_new_session=os.name != "nt", **_no_window_kwargs())
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.proc.stdin.write(source)
            self.send("INIT", config=config, enabled=enabled, base=base, log_file=_LOG_FILE, install_id=install_id)
        except BaseException:
            self.close()
            raise

    def _read(self):
        try:
            for line in self.proc.stdout:
                msg = json.loads(line)
                # 删除不进入普通事件队列，交接等待、回滚及关闭管道期间都直接通知启动器。
                if msg["event"] == "HOST_DELETED":
                    if self.on_deleted and msg["identity"] == self.identity:
                        self.on_deleted(msg.get("receipt"), msg.get("nonce"))
                elif msg["event"] == "SYNC" and msg["identity"] == self.identity:
                    self.state = msg["state"]
                    self.offer = msg["offer"]
                else:
                    self.events.put(msg)
        finally:
            self.events.put(dict(event="EOF", identity=self.identity))

    def send(self, event, identity=None, **fields):
        if event == "ACTIVATE":
            self.active = True
        _send_message(self.proc.stdin, identity or self.identity, event, **fields)

    def _check_event(self, event):
        if event == "DEFER":
            raise _Deferred
        if event == "ERROR":
            raise OSError("候选复核失败")
        if event == "EOF" or self.proc.poll() is not None:
            raise _BadSource

    def expect(self, event, timeout, stopping, identity=None):
        deadline = time.monotonic() + timeout
        while not stopping():
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(event)
            try:
                msg = self.events.get(timeout=min(0.25, left))
            except queue.Empty:
                continue
            self._check_event(msg["event"])
            if msg["identity"] == (identity or self.identity) and msg["event"] == event:
                return msg
        raise _Deferred

    def close(self):
        with contextlib.suppress(OSError, ValueError):
            self.send("RETIRE")
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=None if self.active else 2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join()
        self.proc.stdout.close()


@contextlib.contextmanager
def _instance(host, worker_home, install_id=None):
    host = _validate_host_id(host)
    Path(_agent_state_dir()).mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.path.join(_agent_state_dir(), "agent-%s.lock" % host)
    roles = ("pid", "lock") if install_id and not _checked_file(Path(lock)) else ("pid",)
    with _FileLock(lock, nonblocking=True):
        pid, started = os.getpid(), time.time()
        pid_file, stop_file = _pid_file_path(host), _stop_file_path(host)
        info = dict(pid=pid, host=host, t=started)
        if os.name == "nt" or sys.platform == "win32":
            stamp = _win_proc_start(pid, worker_home)
            if stamp is not None:
                info["proc_start"] = stamp
        with _managed_write(host, install_id, *roles):
            _write_atomic(pid_file, json.dumps(info))
            pid_identity = os.lstat(pid_file)
        try:
            yield stop_file, pid, started
        finally:
            with contextlib.suppress(OSError):
                if os.path.samestat(pid_identity, os.lstat(pid_file)) and _read_pid_file(pid_file) == pid:
                    os.unlink(pid_file)
            with contextlib.suppress(OSError, _UninstallError):
                if _checked_file(Path(stop_file)) and _read_pid_file(stop_file) == pid:
                    os.unlink(stop_file)


def _update_enabled():
    value = os.environ.get("LABMON_AGENT_AUTO_UPDATE", "1").strip().lower()
    if value not in ("0", "false", "off", "1", "true", "on"):
        _log("自动更新配置无效，本次暂停更新")
    return value in ("1", "true", "on")


class _AgentSupervisor:
    """稳定启动器持有实例锁和健康版本，控制进程独占业务请求。"""

    def __init__(self, config):
        self.config = config
        self.host = _validate_host_id(config["host_id"])
        self.worker_home = config.get("worker_home") or os.path.join(_expand(config.get("data_root", DEFAULT_DATA_ROOT)), "labmon")
        self.store = _UpdateStore(self.host)
        self.install_id = None
        self.uninstalling = False
        self.self_uninstall = False
        self.binding = None
        self.manifest_version = None
        self.enabled = _update_enabled()
        self.stop = threading.Event()
        keys = ("urls", "token", "ca_path", "token_file", "tls_server_name")
        self.http = _HttpClient(redirect_handler=_NoRedirect(), **{key: config.get(key) for key in keys})
        self.current = None
        self.pending = None
        self.defer_until = 0.0
        self.guard_start = time.monotonic()
        self.guard = [None]

    def _deleted(self, receipt, nonce):
        # 只信本次安装的回执，不能把另一控制进程或重装前的事件当成当前删除。
        if not self.binding or not self.binding.verify(410, receipt, nonce):
            return
        self.uninstalling = self.store.cancelled = True
        self.pending = None
        self.stop.set()
        try:
            self._begin_uninstall(receipt["deletion_id"])
        except (OSError, _UninstallError):
            _log("安装已变更或卸载进度无法保存，停止控制")

    def _begin_uninstall(self, deletion_id=None):
        """只接受本机已绑定的安装。由 run 在控制进程、PID 和实例锁释放后收尾。"""
        with _install_lock(self.host):
            data = _active_install(self.host, self.install_id)
            if deletion_id:
                binding = _load_binding(data)
                if not binding or binding.identity != self.binding.identity or binding.key != self.binding.key:
                    raise _UninstallError("install_mismatch")
                data["deletion_id"] = deletion_id
            _save_manifest(data, uninstall_state="uninstalling")
        self.uninstalling = self.self_uninstall = True
        self.stop.set()

    def _stopping(self):
        if self.install_id and not self.uninstalling:
            try:
                info = _manifest_path(self.host).lstat()
                version = info.st_ino, info.st_mtime_ns, info.st_size
                if version != self.manifest_version:
                    _active_install(self.host, self.install_id)
                    self.manifest_version = version
            except (OSError, _UninstallError):
                self.uninstalling = True
                self.stop.set()
        if self.stop.is_set():
            return True
        if (_stop_file_matches(*self.owner)
                or _poll_parent_guard(self.guard, self.worker_home, self.guard_start)):
            self.stop.set()
        return self.stop.is_set()

    def _start(self):
        installed = _installed_source()
        self.path = self.store.path
        try:
            self.source = self.store.recover(installed)
        except Exception:
            self.enabled = False
            self.path = Path(__file__)
            self.source = installed
            _log("控制目录或更新账本不可用，使用安装入口，本次暂停更新")
        try:
            self._launch()
        except _BadSource:
            if not self.binding or self.source == installed:
                raise
            # 重装可能接续未实现撤销协议的旧控制副本。
            self.source, self.path, self.enabled = installed, Path(__file__), False
            self._launch()

    def _controller(self, source, tx, base=None):
        if self.install_id and self._stopping():
            raise _Deferred
        return _ControllerProcess(source, self.path, tx, self.config, self.enabled, base,
                                  install_id=self.install_id if self.binding else None, on_deleted=self._deleted)

    def _ready(self, proc):
        ready = proc.expect("READY", 10, self._stopping)
        if self.binding and ready.get("revocation_protocol") != 1:
            raise _BadSource
        if self._stopping():
            raise _Deferred

    def _launch(self, state=None):
        proc = self._controller(self.source, os.urandom(16).hex())
        try:
            self._ready(proc)
            proc.send("ACTIVATE", state=state)
        except BaseException:
            proc.close()
            raise
        self.current = proc

    def _prepare(self, offer, tx):
        base, sha, size = offer
        with _staged(self.path, lambda stream: _source_request(self.http, base, sha, size, stream)) as tmp:
            _verified_bytes(tmp, sha)
            _check_controller(tmp)
            if self._stopping() or self.current.offer != offer:
                raise _Deferred
            _source_request(self.http, base, sha, size)
            return self.store.publish(tmp, sha, size, tx)

    def _handoff(self, candidate, offer):
        self._ready(candidate)
        if self.current.offer != offer or self._stopping():
            raise _Deferred
        self.store.save("draining")
        state = self._drain(candidate.identity, offer)
        self.store.save("probation", switches=self.store.recent() + [self.store.now()])
        start = time.monotonic()
        if self._stopping():
            raise _Deferred
        candidate.send("ACTIVATE", state=state)
        active = candidate.expect("ACTIVE", _SYNC_SECONDS, self._stopping)
        if active.get("offer") != offer:
            raise _Deferred
        self._health(candidate, start)
        if self._stopping():
            raise _Deferred
        _source_request(self.http, *offer)
        if candidate.proc.poll() is not None:
            raise _BadSource
        if candidate.offer != offer or self._stopping():
            raise _Deferred
        self.store.commit()

    def _drain(self, identity, offer):
        if self._stopping():
            raise _Deferred
        self.current.send("DRAIN", identity)
        try:
            paused = self.current.expect("QUIESCED", _DRAIN_SECONDS, self._stopping, identity)
        except TimeoutError:
            raise _Deferred from None
        if self.current.offer != offer or self._stopping():
            raise _Deferred
        _source_request(self.http, *offer)
        if self._stopping():
            raise _Deferred
        return paused["state"]

    def _health(self, candidate, start, *, clock=time.monotonic):
        deadline = start + _HEALTH_SECONDS
        while clock() < deadline:
            if candidate.proc.poll() is not None:
                raise _BadSource
            if self._stopping():
                raise _Deferred
            self.stop.wait(min(0.25, max(0, deadline - clock())))
        candidate.send("HEALTH")
        candidate.expect("HEALTHY", 5, self._stopping)

    def _restore(self, candidate, sha, kind):
        state = None
        if candidate:
            candidate.close()
            state = candidate.state
        phase = self.store.state["phase"]
        if self._stopping():
            if self.uninstalling:
                return
            kind = None
        try:
            if phase in _PENDING_PHASES:
                self.store.rollback(kind)
            elif kind:
                self.store.fail(sha, kind)
        except Exception:
            if self.uninstalling:
                return
            self.enabled = False
            _log("更新状态无法恢复，保留原控制进程，本次暂停更新")
        if not self._stopping():
            self._resume(phase, state)
            self.defer_until = time.monotonic() + 60 if kind is None else 0

    def _resume(self, phase, state):
        if self._stopping():
            return
        if self.current.proc.poll() is not None:
            self.current.close()
            self._launch(state or self.current.state)
        elif phase in ("draining", "probation"):
            self.current.send("ACTIVATE", state=state)

    def _update(self, offer):
        base, sha, _ = offer
        tx = os.urandom(16).hex()
        candidate = None
        try:
            source = self._prepare(offer, tx)
            candidate = self._controller(source, tx, base)
            self._handoff(candidate, offer)
        except Exception as exc:
            kind = None if isinstance(exc, _Deferred) else "startup" if isinstance(exc, _BadSource) else "update"
            if kind:
                _log("Agent 更新未完成，保留原版本（%s）" % self.store.state["phase"])
            self._restore(candidate, sha, kind)
            return
        old, self.current, self.source = self.current, candidate, source
        old.close()
        _log("Agent 控制进程已更新")

    def _tick(self):
        if self.stop.is_set():
            return
        offer = self.current.offer
        if not self.enabled or not offer or not self.store.allowed(offer[1]):
            self.pending = None
            return
        now = time.monotonic()
        if self.pending != offer:
            self.pending = offer
            self.due = now + random.uniform(0, 60)
        if now >= max(self.due, self.defer_until):
            self.pending = None
            self._update(offer)

    def _probe_deletion(self, data):
        self.binding = _load_binding(data)
        if not self.binding or self.binding.token != self.http._token:
            self.binding = None
            return
        _RevocationTransport(self.http, self.binding, self._deleted)
        try:
            self.http.request("GET", "/api/agent/poll?revocation_probe=1&timeout=0", timeout=3)
        except (OSError, ValueError, http.client.HTTPException):
            _log("启动撤销检查未连通，继续按常规同步重试")

    def run(self):
        if _resume_uninstall(self.host, self.install_id):
            return AGENT_UNINSTALLED_EXIT_CODE
        data = _read_manifest(self.host)
        if data:
            self.install_id = self.store.install_id = data["install_id"]
        result = 0
        with _instance(self.host, self.worker_home, self.install_id) as self.owner:
            try:
                self._probe_deletion(data)
                if not self._stopping():
                    self._start()
                while not self._stopping():
                    if self.current.proc.poll() is not None:
                        result = 1
                        break
                    self._tick()
                    self.stop.wait(0.5)
            except _Deferred:
                if not self._stopping():
                    raise
            finally:
                if self.current:
                    self.current.close()
        if self.self_uninstall:
            _uninstall_service(argparse.Namespace(host=self.host), self_uninstall=True, install_id=self.install_id)
        return AGENT_UNINSTALLED_EXIT_CODE if self.uninstalling else result


def _register_resident(sub):
    for name, desc in (("run", "前台或守护模式运行 Agent"), ("install", "安装为本机常驻服务（macOS launchd / Linux systemd / Windows Task Scheduler）")):
        p = sub.add_parser(name, help=desc)
        p.add_argument("--url", "--server", dest="url", required=True, help="看板根地址（多个地址用逗号分隔，主备自动切换）")
        p.add_argument("--host", required=True, help="在看板注册的 host_id")
        p.add_argument("--token", help="主机 Agent 令牌（推荐改用环境变量 LABMON_AGENT_TOKEN 或 --token-file）")
        p.add_argument("--token-file", help="存放主机 Agent 令牌的 600 权限文件")
        p.add_argument("--ca", help="自定义服务端 CA 证书 PEM 路径")
        p.add_argument(
            "--tls-server-name",
            default=os.environ.get("LABMON_TLS_SERVER_NAME") or None,
            help="HTTPS 握手与证书 SAN 校验使用的目标主机名或 IP（缺省读 LABMON_TLS_SERVER_NAME）",
        )
        p.add_argument("--data-root", default=os.environ.get("LABMON_DATA_ROOT") or DEFAULT_DATA_ROOT, help="独立主机工作根目录")
        p.add_argument("--worker-home", default=os.environ.get("LABMON_HOME") or None, help="worker 目录（缺省 <data-root>/labmon）")
        p.add_argument("--python", help="启动 worker 与探针使用的 Python 路径")
        p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="状态同步间隔秒数（缺省 15）")
        p.add_argument("--log-file", default=None, help="可选日志落盘文件路径（超 5 MiB 自动单份轮转，Windows 无窗模式自动启用）")
        if name == "run":
            p.add_argument("--install-id", help=argparse.SUPPRESS)
            p.add_argument("--once", action="store_true", help="仅同步一次并退出（用于连通测试）")
        elif name == "install":
            p.add_argument("--host-gen", help="可信安装通道核验的主机代次")
            p.add_argument("--install-id", help="可信安装通道新登记的安装编号")
            p.add_argument("--revocation-key-file", help="可信安装通道交付的独立卸载认证密钥文件")
            p.add_argument("--at-startup", action="store_true", help="仅 Windows：注册当前用户 S4U 开机自启任务（无人登录也可自启，需以管理员身份运行）")

    status = sub.add_parser("status", help="查询本机 Agent 服务状态")
    status.add_argument("--host", required=True, help="host_id")
    p_un = sub.add_parser("uninstall", help="卸载本机常驻 Agent 服务并清理令牌文件")
    p_un.add_argument("--host", required=True, help="host_id")


def main(argv: Optional[List[str]] = None, *, ephemeral_cls=EphemeralAgent) -> int:
    ap = argparse.ArgumentParser(
        prog="labmon_agent",
        description="labmon 出站 HTTPS Agent 客户端（免入站 SSH）",
        allow_abbrev=False,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    _register_resident(sub)
    p_eph = sub.add_parser(
        "ephemeral",
        help="在 Colab 等临时实例以临时出站 Agent 模式运行统一 labmon/worker/",
        allow_abbrev=False,
    )
    build_ephemeral_parser(p_eph)

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # 兼容 Windows 计划任务脚本（tools/win/install-worker-task.ps1）省略 run 子命令直接传 --host/--server 的写法
    if raw_argv and raw_argv[0] not in ("run", "install", "uninstall", "status", "ephemeral", "-h", "--help"):
        raw_argv = ["run"] + raw_argv
    args = ap.parse_args(raw_argv)
    if args.cmd == "install":
        return _install_service(args)
    if args.cmd == "status":
        return _service_status(args.host)
    if args.cmd == "uninstall":
        return _uninstall_service(args)
    if args.cmd == "ephemeral":
        raw_url = (args.url or os.environ.get("LABMON_URL") or "").strip()
        if not raw_url:
            ap.error("缺少看板地址：请传 --url 或设置 LABMON_URL")
        urls = [u.strip() for u in raw_url.split(",") if u.strip()]
        ag_tok = (args.agent_token or os.environ.get("LABMON_AGENT_TOKEN") or "").strip() or None
        proj_tok = (args.token or os.environ.get("LABMON_TOKEN") or "").strip()
        if not ag_tok and not proj_tok:
            ap.error("缺少令牌：请传 --token / 设置 LABMON_TOKEN（或预颁发 --agent-token）")
        os.environ.pop("LABMON_AGENT_TOKEN", None)
        os.environ.pop("LABMON_TOKEN", None)
        eph_agent = ephemeral_cls(
            urls=urls,
            project=args.project,
            host_id=args.host_id,
            token=proj_tok,
            agent_token=ag_tok,
            instance_id=args.instance_id,
            label=args.label,
            ca_path=args.ca or os.environ.get("LABMON_CA") or None,
            worker_dir=args.worker_dir,
            worker_home=args.worker_home,
            python_bin=args.python,
            interval=args.interval,
            ttl_s=args.ttl,
            started_at=args.started_at,
            accel=args.accel,
            cu_rate=args.cu_rate,
            drive_root=args.drive_root,
            artifact_dir=args.artifact_dir,
            ckpt_dir=args.ckpt_dir,
            sync_wait=args.sync_wait,
            jobs_file=args.jobs,
            root_dir=args.root,
            par=args.par,
            unassign=bool(args.unassign),
            unassign_delay=args.unassign_delay,
            fail_grace=args.fail_grace,
            keep_vm=bool(args.keep_vm),
            handover_grace=args.handover_grace,
            grace_s=args.grace,
            worker_tick_s=args.worker_tick,
            tls_server_name=args.tls_server_name,
            colab_pool=args.colab_pool,
            high_mem=True if args.high_mem else None,
            idle_release_s=float(args.idle_release_s or 0.0),
            lease_id=args.lease_id,
            attempt_id=args.attempt_id,
            lease_gen=int(args.lease_gen or 0),
            work_dir=args.work_dir,
            out_dir=args.out_dir,
            lease_dir=args.lease_dir,
            require_drive_sync=bool(args.require_drive_sync),
            task_deadline_s=float(args.task_deadline_s or 0.0),
            release_confirm_s=float(args.release_confirm_s or DEFAULT_RELEASE_CONFIRM_S),
            is_cpu_only=True if args.is_cpu_only else None,
        )

        def _on_eph_sig(_signum, _frame):
            eph_agent.stop()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _on_eph_sig)
            except (ValueError, OSError):
                pass
        return eph_agent.run_ephemeral()

    prev_log_file, prev_log_max = _LOG_FILE, _LOG_MAX_BYTES
    if args.log_file:
        _configure_log_file(args.log_file)
    try:
        args.host = _validate_host_id(args.host)
        if _resume_uninstall(args.host, args.install_id):
            return AGENT_UNINSTALLED_EXIT_CODE
        tok = _resolve_token(args.token, args.token_file, args.host)
        # 解析令牌后立即从本进程环境抹除，确保后续任何 worker/探针/实验子进程都不可能继承凭据
        os.environ.pop("LABMON_AGENT_TOKEN", None)
        tok_file = args.token_file or (_token_file_path(args.host) if os.path.isfile(_token_file_path(args.host)) else None)
        urls = [u.strip() for u in args.url.split(",") if u.strip()]
        config = dict(
            urls=urls, host_id=args.host, token=tok,
            ca_path=args.ca,
            data_root=args.data_root,
            worker_home=args.worker_home,
            python_bin=args.python,
            interval=args.interval,
            token_file=tok_file,
            tls_server_name=args.tls_server_name,
        )
        if args.once:
            ok, code = LabmonAgent(**config).sync_once()
            return 0 if ok else (2 if code == 401 else 1)

        supervisor = _AgentSupervisor(config)
        supervisor.install_id = args.install_id

        def _on_sig(_signum, _frame):
            supervisor.stop.set()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _on_sig)
            except (ValueError, OSError):
                pass
        return supervisor.run()
    except Exception as exc:
        if args.log_file:
            _log("运行异常退出：%s" % exc)
        raise
    finally:
        if args.log_file:
            _configure_log_file(prev_log_file, prev_log_max)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.devnull
    raise SystemExit(main())
