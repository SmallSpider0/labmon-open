"""本机测试槽位、进程退出和门禁接入。"""
from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, redirect_stderr
from pathlib import Path
from unittest import mock

from tests import run, sizes
from tests.sizes import LargeTest, SmallTest
from tools import local_slot_pool as pool, type_gate

ROOT = Path(__file__).resolve().parents[1]


def _isolate(case):
    root = Path(case.enterContext(tempfile.TemporaryDirectory()))
    case.enterContext(mock.patch.dict(os.environ, LABMON_TEST_SLOT_POOL_DIR=str(root), LABMON_TEST_SLOT_POOL="1"))
    for key in ("CI", "GITHUB_ACTIONS", "LABMON_TEST_SLOT_HELD", "LABMON_HEAVY_NODE_HELD",
                "NODE_OPTIONS", "LABMON_NODE_MAX_MB"):
        os.environ.pop(key, None)
    return root


@unittest.skipUnless(pool.fcntl, "需要 POSIX 文件锁")
class SlotTest(SmallTest):
    def setUp(self):
        self.root = _isolate(self)

    def test_nested_non_inheritable(self):
        for acquire in (pool.acquire_cpu_slot, pool.acquire_heavy_node_lock):
            with acquire(timeout_s=0) as fd, acquire(timeout_s=0) as nested:
                self.assertEqual(fd, nested)
                self.assertFalse(os.get_inheritable(fd))
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_default_and_invalid_pool_size(self):
        for size in ("", "-1", "无效"):
            with mock.patch.dict(os.environ, LABMON_TEST_SLOT_POOL=size), \
                    mock.patch.object(pool, "_try_lock", return_value=None) as attempt, \
                    self.assertRaises(TimeoutError), pool.acquire_cpu_slot(timeout_s=0):
                pass
            self.assertEqual(attempt.call_args_list, [mock.call(self.root / f"slot-{i}.lock") for i in range(6)])

    def test_node_options(self):
        for options, mb, expected in (
            ("", "", "--max-old-space-size=1536"),
            ("", "2048", "--max-old-space-size=2048"),
            ("--trace-warnings", "", "--trace-warnings --max-old-space-size=1536"),
            ("--max-old-space-size=4096", "2048", "--max-old-space-size=4096"),
            ("", "-1", "--max-old-space-size=1536"),
            ("", "无效", "--max-old-space-size=1536"),
        ):
            env = {"LABMON_NODE_MAX_MB": mb}
            if options:
                env["NODE_OPTIONS"] = options
            self.assertEqual(pool.node_env_with_heap_limit(env)["NODE_OPTIONS"], expected)

    def test_page_node_heap_limit(self):
        from tests.test_pages import _node

        for overrides, expected in (
            ({}, "--max-old-space-size=3072"),
            ({"LABMON_NODE_MAX_MB": "0"}, "--max-old-space-size=3072"),
            ({"LABMON_NODE_MAX_MB": "2048"}, "--max-old-space-size=2048"),
            ({"LABMON_NODE_MAX_MB": "2048", "NODE_OPTIONS": "--max-old-space-size=4096"}, "--max-old-space-size=4096"),
        ):
            with mock.patch.dict(os.environ, overrides), mock.patch.object(run, "run_captured_tree") as invoke:
                _node(["check.js"])
                self.assertEqual(invoke.call_args.kwargs["env"]["NODE_OPTIONS"], expected)

    def test_bypass(self):
        def check():
            with pool.acquire_cpu_slot() as cpu, pool.acquire_heavy_node_lock() as node:
                self.assertIsNone(cpu)
                self.assertIsNone(node)
                self.assertNotIn("NODE_OPTIONS", pool.node_env_with_heap_limit())
                pool.lower_priority()

        with mock.patch.object(pool, "_lowered", False), mock.patch.object(os, "nice") as nice:
            for key, value in (("CI", "1"), ("GITHUB_ACTIONS", "true"), ("LABMON_TEST_SLOT_POOL", "0")):
                with mock.patch.dict(os.environ, {key: value}):
                    check()
            with mock.patch.object(pool, "fcntl", None):
                check()
            nice.assert_not_called()
            self.assertFalse(list(self.root.iterdir()))
            pool.lower_priority()
            pool.lower_priority()
            nice.assert_called_once_with(10)

    def test_pre_pr_forwards_reservation(self):
        cmd = [sys.executable, run.__file__, "--size", "small"]
        with pool.acquire_cpu_slot(), mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess(cmd, 0)) as invoke:
            for stream in (None, io.StringIO()):
                run._default_pre_pr_cmd_runner(cmd, cwd=ROOT, env=os.environ, stream=stream)
                env = invoke.call_args.kwargs["env"]
                self.assertEqual(env["LABMON_TEST_SLOT_HELD"], f"{os.getpid()}:{self.root}")

    def test_type_commands_under_lock(self):
        def execute(cmd, *, env, timeout, **kwargs):
            self.assertEqual(env["NODE_OPTIONS"], "--max-old-space-size=1536")
            self.assertEqual(timeout, 7)
            with (self.root / "heavy-node.lock").open() as stream, self.assertRaises(BlockingIOError):
                pool.fcntl.flock(stream, pool.fcntl.LOCK_EX | pool.fcntl.LOCK_NB)
            return subprocess.CompletedProcess(cmd, 0, "{}", "")

        with mock.patch.object(type_gate, "lower_priority"), mock.patch.object(run, "run_captured_tree", side_effect=execute) as invoke:
            self.assertEqual(type_gate.run_pyright_json(pyright_bin="pyright", timeout_s=7)[0], 0)
            self.assertEqual(type_gate.run_checkjs_gate(tsc_bin="tsc", timeout_s=7)[0], 0)
            self.assertEqual(invoke.call_count, 2)


