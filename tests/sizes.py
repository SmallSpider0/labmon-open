"""测试三尺寸分层基类与运行期资源门控（Part of #897 T1）。

按测试所用资源而非名义分层，参考 Google Test Sizes 与 CPython test.support.requires：

- SmallTest（每例 2s）：单进程、无阻塞，禁止 time.sleep / subprocess / socket.connect / threading.Thread.start；
- MediumTest（每例 15s）：允许线程与本机回环 HTTP（127.0.0.1 / ::1 / localhost），禁止 subprocess 与对外网络连接；
- LargeTest（每例 60s）：允许子进程、TLS、node 与真 worker，支持通过类属性 REQUIRES 声明资源标签按环境门控。
"""
from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import unittest
from typing import Any, Iterable

from tools.local_slot_pool import ensure_process_cpu_slot, lower_priority, slot_clock

VALID_SIZES: tuple[str, ...] = ("small", "medium", "large")

DEFAULT_DEADLINES: dict[str, float] = {
    "small": 2.0,
    "medium": 15.0,
    "large": 60.0,
}

# 环境变量：逗号分隔禁用特定大用例资源标签（如 LABMON_TEST_DISABLE_RESOURCES=node,bash）
DISABLE_RESOURCES_ENV = "LABMON_TEST_DISABLE_RESOURCES"
# 环境变量：可选放宽每例截止时间倍率（如慢机调试时设为 2.0）
DEADLINE_SCALE_ENV = "LABMON_DEADLINE_SCALE"

# 模块导入时保存未打桩的原始原语，供超时守卫安全使用
_ORIG_THREAD_START = threading.Thread.start


def _probe_posix() -> tuple[bool, str]:
    if os.name == "posix":
        return True, ""
    return False, "需要 POSIX 环境（当前为非 POSIX 平台）"


def _probe_bash() -> tuple[bool, str]:
    if os.name != "posix":
        return False, "需要 POSIX bash 环境（Windows 下跳过 POSIX shell 用例）"
    if shutil.which("bash") is None:
        return False, "未找到 bash 可执行程序"
    return True, ""


def _probe_node() -> tuple[bool, str]:
    if shutil.which("node") is None:
        return False, "未找到 node 可执行程序"
    return True, ""


RESOURCE_PROBES: dict[str, Any] = {
    "posix": _probe_posix,
    "bash": _probe_bash,
    "node": _probe_node,
}


def disabled_resources(env_val: str | None = None) -> frozenset[str]:
    """解析被环境显式禁用的资源标签集合。"""
    raw = os.environ.get(DISABLE_RESOURCES_ENV, "") if env_val is None else env_val
    return frozenset(tok.strip().lower() for tok in raw.split(",") if tok.strip())


def check_requires(
    requires: Iterable[str],
    *,
    disabled: Iterable[str] | None = None,
) -> str | None:
    """校验用例声明的 REQUIRES 资源标签；缺失时返回跳过原因，全部满足返回 None。"""
    tags = [str(t).strip().lower() for t in requires if str(t).strip()]
    if not tags:
        return None
    denied = disabled_resources() if disabled is None else frozenset(str(t).strip().lower() for t in disabled)
    for tag in tags:
        if tag in denied:
            return f"资源标签 {tag!r} 已被环境禁用（{DISABLE_RESOURCES_ENV}）"
        probe = RESOURCE_PROBES.get(tag)
        if probe is not None:
            ok, reason = probe()
            if not ok:
                return f"缺少资源 {tag!r}：{reason}"
    return None


