"""看板侧唯一取时刻接缝（Part of #897 T2）。

所有看板侧模块需要取当前 Unix 时间戳时统一调用 ``util.now()``（生产默认直调 ``time.time()``，
零行为变化、零外部依赖）。测试通过 ``set_clock`` / ``freeze_clock``（或 ``tests/fixtures.Clock``
联动）注入冻结时钟，支持：

- 线程安全读写与按 token 幂等恢复（允许嵌套冻结与乱序恢复，绝不误清外层时钟）；
- 全局冻结（``thread_local=False``，可同时驱动测试主线程与本机看板 HTTP 线程）与
  按线程隔离冻结（``thread_local=True``，仅影响当前线程，不干扰其它线程）。
"""
from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable, Iterator

_LOCK = threading.RLock()
_SEQ = 0
_GLOBAL_STACK: list[tuple[int, Callable[[], float]]] = []
_LOCAL = threading.local()


def _real_time() -> float:
    return time.time()


def monotonic() -> float:
    """等待预算独立于 Unix 时钟，测试可单独冻结当前线程。"""
    return getattr(_LOCAL, "monotonic", time.monotonic)()


def remaining(deadline: float | None, limit: float) -> float:
    """本次最多等待的秒数，不能越过整次操作的单调时钟截止时间。"""
    return limit if deadline is None else max(0.0, min(limit, deadline - monotonic()))


def share_deadline(deadline: float | None, pending: int) -> float | None:
    """含当前项在内的待试项平分剩余时间，提前结束的余量留给后面的项。"""
    if deadline is None or pending == 1:
        return deadline
    start = monotonic()
    return min(deadline, start + (deadline - start) / pending)


def _next_token() -> int:
    global _SEQ
    with _LOCK:
        _SEQ += 1
        return _SEQ


class FrozenClock:
    """可推进的冻结时钟句柄，由 ``freeze_clock`` 返回。"""

    def __init__(self, t0: float) -> None:
        self._lock = threading.RLock()
        self._t = float(t0)

    def time(self) -> float:
        with self._lock:
            return self._t

    def set(self, t: float) -> float:
        with self._lock:
            self._t = float(t)
            return self._t

    def advance(self, seconds: float) -> float:
        with self._lock:
            self._t += float(seconds)
            return self._t


def now() -> float:
    """看板侧唯一取当前 Unix 时间戳入口（秒）。未注入时直接调用真实 ``time.time()``。"""
    local: list[tuple[int, Callable[[], float]]] | None = getattr(_LOCAL, "stack", None)
    if local:
        fn = local[-1][1]
        return float(fn())
    fn: Callable[[], float] | None = None
    with _LOCK:
        if _GLOBAL_STACK:
            fn = _GLOBAL_STACK[-1][1]
    if fn is not None:
        return float(fn())
    return _real_time()


def set_clock(fn: Callable[[], float] | None, *, thread_local: bool = False) -> Callable[[], None]:
    """压入时钟函数并返回幂等恢复函数；``fn=None`` 表示压入真实系统时钟。"""
    cb = _real_time if fn is None else fn
    tok = _next_token()
    if thread_local:
        stack: list[tuple[int, Callable[[], float]]] | None = getattr(_LOCAL, "stack", None)
        if stack is None:
            stack = []
            _LOCAL.stack = stack
        stack.append((tok, cb))

        def _restore_local() -> None:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == tok:
                    del stack[idx]
                    break

        return _restore_local

    with _LOCK:
        _GLOBAL_STACK.append((tok, cb))

    def _restore_global() -> None:
        with _LOCK:
            for idx in range(len(_GLOBAL_STACK) - 1, -1, -1):
                if _GLOBAL_STACK[idx][0] == tok:
                    del _GLOBAL_STACK[idx]
                    break

    return _restore_global


def reset_clock(*, thread_local: bool = False) -> None:
    """清空指定作用域的注入时钟栈（仅测试异常兜底清理使用）。"""
    if thread_local:
        stack: list[tuple[int, Callable[[], float]]] | None = getattr(_LOCAL, "stack", None)
        if stack:
            stack.clear()
        return
    with _LOCK:
        _GLOBAL_STACK.clear()


@contextlib.contextmanager
def freeze_clock(t0: float | None = None, *, thread_local: bool = False) -> Iterator[FrozenClock]:
    """在上下文内冻结 ``util.now()``，退出时自动恢复先前时钟。"""
    clk = FrozenClock(now() if t0 is None else t0)
    restore = set_clock(clk.time, thread_local=thread_local)
    try:
        yield clk
    finally:
        restore()


@contextlib.contextmanager
def freeze_monotonic(t0: float = 0) -> Iterator[FrozenClock]:
    """只推进当前线程的预算时钟，不改变真实锁和子进程的计时。"""
    clock = FrozenClock(t0)
    previous = getattr(_LOCAL, "monotonic", None)
    _LOCAL.monotonic = clock.time
    try:
        yield clock
    finally:
        if previous is None:
            del _LOCAL.monotonic
        else:
            _LOCAL.monotonic = previous


def clip_line(s: str, limit: int = 100) -> str:
    """将文本压成单行并限制长度（<= limit 字符），防超长堆栈/参数刷屏。"""
    line = " ".join(s.splitlines()).strip()
    return line if len(line) <= limit else line[:limit - 1] + "…"