_CHILD = """
from pathlib import Path
import os, sys, time
from tools import local_slot_pool as pool
root = Path(os.environ["LABMON_TEST_SLOT_POOL_DIR"])
"""


@unittest.skipUnless(pool.fcntl, "需要 POSIX 文件锁")
class ProcessTest(LargeTest):
    def setUp(self):
        self.root = _isolate(self)

    def _start(self, code, *args, env=None):
        proc = subprocess.Popen([sys.executable, "-c", _CHILD + code, *args], cwd=ROOT, env=env,
                                stderr=subprocess.PIPE, text=True)

        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

        self.addCleanup(cleanup)
        return proc

    def _until(self, condition):
        end = time.monotonic() + 10
        while not condition():
            self.assertLess(time.monotonic(), end, "等待子进程同步超时")
            threading.Event().wait(0.01)

    def _peak(self, function, total, limit):
        code = """
attempted = root / str(os.getpid())
def work(timeout):
    with getattr(pool, sys.argv[1])(timeout_s=timeout):
        with (root / "events").open("ab", buffering=0) as log:
            log.write(b"+")
            attempted.touch()
            while not (root / "go").exists():
                time.sleep(0.01)
            log.write(b"-")
try:
    work(0)
except TimeoutError:
    attempted.touch()
    work(15)
"""
        # 逐个启动，前一进程已实际尝试抢锁后才启动下一个。
        procs = []
        for _ in range(total):
            proc = self._start(code, function)
            procs.append(proc)
            self._until((self.root / str(proc.pid)).exists)
        events = self.root / "events"
        self.assertEqual(events.read_bytes(), b"+" * limit)
        (self.root / "go").touch()
        for proc in procs:
            self.assertEqual(proc.wait(timeout=10), 0, proc.stderr.read())
        active = peak = 0
        log = events.read_text()
        self.assertEqual(log.count("+"), total)
        for entry in log:
            active += 1 if entry == "+" else -1
            peak = max(active, peak)
        self.assertEqual((active, peak), (0, limit))

    def test_cpu_peak(self):
        os.environ["LABMON_TEST_SLOT_POOL"] = "2"
        self._peak("acquire_cpu_slot", 5, 2)

    def test_node_peak(self):
        self._peak("acquire_heavy_node_lock", 2, 1)

    def test_killed_or_failed_owner(self):
        for kill in (True, False):
            ready = self.root / "ready"
            proc = self._start("""
pool.ensure_process_cpu_slot()
pool.ensure_process_cpu_slot()
(root / "ready").touch()
if sys.argv[1] == "kill":
    time.sleep(20)
raise RuntimeError("模拟异常退出")
""", "kill" if kill else "error")
            self._until(ready.exists)
            if kill:
                with self.assertRaises(TimeoutError), pool.acquire_cpu_slot(timeout_s=0):
                    pass
                proc.kill()
            self.assertEqual(proc.wait(timeout=5), -signal.SIGKILL if kill else 1)
            if not kill:
                self.assertIn("模拟异常退出", proc.stderr.read())
            with pool.acquire_cpu_slot(timeout_s=0):
                ready.unlink()

    def test_fork_does_not_reuse_parent(self):
        proc = self._start("""
with pool.acquire_cpu_slot():
    pid = os.fork()
    if not pid:
        try:
            with pool.acquire_cpu_slot(timeout_s=0):
                os._exit(1)
        except TimeoutError:
            os._exit(0)
    sys.exit(os.waitpid(pid, 0)[1] != 0)
""")
        self.assertEqual(proc.wait(timeout=5), 0, proc.stderr.read())

    def test_shard_reservation(self):
        def spawn(cmd, log, kwargs):
            env = kwargs["env"]
            self.assertIn("LABMON_TEST_SLOT_HELD", env)
            self.assertNotIn("LABMON_HEAVY_NODE_HELD", env)
            with self.assertRaises(TimeoutError), pool.acquire_cpu_slot(timeout_s=0):
                pass
            child = self._start("""
pool.ensure_process_cpu_slot()
os.environ["LABMON_TEST_SLOT_POOL_DIR"] = str(root / "another")
pool.ensure_process_cpu_slot()
""", env=env)
            self.assertEqual(child.wait(timeout=5), 0, child.stderr.read())
            return mock.Mock(wait=mock.Mock(return_value=0)), None

        os.environ.pop("LABMON_TEST_SLOT_POOL_DIR")
        with mock.patch.object(tempfile, "gettempdir", return_value=str(self.root)), \
                mock.patch.object(run, "_spawn_shard_process", side_effect=spawn) as start, \
                mock.patch.object(run, "_terminate_process_group", return_value=None):
            run._run_shard_subprocess(shard_index=0, shard_dir=self.root / "shard",
                                      manifest={"allowed_ids": []}, disable_resources=(), worker_timeout=5)
            start.assert_called_once()
            self.assertTrue((pool._directory() / "another" / "slot-0.lock").exists())
            with pool.acquire_cpu_slot(timeout_s=0):
                pass

    def test_worker_threads_reserve_separate_slots(self):
        def contend():
            try:
                with pool.acquire_cpu_slot(worker=True, timeout_s=0):
                    return True
            except TimeoutError:
                return False

        with pool.acquire_cpu_slot() as fd, pool.acquire_cpu_slot(worker=True, timeout_s=0) as borrowed:
            self.assertEqual(fd, borrowed)
            self.assertTrue(contend())
            with ThreadPoolExecutor(max_workers=1) as executor:
                self.assertFalse(executor.submit(contend).result(timeout=3))
                os.environ["LABMON_TEST_SLOT_POOL"] = "2"
                self.assertTrue(executor.submit(contend).result(timeout=3))

    def test_node_child_reuses_only_explicit_reservation(self):
        code = """
with pool.acquire_heavy_node_lock(timeout_s=0):
    pass
"""
        with pool.acquire_heavy_node_lock():
            ordinary = self._start(code)
            self.assertEqual(ordinary.wait(timeout=5), 1)
            self.assertIn("TimeoutError", ordinary.stderr.read())
            child = self._start(code, env=pool.node_env_with_heap_limit())
            self.assertEqual(child.wait(timeout=5), 0, child.stderr.read())

    def test_wait_precedes_deadline(self):
        class Example(SmallTest):
            TEST_DEADLINE_S = 0.2

            def runTest(self):
                self.assertTrue(ready.is_set())

        ready = threading.Event()

        def queue():
            ready.wait(0.3)
            ready.set()

        with mock.patch.object(sizes, "ensure_process_cpu_slot", side_effect=queue):
            result = Example().run()
        self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))

    @contextmanager
    def _occupied_node(self, delay=0):
        held, release = threading.Event(), threading.Event()

        def occupy():
            with pool.acquire_heavy_node_lock(timeout_s=2):
                held.set()
                release.wait(3)
                if delay:
                    threading.Event().wait(delay)

        with ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(occupy)
            try:
                self.assertTrue(held.wait(2))
                yield release
            finally:
                release.set()
                future.result(timeout=2)

    def _check_wait(self, base):
        class Example(base):
            TEST_DEADLINE_S = 0.2

            def runTest(self):
                started = time.monotonic()
                release.set()
                with pool.acquire_heavy_node_lock(timeout_s=2):
                    self.assertGreaterEqual(time.monotonic() - started, 0.3)

        stderr = io.StringIO()
        with self._occupied_node(0.35) as release, redirect_stderr(stderr), \
                mock.patch.dict(os.environ, LABMON_DEADLINE_SCALE="1"), \
                mock.patch.object(sizes, "ensure_process_cpu_slot"):
            case = Example()
            result = case.run()
        self.assertNotIn("[timeout]", stderr.getvalue())
        self.assertIsNone(case._size_timer)
        self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))

    def test_small_wait_excluded(self):
        self._check_wait(SmallTest)

    def test_large_wait_reschedules_timer(self):
        self._check_wait(LargeTest)

    def test_mocked_checkjs_ignores_occupied_pool(self):
        from tests.test_type_gate import TypeGateSmallTest

        with self._occupied_node(), mock.patch.object(sizes, "ensure_process_cpu_slot"):
            started = time.monotonic()
            result = TypeGateSmallTest("test_checkjs_gate_mocked_outcomes").run()
            self.assertLess(time.monotonic() - started, 1)
            self.assertTrue(result.wasSuccessful(), (result.errors, result.failures))