def is_loopback_address(address: Any) -> bool:
    """判断 socket.connect / connect_ex 目标地址是否属于本机回环或本机 Unix 套接字。"""
    if isinstance(address, (str, bytes)):
        # AF_UNIX 路径属于本机进程间通信
        return True
    if not isinstance(address, tuple) or not address:
        return False
    host = address[0]
    if not isinstance(host, str):
        return False
    cleaned = host.strip().lower()
    if cleaned in ("", "localhost", "localhost.localdomain"):
        return True
    # 兼容带网卡域后缀的 IPv6 地址（如 ::1%lo0）
    cleaned = cleaned.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if ip.is_loopback:
        return True
    mapped = getattr(ip, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


def test_size_of(obj: Any) -> str | None:
    """返回测试类或测试实例声明的尺寸（'small' | 'medium' | 'large'），未声明返回 None。"""
    val = getattr(obj, "TEST_SIZE", None)
    if isinstance(val, str):
        norm = val.strip().lower()
        if norm in VALID_SIZES:
            return norm
    return None


def _deadline_scale() -> float:
    raw = os.environ.get(DEADLINE_SCALE_ENV, "").strip()
    if not raw:
        return 1.0
    try:
        val = float(raw)
        return val if val > 0 else 1.0
    except ValueError:
        return 1.0


def scale_timeout(seconds: float) -> float:
    """按 LABMON_DEADLINE_SCALE 放宽外部子进程与性能基准的超时上限（仅放大不缩小）。"""
    return float(seconds) * max(1.0, _deadline_scale())


def _effective_deadline(case: unittest.TestCase) -> float | None:
    raw = getattr(case, "TEST_DEADLINE_S", None)
    if raw is None:
        return None
    val = float(raw)
    if val <= 0:
        return None
    return val * _deadline_scale()


def _patch_attr(case: unittest.TestCase, owner: Any, name: str, replacement: Any) -> None:
    """在当前用例生命周期内临时替换属性，并通过 addCleanup 按 LIFO 恢复（支持嵌套测试）。"""
    orig = getattr(owner, name)
    setattr(owner, name, replacement)
    case.addCleanup(setattr, owner, name, orig)


def _prepare_test(requires):
    reason = check_requires(requires)
    if reason is not None:
        raise unittest.SkipTest(reason)
    ensure_process_cpu_slot()
    lower_priority()


class _SizedTest(unittest.TestCase):
    """三尺寸测试的公共基类：在 setUpClass 与 _callSetUp 强制执行 REQUIRES 门控、资源硬门控与单例截止时间。"""

    TEST_SIZE: str = ""
    TEST_DEADLINE_S: float = 0.0
    REQUIRES: frozenset[str] = frozenset()

    @staticmethod
    def perf_limit(seconds: float) -> float:
        """仅缩放性能基准的绝对耗时上限，业务超时和相对耗时断言保持原值。"""
        return scale_timeout(seconds)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        # 若子类自行覆写 setUpClass 且漏调 super().setUpClass()，仍先强制校验 REQUIRES
        raw_setup_cls = cls.__dict__.get("setUpClass")
        if raw_setup_cls is not None and not getattr(raw_setup_cls, "_labmon_requires_wrapped", False):
            fn = raw_setup_cls.__func__ if isinstance(raw_setup_cls, classmethod) else raw_setup_cls

            def _guarded_setup_class(sub_cls: type[_SizedTest]) -> None:
                _prepare_test(sub_cls.REQUIRES)
                fn(sub_cls)

            wrapped = classmethod(_guarded_setup_class)
            setattr(wrapped, "_labmon_requires_wrapped", True)
            setattr(cls, "setUpClass", wrapped)

    @classmethod
    def setUpClass(cls) -> None:
        _prepare_test(cls.REQUIRES)
        super().setUpClass()

    def _install_size_guards(self) -> None:
        """由子类覆写安装对应尺寸的资源硬门控。"""

    def _finalize_deadline(self) -> None:
        """在 setUp / 测试体 / tearDown / 用户 addCleanup 全部完成后取消计时器并校验总耗时。"""
        with self._size_timer_lock:
            if self._size_timer is not None:
                self._size_timer.cancel()
                self._size_timer = None
            elapsed = self._size_clock.now() - self._size_t0
        if getattr(self, "_size_prior_exc", False):
            return
        deadline = _effective_deadline(self)
        if deadline is not None:
            if getattr(self, "_size_timed_out", False) or elapsed > deadline:
                self.fail(
                    f"用例 {self.id()}（含清理阶段）超出 {self.TEST_SIZE} 尺寸截止时间："
                    f"{elapsed:.2f}s > {deadline:g}s（可通过类属性 TEST_DEADLINE_S 合理调整或拆分用例）"
                )

    def _callSetUp(self) -> None:
        _prepare_test(self.REQUIRES)
        self._size_clock = slot_clock()
        self._size_t0 = self._size_clock.now()
        self._size_timer_lock = threading.Lock()
        self._size_timed_out = False
        self._size_prior_exc = False
        self._size_timer: threading.Timer | None = None
        # 先于资源门控与用户清理压入清理栈底（LIFO 最后执行），覆盖 setUp/测试体/tearDown/addCleanup 全周期
        self.addCleanup(self._finalize_deadline)
        deadline = _effective_deadline(self)
        # SmallTest 禁止阻塞原语，采用零线程同步计时；Medium/Large 附带轻量 Timer 及时输出超时告警
        if deadline is not None and self.TEST_SIZE in ("medium", "large"):
            test_id = self.id()
            size_name = self.TEST_SIZE

            def _schedule(delay: float) -> None:
                timer = threading.Timer(delay, _on_timeout)
                timer.daemon = True
                self._size_timer = timer
                _ORIG_THREAD_START(timer)

            def _on_timeout() -> None:
                with self._size_timer_lock:
                    if self._size_timer is None:
                        return
                    remaining = deadline - (self._size_clock.now() - self._size_t0)
                    if remaining > 0:
                        # 临近截止时排队，避免频繁创建线程。
                        _schedule(max(remaining, 0.025))
                        return
                    self._size_timed_out = True
                try:
                    sys.stderr.write(
                        f"\n[timeout] 用例 {test_id}（含清理阶段）已超出 {size_name} 尺寸截止时间（>{deadline:g}s）\n"
                    )
                    sys.stderr.flush()
                except Exception:
                    pass

            _schedule(deadline)

        self._install_size_guards()
        try:
            super()._callSetUp()
        except BaseException:
            self._size_prior_exc = True
            raise

    def _callTestMethod(self, method) -> None:
        try:
            super()._callTestMethod(method)
        except BaseException:
            self._size_prior_exc = True
            raise

    def _callTearDown(self) -> None:
        try:
            super()._callTearDown()
        except BaseException:
            self._size_prior_exc = True
            raise

    def _callCleanup(self, function, /, *args, **kwargs) -> None:
        try:
            super()._callCleanup(function, *args, **kwargs)
        except BaseException:
            if function != self._finalize_deadline:
                self._size_prior_exc = True
            raise


class SmallTest(_SizedTest):
    """小尺寸测试：单进程纯逻辑与临时文件，禁止 sleep / 子进程 / 网络连接 / 线程。"""

    TEST_SIZE = "small"
    TEST_DEADLINE_S = DEFAULT_DEADLINES["small"]

    def _install_size_guards(self) -> None:
        def _forbid_sleep(*args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                f"SmallTest 禁止调用 time.sleep({args!r})：请改用冻结时钟或改继承 MediumTest / LargeTest"
            )

        def _forbid_popen(*args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                "SmallTest 禁止启动子进程（subprocess.Popen）：请改用纯函数/内存模拟或改继承 LargeTest"
            )

        def _forbid_run(*args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                "SmallTest 禁止启动子进程（subprocess.run）：请改用纯函数/内存模拟或改继承 LargeTest"
            )

        def _forbid_connect(_sock: socket.socket, address: Any) -> None:
            raise AssertionError(
                f"SmallTest 禁止发起网络连接（socket.connect -> {address!r}）：请改用内存桩或改继承 MediumTest / LargeTest"
            )

        def _forbid_thread_start(thread_self: threading.Thread, *args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                f"SmallTest 禁止启动线程（threading.Thread.start: {thread_self.name!r}）：请改用同步调用或改继承 MediumTest / LargeTest"
            )

        _patch_attr(self, time, "sleep", _forbid_sleep)
        _patch_attr(self, subprocess, "Popen", _forbid_popen)
        _patch_attr(self, subprocess, "run", _forbid_run)
        _patch_attr(self, socket.socket, "connect", _forbid_connect)
        _patch_attr(self, socket.socket, "connect_ex", _forbid_connect)
        _patch_attr(self, threading.Thread, "start", _forbid_thread_start)


class MediumTest(_SizedTest):
    """中尺寸测试：允许线程与本机回环 HTTP，禁止子进程与对外网络连接。"""

    TEST_SIZE = "medium"
    TEST_DEADLINE_S = DEFAULT_DEADLINES["medium"]

    def _install_size_guards(self) -> None:
        orig_connect = socket.socket.connect
        orig_connect_ex = socket.socket.connect_ex

        def _forbid_popen(*args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                "MediumTest 禁止启动子进程（subprocess.Popen）：请改用内存模拟或改继承 LargeTest"
            )

        def _forbid_run(*args: Any, **kwargs: Any) -> None:
            raise AssertionError(
                "MediumTest 禁止启动子进程（subprocess.run）：请改用内存模拟或改继承 LargeTest"
            )

        def _guard_connect(sock_self: socket.socket, address: Any) -> Any:
            if not is_loopback_address(address):
                raise AssertionError(
                    f"MediumTest 禁止对外网络连接（socket.connect -> {address!r}）：仅允许本机回环地址"
                )
            return orig_connect(sock_self, address)

        def _guard_connect_ex(sock_self: socket.socket, address: Any) -> Any:
            if not is_loopback_address(address):
                raise AssertionError(
                    f"MediumTest 禁止对外网络连接（socket.connect_ex -> {address!r}）：仅允许本机回环地址"
                )
            return orig_connect_ex(sock_self, address)

        _patch_attr(self, subprocess, "Popen", _forbid_popen)
        _patch_attr(self, subprocess, "run", _forbid_run)
        _patch_attr(self, socket.socket, "connect", _guard_connect)
        _patch_attr(self, socket.socket, "connect_ex", _guard_connect_ex)


class LargeTest(_SizedTest):
    """大尺寸测试：允许子进程、TLS、node 与真实 worker，按 REQUIRES 门控外部资源。"""

    TEST_SIZE = "large"
    TEST_DEADLINE_S = DEFAULT_DEADLINES["large"]
