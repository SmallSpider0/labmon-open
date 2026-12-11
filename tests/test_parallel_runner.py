"""测试 tests/run.py 多进程稳定分片、环境隔离与父进程守恒校验（Issue #970）。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from tests import run as runner
from tests.sizes import LargeTest, SmallTest


class ParallelPartitionSmallTest(SmallTest):
    """验证分片归组确定性、LPT 负载均衡、守恒校验异常拦截与分片环境尊重。"""

    def test_partition_cases_stable_and_lpt_balanced(self) -> None:
        class _A(SmallTest):
            def test_1(self) -> None: ...
            def test_2(self) -> None: ...

        class _B(SmallTest):
            def test_1(self) -> None: ...

        class _C(SmallTest):
            def test_1(self) -> None: ...

        cases = [_B("test_1"), _A("test_2"), _C("test_1"), _A("test_1")]
        timings = {
            runner._safe_test_id(_A("test_1")): 5.0,
            runner._safe_test_id(_A("test_2")): 5.0,
            runner._safe_test_id(_B("test_1")): 6.0,
            runner._safe_test_id(_C("test_1")): 4.0,
        }
        s1 = runner.partition_cases(cases, 2, timings=timings)
        s2 = runner.partition_cases(list(reversed(cases)), 2, timings=timings)
        self.assertEqual(s1, s2)
        self.assertEqual(len(s1), 2)
        # _A(10s) 独占一桶，_B(6s)+_C(4s) 同桶，且每桶内部按稳定 ID 字典序排列
        self.assertEqual(len(s1[0]), 2)
        self.assertEqual(len(s1[1]), 2)
        self.assertTrue(all(sh == sorted(sh) for sh in s1))
        a_ids = {runner._safe_test_id(_A("test_1")), runner._safe_test_id(_A("test_2"))}
        self.assertIn(a_ids, [set(s1[0]), set(s1[1])])

    def test_partition_keeps_module_fixture_together(self) -> None:
        fake_mod = types.ModuleType("_fake_mod_with_fixture")
        fake_mod.setUpModule = lambda: None  # type: ignore[attr-defined]

        class _M1(SmallTest):
            def test_a(self) -> None: ...

        class _M2(SmallTest):
            def test_b(self) -> None: ...

        _M1.__module__ = fake_mod.__name__
        _M2.__module__ = fake_mod.__name__
        with mock.patch.dict(runner.sys.modules, {fake_mod.__name__: fake_mod}):
            shards = runner.partition_cases([_M1("test_a"), _M2("test_b")], 2)
        self.assertEqual(len(shards), 1)
        self.assertEqual(len(shards[0]), 2)

    def test_verify_shard_conservation_normal_and_class_skip(self) -> None:
        expected = ["m.A.test_1", "m.B.test_1", "m.B.test_2"]
        cls_map = {"m.A": ["m.A.test_1"], "m.B": ["m.B.test_1", "m.B.test_2"]}
        shards = [
            {
                "index": 0, "returncode": 0, "timed_out": False, "allowed_ids": ["m.A.test_1"],
                "report": {"ok": True, "matched_ids": ["m.A.test_1"], "missing_ids": [], "tests": [{"id": "m.A.test_1"}]},
            },
            {
                "index": 1, "returncode": 0, "timed_out": False, "allowed_ids": ["m.B.test_1", "m.B.test_2"],
                "report": {
                    "ok": True, "matched_ids": ["m.B.test_1", "m.B.test_2"], "missing_ids": [],
                    "tests": [{"id": "setUpClass (m.B)"}],
                },
            },
        ]
        ok, errs = runner.verify_shard_conservation(expected, cls_map, {}, shards)
        self.assertTrue(ok, f"类级 setUpClass 跳过应通过守恒校验：{errs}")

    def test_verify_shard_conservation_catches_anomalies(self) -> None:
        expected = ["m.A.test_1", "m.B.test_2"]
        base_s0 = {
            "index": 0, "returncode": 0, "timed_out": False, "allowed_ids": ["m.A.test_1"],
            "report": {"ok": True, "matched_ids": ["m.A.test_1"], "missing_ids": [], "tests": [{"id": "m.A.test_1"}]},
        }
        cases = [
            ("missing_report", [base_s0, {"index": 1, "returncode": 1, "timed_out": False, "allowed_ids": ["m.B.test_2"], "report": None}], "缺少有效 JSON 报告"),
            ("timeout", [base_s0, {"index": 1, "returncode": -9, "timed_out": True, "allowed_ids": ["m.B.test_2"], "report": None}], "执行超时"),
            ("signal_kill", [base_s0, {"index": 1, "returncode": -9, "timed_out": False, "allowed_ids": ["m.B.test_2"], "report": {"ok": False, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": []}}], "信号异常终止"),
            ("rc_ok_mismatch", [base_s0, {"index": 1, "returncode": 2, "timed_out": False, "allowed_ids": ["m.B.test_2"], "report": {"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": [{"id": "m.B.test_2"}]}}], "退出码非零"),
            ("dup_exec", [base_s0, {"index": 1, "returncode": 0, "timed_out": False, "allowed_ids": ["m.B.test_2"], "report": {"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": [{"id": "m.A.test_1"}, {"id": "m.B.test_2"}]}}], "重复执行"),
            ("uncovered", [base_s0, {"index": 1, "returncode": 0, "timed_out": False, "allowed_ids": ["m.B.test_2"], "report": {"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": []}}], "漏跑"),
        ]
        for label, shards, needle in cases:
            with self.subTest(case=label):
                ok, errs = runner.verify_shard_conservation(expected, {}, {}, shards)
                self.assertFalse(ok)
                self.assertTrue(any(needle in e for e in errs), f"未命中 {needle!r}：{errs}")

    def test_isolated_env_respects_shard_env_and_explicit_paths(self) -> None:
        state_key = "LABMON_" + "STATE"
        hosts_key = "LABMON_" + "HOSTS"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shard_state = root / "shard_state"
            shard_hosts = root / "shard_hosts.toml"
            shard_hosts.write_text("", encoding="utf-8")

            env_patch = {
                runner.SHARD_ISOLATED_ENV: "1",
                state_key: str(shard_state),
                hosts_key: str(shard_hosts),
            }
            with mock.patch.dict(os.environ, env_patch):
                with runner.isolated_test_env(respect_shard_env=True) as got_state:
                    self.assertEqual(got_state, shard_state)
                    self.assertEqual(os.environ.get(state_key), str(shard_state))
                    self.assertEqual(os.environ.get(hosts_key), str(shard_hosts))
                # 嵌套默认调用仍创建独立临时目录，不破坏测试内部自隔离
                with runner.isolated_test_env() as nested_state:
                    self.assertNotEqual(nested_state, shard_state)
                    self.assertTrue(nested_state.is_dir())
            # 外部拥有的分片目录不由 isolated_test_env 擅自删除
            self.assertTrue(shard_state.is_dir())

    def test_is_pid_running_treats_zombie_as_not_running(self) -> None:
        self.assertEqual(runner._parse_proc_stat_state_and_pgrp("123 (py (sub)) Z 1 123 123 0"), ("Z", 123))
        self.assertEqual(runner._parse_proc_stat_state_and_pgrp("456 (python3) S 1 456 456 0"), ("S", 456))
        with mock.patch.object(runner.os, "name", "posix"), \
             mock.patch.object(runner.os, "kill", return_value=None), \
             mock.patch.object(runner.Path, "is_dir", return_value=False):
            fake_z = mock.Mock(returncode=0, stdout="Z+\n")
            fake_s = mock.Mock(returncode=0, stdout="S+\n")
            with mock.patch.object(runner.subprocess, "run", return_value=fake_z):
                self.assertFalse(runner._is_pid_running(99999))
            with mock.patch.object(runner.subprocess, "run", return_value=fake_s):
                self.assertTrue(runner._is_pid_running(99999))


class ParallelRunnerLargeTest(LargeTest):
    """端到端真实子进程验证并行分片守恒、环境隔离、loader error、subTest、崩溃与超时拦截。"""

    def test_parallel_workers_conservation_skip_subtest_and_isolation(self) -> None:
        mod_src = (
            "import os, pathlib, unittest\n"
            "from tests.sizes import SmallTest, LargeTest\n"
            "def _rec(tag):\n"
            "    out = os.environ.get('LABMON_TEST_PROBE_OUT')\n"
            "    if out:\n"
            "        with open(out, 'a', encoding='utf-8') as f:\n"
            "            f.write(f\"{tag}|{os.getpid()}|{os.environ['LABMON_STATE']}|{os.environ['LABMON_HOSTS']}\\n\")\n"
            "class C1(SmallTest):\n"
            "    def test_a(self): _rec('c1a'); self.assertTrue(pathlib.Path(os.environ['LABMON_STATE']).is_dir())\n"
            "    def test_b(self):\n"
            "        for i in (1, 2):\n"
            "            with self.subTest(i=i): self.assertGreater(i, 0)\n"
            "class C2(SmallTest):\n"
            "    def test_c(self): _rec('c2c'); self.assertEqual(os.environ.get('LABMON_LAN'), 'off')\n"
            "    def test_d(self): self.assertTrue(True)\n"
            "class C3Skip(LargeTest):\n"
            "    @classmethod\n"
            "    def setUpClass(cls): raise unittest.SkipTest('类级跳过验证')\n"
            "    def test_s1(self): self.fail('no')\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mod_file = root / "test_par_demo.py"
            mod_file.write_text(mod_src, encoding="utf-8")
            probe_log = root / "probe.log"
            with mock.patch.dict(os.environ, {"LABMON_TEST_PROBE_OUT": str(probe_log)}):
                rc1, r1 = runner.run_tests(targets=[str(mod_file)], workers=1, slowest=0, verbosity=0, stream=io.StringIO())
                probe_log.unlink(missing_ok=True)
                rc2, r2 = runner.run_tests(targets=[str(mod_file)], workers=2, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual((rc1, rc2), (0, 0))
            self.assertEqual(set(r1["selected_ids"]), set(r2["selected_ids"]))
            self.assertEqual({x["id"] for x in r1["tests"]}, {x["id"] for x in r2["tests"]})
            self.assertEqual((r2["skipped"], r2["passed"]), (1, 4))
            self.assertTrue(r2["parallel"]["conservation_ok"])
            rows = [line.split("|") for line in probe_log.read_text(encoding="utf-8").splitlines() if line]
            states = {r[2] for r in rows}
            hosts = {r[3] for r in rows}
            self.assertGreaterEqual(len(states), 2, f"不同分片必须拥有独立 LABMON_STATE：{rows}")
            self.assertGreaterEqual(len(hosts), 2, f"不同分片必须拥有独立 LABMON_HOSTS：{rows}")

    def test_parallel_preserves_loader_error_and_subtest_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "test_good_sub.py").write_text(
                "from tests.sizes import SmallTest\n"
                "class SubFail(SmallTest):\n"
                "    def test_sub(self):\n"
                "        with self.subTest(k=1): self.assertEqual(1, 1)\n"
                "        with self.subTest(k=2): self.assertEqual(1, 2)\n",
                encoding="utf-8",
            )
            (root / "test_broken_import.py").write_text(
                "import nonexistent_pkg_for_loader_error_970\n",
                encoding="utf-8",
            )
            rc, rep = runner.run_tests(targets=[str(root)], workers=2, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual(rc, 1)
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["failed"], 1)
            self.assertEqual(rep["errors"], 1)
            self.assertEqual(rep["subtest_failures"], 1)
            self.assertEqual(rep["selected_total"], 2)

    def test_parallel_subprocess_crash_and_timeout_force_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            crash_mod = root / "test_crash_mod.py"
            crash_mod.write_text(
                "import os\nfrom tests.sizes import LargeTest\n"
                "class C1(LargeTest):\n    def test_ok(self): self.assertTrue(True)\n"
                "class C2(LargeTest):\n    def test_die(self): os._exit(2)\n",
                encoding="utf-8",
            )
            rc_c, rep_c = runner.run_tests(targets=[str(crash_mod)], workers=2, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual(rc_c, 1)
            self.assertFalse(rep_c["ok"])
            self.assertFalse(rep_c["parallel"]["conservation_ok"])
            self.assertTrue(any("缺少有效 JSON 报告" in e for e in rep_c["parallel"]["shard_errors"]))

            slow_mod = root / "test_hang_mod.py"
            slow_mod.write_text(
                "import time\nfrom tests.sizes import LargeTest\n"
                "class H(LargeTest):\n    def test_hang(self): time.sleep(5)\n",
                encoding="utf-8",
            )
            rc_t, rep_t = runner.run_tests(
                targets=[str(slow_mod)], workers=2, worker_timeout=0.5, slowest=0, verbosity=0, stream=io.StringIO(),
            )
            self.assertEqual(rc_t, 1)
            self.assertFalse(rep_t["ok"])
            self.assertTrue(any("超时" in e for e in rep_t["parallel"]["shard_errors"]))

    def test_parallel_kills_sigterm_ignoring_descendant_process(self) -> None:
        if os.name != "posix":
            self.skipTest("进程组 SIGTERM/SIGKILL 清理仅适用于 POSIX")
        import threading
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pid_file = root / "bg.pid"
            mod_file = root / "test_sigterm_ign.py"
            mod_file.write_text(
                "import pathlib, subprocess, sys\n"
                "from tests.sizes import LargeTest\n"
                "class Bg(LargeTest):\n"
                "    def test_spawn_stubborn(self):\n"
                "        code = (\n"
                "            'import os, pathlib, signal, sys, time; '\n"
                "            'signal.signal(signal.SIGTERM, signal.SIG_IGN); '\n"
                "            'pathlib.Path(sys.argv[1]).write_text(str(os.getpid())); '\n"
                "            'time.sleep(30)'\n"
                "        )\n"
                f"        p = pathlib.Path({str(pid_file)!r})\n"
                "        subprocess.Popen([sys.executable, '-c', code, str(p)])\n"
                "        deadline = __import__('time').monotonic() + 3.0\n"
                "        while not p.is_file() and __import__('time').monotonic() < deadline:\n"
                "            __import__('threading').Event().wait(0.02)\n"
                "        self.assertTrue(p.is_file())\n",
                encoding="utf-8",
            )
            rc, rep = runner.run_tests(targets=[str(mod_file)], workers=2, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual(rc, 0)
            self.assertTrue(rep["ok"])
            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            ev = threading.Event()
            alive = True
            while time.monotonic() < deadline:
                if not runner._is_pid_running(bg_pid):
                    alive = False
                    break
                ev.wait(0.02)
            self.assertFalse(alive, f"忽略 SIGTERM 的后代进程 {bg_pid} 在分片退出后仍存活")

    def test_parallel_relative_target_from_outside_repo_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sub = root / "sub"
            sub.mkdir()
            (sub / "test_rel_cwd.py").write_text(
                "from tests.sizes import SmallTest\n"
                "class R1(SmallTest):\n    def test_a(self): self.assertEqual(1, 1)\n"
                "class R2(SmallTest):\n    def test_b(self): self.assertEqual(2, 2)\n",
                encoding="utf-8",
            )
            orig_cwd = os.getcwd()
            try:
                os.chdir(root)
                rc, rep = runner.run_tests(
                    targets=["sub/test_rel_cwd.py"], workers=2, slowest=0, verbosity=0, stream=io.StringIO(),
                )
            finally:
                os.chdir(orig_cwd)
            self.assertEqual(rc, 0)
            self.assertTrue(rep["ok"])
            self.assertEqual(rep["passed"], 2)
            self.assertTrue(rep["parallel"]["conservation_ok"])

    def test_parallel_sigint_terminates_all_shards_promptly(self) -> None:
        if os.name != "posix":
            self.skipTest("SIGINT 进程组中断测试仅适用于 POSIX")
        import signal
        import subprocess
        import sys
        import threading
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p1, p2 = root / "s1.pid", root / "s2.pid"
            mod_file = root / "test_sigint_slow.py"
            mod_file.write_text(
                "import os, pathlib, time\n"
                "from tests.sizes import LargeTest\n"
                "class S1(LargeTest):\n"
                f"    def test_a(self): pathlib.Path({str(p1)!r}).write_text(str(os.getpid())); time.sleep(4)\n"
                "class S2(LargeTest):\n"
                f"    def test_b(self): pathlib.Path({str(p2)!r}).write_text(str(os.getpid())); time.sleep(4)\n",
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                [sys.executable, str(Path(runner.__file__).resolve()), str(mod_file), "--workers", "2", "--slowest", "0", "-q"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=2)) if proc.poll() is None else None)
            ev = threading.Event()
            ready_deadline = time.monotonic() + 5.0
            while not (p1.is_file() and p2.is_file()) and time.monotonic() < ready_deadline:
                ev.wait(0.02)
            self.assertTrue(p1.is_file() and p2.is_file(), "分片子进程未在预期时间内启动")
            shard_pids = [int(p1.read_text().strip()), int(p2.read_text().strip())]

            t_sig = time.monotonic()
            proc.send_signal(signal.SIGINT)
            rc = proc.wait(timeout=3.0)
            dt = time.monotonic() - t_sig
            self.assertNotEqual(rc, 0)
            self.assertLess(dt, 2.0, f"父进程收到 SIGINT 后退出过慢：{dt:.2f}s")
            for spid in shard_pids:
                self.assertFalse(runner._is_pid_running(spid), f"分片进程 {spid} 成为孤儿未清理")

    def test_parallel_failfast_cancels_remaining_shards_promptly(self) -> None:
        import time

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            slow_pid_file = root / "slow.pid"
            mod_file = root / "test_ff_demo.py"
            mod_file.write_text(
                "import os, pathlib, time\n"
                "from tests.sizes import LargeTest\n"
                "class FastFail(LargeTest):\n"
                "    def test_boom(self): self.fail('first failure')\n"
                "class SlowPeer(LargeTest):\n"
                f"    def test_slow(self): pathlib.Path({str(slow_pid_file)!r}).write_text(str(os.getpid())); time.sleep(5)\n",
                encoding="utf-8",
            )
            t0 = time.monotonic()
            rc, rep = runner.run_tests(
                targets=[str(mod_file)], workers=2, failfast=True, slowest=0, verbosity=0, stream=io.StringIO(),
            )
            dt = time.monotonic() - t0
            self.assertEqual(rc, 1)
            self.assertFalse(rep["ok"])
            self.assertEqual(rep["failed"], 1)
            self.assertLess(dt, 2.5, f"--failfast 未及时取消其余分片：耗时 {dt:.2f}s")
            if slow_pid_file.is_file():
                spid = int(slow_pid_file.read_text(encoding="utf-8").strip())
                self.assertFalse(runner._is_pid_running(spid), f"慢分片进程 {spid} 未被 failfast 终止")


if __name__ == "__main__":
    unittest.main()
