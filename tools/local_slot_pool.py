"""同一用户的本机测试共享 CPU 槽位和独立的 Node 排他锁。"""
from __future__ import annotations

import atexit
import os
import re
import tempfile
import threading
import time
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None

_sleep = time.sleep
_OFF = {"0", "false", "off", "no"}
_CPU = "LABMON_TEST_SLOT_HELD"
_NODE = "LABMON_HEAVY_NODE_HELD"
_DIR = "LABMON_TEST_SLOT_POOL_DIR"


class _SlotClock:
    """用例线程与它的超时计时器共读，排队期间停表。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._paused = 0.0
        self._waiting = None

    def now(self):
        with self._lock:
            return (self._waiting if self._waiting is not None else time.monotonic()) - self._paused

    @contextmanager
    def pause(self):
        with self._lock:
            self._waiting = time.monotonic()
        try:
            yield
        finally:
            with self._lock:
                self._paused += time.monotonic() - self._waiting
                self._waiting = None


_local = threading.local()


def slot_clock():
    if not hasattr(_local, "clock"):
        _local.clock = _SlotClock()
    return _local.clock


def _enabled(env):
    return (fcntl is not None and os.name == "posix"
            and env.get("LABMON_TEST_SLOT_POOL", "").strip().lower() not in _OFF
            and all(env.get(k, "").strip().lower() in _OFF | {""} for k in ("CI", "GITHUB_ACTIONS")))


def _positive(value: str, default: int) -> int:
    try:
        n = int(value)
    except ValueError:
        return default
    return n if n > 0 else default


def _directory() -> Path:
    if raw := os.environ.get(_DIR):
        return Path(raw).absolute()
    suffix = f"-{os.getuid()}" if hasattr(os, "getuid") else ""
    return Path(tempfile.gettempdir()) / f"labmon-test-slot-pool{suffix}"


@dataclass
class _Lease:
    fd: int | None
    refs: int = 1
    borrow: threading.RLock = field(default_factory=threading.RLock)


_guard = threading.RLock()
_pid = os.getpid()
_held: dict[tuple, _Lease] = {}
_pinned: set[Path] = set()
_lowered = False


def _after_fork() -> None:
    # 只关闭副本，显式 LOCK_UN 会连父进程的锁一起解除。
    global _guard, _pid
    _local.clock = _SlotClock()
    _guard = threading.RLock()
    _pid = os.getpid()
    for lease in _held.values():
        if lease.fd is not None:
            os.close(lease.fd)
    _held.clear()
    _pinned.clear()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(before=lambda: _guard.acquire(), after_in_parent=lambda: _guard.release(),
                        after_in_child=_after_fork)


def lower_priority(nice_delta: int = 10) -> None:
    global _lowered
    if not _enabled(os.environ):
        return
    with _guard:
        if not _lowered:
            try:
                os.nice(nice_delta)
            except (AttributeError, OSError):
                pass
            _lowered = True


def _try_lock(path: Path) -> _Lease | None:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, "O_CLOEXEC", 0), 0o600)
    try:
        os.set_inheritable(fd, False)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return _Lease(fd)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise


def _release(key, lease):
    with _guard:
        if _held.get(key) is lease:
            lease.refs -= 1
            if not lease.refs:
                del _held[key]
                if lease.fd is not None:
                    os.close(lease.fd)


def _inherited(kind, root):
    return os.environ.get(kind) == f"{os.getppid()}:{root}"


def _try_acquire(key, process_key, worker, inherited, count):
    root, kind, _ = key
    lease = _held.get(key)
    if lease is not None:
        lease.refs += 1
        return key, lease
    if worker:
        # 外层用例等待内层分片时，让一个线程借用已有槽，单槽池也能推进。
        if inherited:
            _held.setdefault(process_key, _Lease(None, refs=0))
        outer = _held.get(process_key)
        if outer is not None and outer.borrow.acquire(blocking=False):
            outer.refs += 1
            return process_key, outer
    for i in range(1 if kind == _NODE else count):
        lease = _try_lock(root / ("heavy-node.lock" if kind == _NODE else f"slot-{i}.lock"))
        if lease is not None:
            _held[key] = lease
            return key, lease
    return None


@contextmanager
def _acquire(kind, timeout_s, *, worker=False, cancel_event=None, pin=False):
    if not _enabled(os.environ):
        yield None
        return
    if os.getpid() != _pid:
        _after_fork()
    root = _directory()
    inherited = _inherited(kind, root)
    if inherited and not worker:
        yield None
        return
    process_key = (root, _CPU, None)
    # 普通用例全进程共享，分片与 Node 仅在同线程内重入。
    thread = threading.get_ident()
    key = (root, kind, thread) if worker or kind == _NODE else process_key
    deadline = None if timeout_s is None else time.monotonic() + timeout_s
    count = _positive(os.environ.get("LABMON_TEST_SLOT_POOL", ""), 6)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    acquired = None
    with ExitStack() as wait:
        waiting = False
        while cancel_event is None or not cancel_event.is_set():
            with _guard:
                acquired = _try_acquire(key, process_key, worker, inherited, count)
            if acquired is not None:
                break
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("等待本机测试锁超时")
            if not waiting:
                wait.enter_context(slot_clock().pause())
                waiting = True
            _sleep(0.025)
    if acquired is None:
        yield None
        return
    key, lease = acquired
    try:
        if pin:
            with _guard:
                if root not in _pinned:
                    _pinned.add(root)
                    lease.refs += 1
                    atexit.register(_release, key, lease)
        yield lease.fd
    finally:
        with _guard:
            if worker and key == process_key and _held.get(key) is lease:
                lease.borrow.release()
            _release(key, lease)


def acquire_cpu_slot(timeout_s=None, *, worker=False, cancel_event=None):
    """worker 为分片线程独占预留槽，普通调用在进程内重入。"""
    return _acquire(_CPU, timeout_s, worker=worker, cancel_event=cancel_event)


def ensure_process_cpu_slot() -> None:
    if _enabled(os.environ) and (os.getpid() != _pid or _directory() not in _pinned):
        with _acquire(_CPU, None, pin=True):
            pass


def acquire_heavy_node_lock(timeout_s=None):
    return _acquire(_NODE, timeout_s)


def _child_env(env, kind):
    result = dict(env)
    if _enabled(os.environ) and _enabled(result):
        root = _directory()
        with _guard:
            held = ((root, kind, threading.get_ident()) in _held
                    or (kind == _CPU and (root, kind, None) in _held))
        if held or _inherited(kind, root):
            # 分片会重设 TMPDIR，必须传递父进程的锁目录。
            result.setdefault(_DIR, str(root))
            result[kind] = f"{os.getpid()}:{root}"
    return result


def child_slot_env(env):
    return _child_env(env, _CPU)


def node_env_with_heap_limit(env=None, *, default_mb: int = 1536):
    result = _child_env(os.environ if env is None else env, _NODE)
    if _enabled(os.environ) and _enabled(result):
        options = result.get("NODE_OPTIONS", "")
        if not re.search(r"(?<!\S)--max-old-space-size(?:=|\s|$)", options.replace("_", "-")):
            mb = _positive(result.get("LABMON_NODE_MAX_MB", ""), default_mb)
            result["NODE_OPTIONS"] = f"{options} --max-old-space-size={mb}".strip()
    return result
