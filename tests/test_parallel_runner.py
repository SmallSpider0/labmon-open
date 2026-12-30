"""测试 tests/run.py 多进程稳定分片、环境隔离与父进程守恒校验（Issue #970）。"""
from __future__ import annotations

from contextlib import contextmanager
import io
import os
import shutil
import subprocess
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from labmon.worker import osutil
from tests import run as runner
from tests.sizes import LargeTest, SmallTest
from tools.local_slot_pool import acquire_cpu_slot, child_slot_env

_ATOMIC_WRITE_SNIPPET = (
    "def _atomic_write(p, text):\n"
    "    t = p.with_suffix(p.suffix + '.tmp')\n"
    "    t.write_text(text, encoding='utf-8')\n"
    "    os.replace(t, p)\n"
)


class ParallelPartitionSmallTest(SmallTest):
    """验证分片归组确定性、LPT 均衡、守恒校验、僵尸/不可读状态判定与单分片异常隔离。"""

    def test_split_requires_explicit_opt_in_and_no_shared_fixtures(self):
        class Sample(SmallTest):
            CI_SPLIT_BY_METHOD = True

            def test_a(self): ...
            def test_b(self): ...

        cases = [Sample("test_a"), Sample("test_b")]
        self.assertEqual(len(runner.partition_cases(cases, 2)), 2)
        for name in ("setUpClass", "tearDownClass"):
            with mock.patch.object(Sample, name, classmethod(lambda cls: None)):
                with self.assertRaises(ValueError):
                    runner.partition_cases(cases, 2)
        for name in ("setUpModule", "tearDownModule"):
            with mock.patch.object(runner.sys.modules[__name__], name, lambda: None, create=True):
                with self.assertRaises(ValueError):
                    runner.partition_cases(cases, 2)

    def test_snapshot_bad_weights_and_missing_history(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "weights"
            self.assertEqual(runner.load_timings(path), {})
            for raw in ('{', '{"tests":{"a":NaN}}', '{"a":-1}', '{"a":Infinity}', '{"tests":{"a":true}}'):
                path.write_text(raw, encoding="utf-8")
                self.assertEqual(runner.load_timings(path), {})
            path.write_text('{"tests":{"a":0.1}}', encoding="utf-8")
            self.assertEqual(runner.load_timings(path), {"a": 0.1})

    def test_compact_shard_preserves_failures_and_summary(self) -> None:
        sep = "=" * 70 + "\n"
        rule = "-" * 70 + "\n"
        error = "ERROR: test_error\n" + rule + "Traceback (most recent call last):\nValueError: 出错\n"
        failure = "FAIL: test_fail\n" + rule + "Traceback (most recent call last):\nAssertionError: 失败\n"
        summary = "Ran 200 tests in 0.010s\n\nFAILED (failures=1, errors=1)"
        for count in (1, 500):
            log = "通过噪音\n" * 300 + sep + error + "\nStdout:\n" + "捕获日志\n" * count
            log += sep + failure + "\nStderr:\n失败详情\n" + rule + summary + "\n重复回显\n"
            result = runner._compact_shard_output(log)
            for block in (error, failure, summary):
                self.assertIn(block, result)
            self.assertNotIn("通过噪音", result)
            self.assertNotIn("重复回显", result)
            self.assertIn("失败详情", result)
            self.assertEqual("捕获日志" in result, count == 1)
            self.assertEqual("--no-buffer" in result, count == 500)
            self.assertLessEqual(len(result.splitlines()), 120)

    def test_compact_shard_bounds_crash_without_summary(self) -> None:
        result = runner._compact_shard_output("启动\n" + "进度\n" * 500 + "进程异常退出\n")
        self.assertIn("启动", result)
        self.assertIn("进程异常退出", result)
        self.assertIn("--no-buffer", result)
        self.assertLessEqual(len(result.splitlines()), 120)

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
        self.assertEqual((len(s1[0]), len(s1[1])), (2, 2))
        self.assertTrue(all(sh == sorted(sh) for sh in s1))
        a_ids = {runner._safe_test_id(_A("test_1")), runner._safe_test_id(_A("test_2"))}
        self.assertIn(a_ids, [set(s1[0]), set(s1[1])])

    @mock.patch.dict(os.environ, CI="", LABMON_TEST_WORKERS="")
    def test_worker_defaults_and_explicit_controls(self) -> None:
        with mock.patch.object(os, "cpu_count", return_value=10), mock.patch.object(runner, "run_tests", return_value=(0, {})) as run:
            for args, expected in (([], 6), (["--size", "small,medium"], 6), (["tests.test_pure"], 1),
                                   (["--workers", "auto"], 6), (["-j", "1"], 1), (["-j", "6"], 6)):
                runner.main(args)
                self.assertEqual(run.call_args.kwargs["workers"], expected)
            parser = runner.build_pre_pr_arg_parser()
            self.assertEqual(parser.parse_args([]).workers, 6)
            self.assertEqual(parser.parse_args(["-j", "auto"]).workers, 6)
        with mock.patch.object(os, "cpu_count", return_value=None):
            self.assertEqual(runner._worker_count("auto"), 1)

    def test_auto_workers_cpu_ci_and_override(self) -> None:
        for cpu, local in ((1, 1), (2, 1), (4, 2), (7, 5), (10, 6)):
            with mock.patch.object(os, "cpu_count", return_value=cpu):
                for ci, expected in (("", local), ("1", min(4, cpu))):
                    for value in ("", "0", "-1", "abc", "8"):
                        with mock.patch.dict(os.environ, CI=ci, LABMON_TEST_WORKERS=value):
                            self.assertEqual(runner._worker_count("auto"), 8 if value == "8" else expected)
                            self.assertEqual(runner._worker_count("3"), 3)

    def test_partition_file_size_fallback_and_history_priority(self) -> None:
        modules = {}
        cases = []
        for name in ("light_a", "light_b", "heavy"):
            module = types.ModuleType(name)
            module.__file__ = name + ".py"
            modules[name] = module
            cls = type("Case", (SmallTest,), {"__module__": name, "test_one": lambda self: None})
            cases.append(cls("test_one"))
        sizes = {"light_a.py": 1024, "light_b.py": 1024, "heavy.py": 32768}
        with mock.patch.dict(runner.sys.modules, modules), mock.patch.object(os.path, "getsize", side_effect=sizes.get):
            self.assertEqual(runner.partition_cases(cases, 2)[0], [cases[2].id()])
            history = {case.id(): cost for case, cost in zip(cases, (1, 5, 1))}
            self.assertEqual(runner.partition_cases(cases, 2, timings=history)[0], [cases[1].id()])

    def test_global_plan_uses_snapshot_and_two_disjoint_fast_runners(self):
        cases = [type(f"Sample{i}", (SmallTest,), {"test_a": lambda self: None})("test_a") for i in range(12)]
        history = {cases[0].id(): 200.0, "removed.test_old": 500}
        plan, meta = runner.ci_plan(cases, "3.11", history)
        self.assertEqual(runner.ci_plan(list(reversed(cases)), "3.11", history), (plan, meta))
        self.assertEqual(plan["fast"][0][0], [cases[0].id()])
        self.assertEqual([len(x) for x in plan["fast"]], [4, 4])
        self.assertCountEqual([tid for slots in plan["fast"] for slot in slots for tid in slot], [c.id() for c in cases])
        for v in ("3.12", "3.13"):
            old, _ = runner.ci_plan(cases, v, {})
            self.assertEqual({k: len(x) for k, x in old.items()}, {"fast": 1, "large": 1})

    def test_default_snapshot_and_explicit_override(self):
        class Sample(SmallTest):
            def test_a(self): ...

        def execute(slots, **kwargs):
            return [runner._make_shard_result(i, slot, returncode=0, report={
                "ok": True, "matched_ids": slot,
                "tests": [dict(id=tid, size="small", status="passed", duration_s=0.01) for tid in slot],
            }) for i, slot in enumerate(slots)]

        cases = [Sample("test_a")]
        with mock.patch.object(runner, "discover_tests", return_value=unittest.TestSuite(cases)), \
                mock.patch.object(runner, "_execute_parallel_shards", side_effect=execute), \
                mock.patch.object(runner, "load_timings", return_value={}) as read:
            for path in (None, "explicit.json"):
                rc, result = runner.run_tests(workers=2, timings_path=path, stream=io.StringIO())
                self.assertEqual((rc, result["selected_ids"]), (0, [cases[0].id()]))
                read.assert_called_with(path or runner.DEFAULT_TIMINGS)
            count = 2 if runner.sys.version_info[:2] == (3, 11) else 1
            rc, result = runner.run_tests(workers=4, size="small,medium", ci_suite="fast",
                                          ci_shard_count=count, stream=io.StringIO())
            self.assertEqual((rc, result["suite"], result["shard_count"]), (0, "fast", count))
            self.assertEqual(result["selected_ids"], [cases[0].id()])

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
            runner._make_shard_result(
                0, ["m.A.test_1"], returncode=0,
                report={"ok": True, "matched_ids": ["m.A.test_1"], "missing_ids": [], "tests": [{"id": "m.A.test_1"}]},
            ),
            runner._make_shard_result(
                1, ["m.B.test_1", "m.B.test_2"], returncode=0,
                report={"ok": True, "matched_ids": ["m.B.test_1", "m.B.test_2"], "missing_ids": [], "tests": [{"id": "setUpClass (m.B)", "status": "skipped"}]},
            ),
        ]
        ok, errs = runner.verify_shard_conservation(expected, cls_map, {}, shards)
        self.assertTrue(ok, f"类级 setUpClass 跳过应通过守恒校验：{errs}")

    def test_verify_conservation_rejects_extra_cross_shard_and_fake_fixtures(self) -> None:
        expected = ["m.A.test_1", "m.B.test_1", "m.B.test_2"]
        cls_map = {"m.A": ["m.A.test_1"], "m.B": ["m.B.test_1", "m.B.test_2"]}
        s0 = runner._make_shard_result(
            0, ["m.A.test_1"], returncode=0,
            report={"ok": True, "matched_ids": ["m.A.test_1"], "missing_ids": [], "tests": [{"id": "m.A.test_1", "status": "passed"}]},
        )
        cases = [
            ("unknown_extra", [{"id": "m.B.test_1", "status": "passed"}, {"id": "m.B.test_2", "status": "passed"}, {"id": "m.Ghost.test_x", "status": "passed"}], "未预期或越界"),
            ("cross_shard_exec", [{"id": "m.A.test_1", "status": "passed"}, {"id": "m.B.test_1", "status": "passed"}, {"id": "m.B.test_2", "status": "passed"}], "未预期或越界"),
            ("fake_nonfixture", [{"id": "nonfixture (m.B)", "status": "skipped"}], "未预期或越界"),
            ("teardown_cannot_cover", [{"id": "tearDownClass (m.B)", "status": "error"}], "漏跑"),
            ("setup_passed_rejected", [{"id": "setUpClass (m.B)", "status": "passed"}], "未预期或越界"),
            ("setup_overlap_direct", [{"id": "m.B.test_1", "status": "passed"}, {"id": "setUpClass (m.B)", "status": "error"}], "未预期或越界"),
        ]
        for label, s1_tests, needle in cases:
            with self.subTest(case=label):
                s1 = runner._make_shard_result(
                    1, ["m.B.test_1", "m.B.test_2"], returncode=0,
                    report={"ok": True, "matched_ids": ["m.B.test_1", "m.B.test_2"], "missing_ids": [], "tests": s1_tests},
                )
                ok, errs = runner.verify_shard_conservation(expected, cls_map, {}, [s0, s1])
                self.assertFalse(ok)
                self.assertTrue(any(needle in e for e in errs), f"case={label} errs={errs}")

    def test_verify_shard_conservation_catches_anomalies(self) -> None:
        expected = ["m.A.test_1", "m.B.test_2"]
        s0 = runner._make_shard_result(
            0, ["m.A.test_1"], returncode=0,
            report={"ok": True, "matched_ids": ["m.A.test_1"], "missing_ids": [], "tests": [{"id": "m.A.test_1"}]},
        )
        cases = [
            ("missing_report", runner._make_shard_result(1, ["m.B.test_2"], returncode=1, report=None), "缺少有效 JSON 报告"),
            ("timeout", runner._make_shard_result(1, ["m.B.test_2"], returncode=-9, timed_out=True), "执行超时"),
            ("signal_kill", runner._make_shard_result(1, ["m.B.test_2"], returncode=-9, report={"ok": False, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": []}), "信号异常终止"),
            ("rc_ok_mismatch", runner._make_shard_result(1, ["m.B.test_2"], returncode=2, report={"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": [{"id": "m.B.test_2"}]}), "退出码非零"),
            ("cleanup_error", runner._make_shard_result(1, ["m.B.test_2"], returncode=0, cleanup_error="state=unknown", report={"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": [{"id": "m.B.test_2"}]}), "进程清理失败"),
            ("spawn_error", runner._make_shard_result(1, ["m.B.test_2"], spawn_error="EACCES"), "启动或执行异常"),
            ("io_error", runner._make_shard_result(1, ["m.B.test_2"], returncode=0, io_error="log read failed", report={"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": [{"id": "m.B.test_2"}]}), "产物读取失败"),
            ("uncovered", runner._make_shard_result(1, ["m.B.test_2"], returncode=0, report={"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": []}), "漏跑"),
        ]
        for label, s1, needle in cases:
            with self.subTest(case=label):
                ok, errs = runner.verify_shard_conservation(expected, {}, {}, [s0, s1])
                self.assertFalse(ok)
                self.assertTrue(any(needle in e for e in errs), f"未命中 {needle!r}：{errs}")

    def test_pgid_state_zombie_unreadable_and_per_shard_cancel(self) -> None:
        self.assertEqual(runner._parse_proc_stat_state_and_pgrp("123 (py (sub)) Z 1 123 123 0"), ("Z", 123))
        self.assertTrue(osutil.is_dead_proc_stat("Z+"))
        self.assertTrue(osutil.is_dead_proc_stat("X"))
        self.assertFalse(osutil.is_dead_proc_stat("S+"))
        if os.name == "posix":
            with mock.patch.object(runner.os, "killpg", side_effect=PermissionError("denied")):
                self.assertEqual(runner._pgid_state(99999), "unknown")
            with mock.patch.object(runner.os, "killpg", return_value=None), \
                 mock.patch.object(runner.os.path, "isdir", return_value=False):
                bad_ps = mock.Mock(returncode=1, stdout="", stderr="ps error")
                with mock.patch.object(runner.subprocess, "run", return_value=bad_ps):
                    self.assertEqual(runner._pgid_state(99999), "unknown")
                z_ps = mock.Mock(returncode=0, stdout="Z+\n", stderr="")
                with mock.patch.object(runner.subprocess, "run", return_value=z_ps):
                    self.assertEqual(runner._pgid_state(99999), "gone")
        # B 独立超时/崩溃（cancelled=False）与 A 触发 failfast 时，B 的错误绝不被吞掉
        sh_a = runner._make_shard_result(0, ["m.A.test_1"], returncode=1, report={"ok": False, "matched_ids": ["m.A.test_1"], "missing_ids": [], "tests": [{"id": "m.A.test_1", "status": "failed"}]})
        sh_b_to = runner._make_shard_result(1, ["m.B.test_2"], returncode=-9, timed_out=True, cancelled=False)
        ok, errs = runner.verify_shard_conservation(["m.A.test_1", "m.B.test_2"], {}, {}, [sh_a, sh_b_to], failfast=True)
        self.assertFalse(ok)
        self.assertTrue(any("执行超时" in e for e in errs))
        # B 刚写完报告后被父进程取消（cancelled=True），不误报信号异常崩溃
        sh_b_c = runner._make_shard_result(1, ["m.B.test_2"], returncode=-15, cancelled=True, report={"ok": True, "matched_ids": ["m.B.test_2"], "missing_ids": [], "tests": [{"id": "m.B.test_2"}]})
        ok_c, errs_c = runner.verify_shard_conservation(["m.A.test_1", "m.B.test_2"], {}, {}, [sh_a, sh_b_c], failfast=True)
        self.assertTrue(ok_c, f"failfast 主动取消分片不应误报守恒错误：{errs_c}")

    def test_isolated_env_respects_shard_env_and_explicit_paths(self) -> None:
        state_key = "LABMON_" + "STATE"
        hosts_key = "LABMON_" + "HOSTS"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            shard_state = root / "shard_state"
            shard_hosts = root / "shard_hosts.toml"
            shard_hosts.write_text("", encoding="utf-8")
            env_patch = {runner.SHARD_ISOLATED_ENV: "1", state_key: str(shard_state), hosts_key: str(shard_hosts)}
            with mock.patch.dict(os.environ, env_patch):
                with runner.isolated_test_env(respect_shard_env=True) as got_state:
                    self.assertEqual(got_state, shard_state)
                    self.assertEqual(os.environ.get(state_key), str(shard_state))
                    self.assertEqual(os.environ.get(hosts_key), str(shard_hosts))
                with runner.isolated_test_env() as nested_state:
                    self.assertNotEqual(nested_state, shard_state)
                    self.assertTrue(nested_state.is_dir())
            self.assertTrue(shard_state.is_dir())

    def test_winjob_spawn_cleanup_guards_and_cancel_atomicity(self) -> None:
        import threading

        # 1. Windows WinJob assign 失败必须终止子进程并抛 OSError
        fake_proc = mock.Mock(pid=1234, _handle=99)
        bad_job = mock.Mock(assign=mock.Mock(return_value=False))
        with mock.patch.object(runner._osutil, "is_windows", return_value=True), \
             mock.patch.object(runner._osutil, "WinJob", return_value=bad_job), \
             mock.patch.object(runner.subprocess, "Popen", return_value=fake_proc):
            with self.assertRaisesRegex(OSError, "WinJob.assign"):
                runner._spawn_shard_process(["py"], io.BytesIO(), {})
        fake_proc.kill.assert_called_once()
        bad_job.close.assert_called_once()

        # 2. _WinJobGuard 缓存首次终止错误且不重复调底层；Windows 取消失败时不入 cancelled_shards
        fail_job = mock.Mock(terminate=mock.Mock(return_value=False))
        guard = runner._WinJobGuard(fail_job)
        ev, lock, cancelled = threading.Event(), threading.Lock(), set()
        win_proc = mock.Mock(pid=55, poll=mock.Mock(side_effect=[None, 42, 42]), wait=mock.Mock(return_value=42))
        with mock.patch.object(runner.os, "name", "nt"):
            runner._cancel_active_shards(ev, lock, {1: {"proc": win_proc, "win_job": guard, "sigterm_sent": False}}, cancelled)
            err2 = runner._terminate_process_group(win_proc, win_job=guard)
        self.assertNotIn(1, cancelled)
        self.assertIsNotNone(err2)
        self.assertEqual(fail_job.terminate.call_count, 1)

        # 3. 共享 sigterm_sent 阻止重复发 SIGTERM；已以 rc=42 退出分片不入 cancelled_shards
        ev2, cancelled2 = threading.Event(), set()
        exited = mock.Mock(pid=777, poll=mock.Mock(return_value=42))
        already_sent = mock.Mock(pid=888, poll=mock.Mock(return_value=None))
        entries = {
            1: {"proc": exited, "win_job": None, "sigterm_sent": False},
            2: {"proc": already_sent, "win_job": None, "sigterm_sent": True},
        }
        with mock.patch.object(runner.os, "name", "posix"), mock.patch.object(runner.os, "kill") as mkill:
            runner._cancel_active_shards(ev2, lock, entries, cancelled2)
        self.assertEqual(cancelled2, set())
        mkill.assert_not_called()

    def test_shard_log_read_oserror_records_io_error_and_preserves_report(self) -> None:
        with tempfile.TemporaryDirectory(prefix="labmon-ioerr-") as td:
            sdir = Path(td)
            fake_proc = mock.Mock(pid=999, wait=mock.Mock(return_value=0), poll=mock.Mock(return_value=0))
            real_read_text = Path.read_text

            def _fake_spawn(_cmd, _fh, _kw):
                (sdir / "report.json").write_text(runner.json.dumps({"ok": True, "tests": [{"id": "m.A.t1", "status": "passed"}]}), encoding="utf-8")
                return fake_proc, None

            def _boom_on_log(self_p: Path, *a, **kw) -> str:
                if self_p.name == "output.log":
                    raise PermissionError("log unreadable")
                return real_read_text(self_p, *a, **kw)

            with mock.patch.object(runner, "_spawn_shard_process", side_effect=_fake_spawn), \
                 mock.patch.object(runner, "_terminate_process_group", return_value=None), \
                 mock.patch.object(Path, "read_text", _boom_on_log):
                res = runner._run_shard_subprocess(
                    shard_index=0, shard_dir=sdir, manifest={"allowed_ids": ["m.A.t1"]},
                    disable_resources=(), worker_timeout=10.0,
                )
            self.assertIsNotNone(res["io_error"])
            self.assertIn("log unreadable", res["io_error"])
            self.assertIsInstance(res["report"], dict)
            self.assertTrue(runner._is_shard_failed(res))


@contextmanager
def _reserved_pool(slots):
    # 需要同时就绪的分片用独立池，外层始终先占一个槽。
    with tempfile.TemporaryDirectory() as root, mock.patch.dict(
        os.environ, LABMON_TEST_SLOT_POOL_DIR=root, LABMON_TEST_SLOT_POOL=str(slots), CI="", GITHUB_ACTIONS="",
    ), acquire_cpu_slot():
        yield


class ParallelRunnerLargeTest(LargeTest):
    """端到端真实子进程验证并行分片守恒、隔离、异常、取消、cwd 保留与独立会话清理。"""

    @unittest.skipUnless(os.name == "posix" and shutil.which("node"), "需要 POSIX 进程组和 Node")
    def test_page_node_reaps_tree_on_timeout_and_failure(self):
        from tests.test_pages import _node

        script = """
        const child = require("child_process").spawn(process.execPath,
          ["-e", "setTimeout(() => {}, 30000)"], {stdio: "ignore"});
        require("fs").writeFileSync(process.argv[1], process.pid + " " + child.pid);
        if (process.argv[2] === "fail") process.exit(7);
        """
        with tempfile.TemporaryDirectory() as td:
            for mode in ("timeout", "fail"):
                pid_file = Path(td, mode)
                args = ["-e", script, str(pid_file), mode]
                with self.subTest(mode=mode):
                    if mode == "timeout":
                        with self.assertRaises(subprocess.TimeoutExpired):
                            _node(args, timeout=1)
                    else:
                        self.assertEqual(_node(args).returncode, 7)
                    parent, child = map(int, pid_file.read_text().split())
                    self.assertEqual(runner._pgid_state(parent), "gone")
                    self.assertFalse(runner._is_pid_running(child))
                    with self.assertRaises(ChildProcessError):
                        os.waitpid(parent, os.WNOHANG)

    @unittest.skipUnless(shutil.which("node"), "需要 Node")
    def test_page_worker_count_and_ledger(self):
        import json
        from tests.test_pages import _node

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ):
            root = Path(td)
            entry = root / "check_parallel.js"
            shutil.copyfile(runner.ROOT / "tests/pages/check_parallel.js", entry)
            rows = [dict(g=g, n="断言") for g in "abcd"]
            (root / "ledger.json").write_text(json.dumps(dict(tests=rows)), encoding="utf-8")
            (root / "check.js").write_text("""
                const groups = process.argv.slice(3);
                const rows = require("./ledger.json").tests
                  .filter(r => !groups.length || groups.includes(r.g))
                  .map(r => ({...r, ok: true, pid: process.pid, main: require.main === module}));
                if (process.argv[2] === "missing") rows.pop();
                if (require.main === module) process.stdout.write(JSON.stringify(rows));
                else module.exports = Promise.resolve(rows);
            """, encoding="utf-8")
            for value, count in ((None, 1), ("1", 1), ("2", 2), ("3", 3), ("99", 4)):
                with self.subTest(value=value):
                    os.environ.pop("LABMON_PAGES_WORKERS", None)
                    if value is not None:
                        os.environ["LABMON_PAGES_WORKERS"] = value
                    result = _node([entry, "complete"])
                    self.assertEqual(result.returncode, 0, result.stderr)
                    batch = json.loads(result.stdout)
                    self.assertCountEqual([r["g"] for r in batch], list("abcd"))
                    self.assertEqual(len({r["pid"] for r in batch}), count)
                    self.assertEqual({r["main"] for r in batch}, {count > 1})
                    if value in ("1", "3"):
                        missing = _node([entry, "missing"])
                        self.assertNotEqual(missing.returncode, 0)
                        self.assertIn("缺少页面断言", missing.stderr)
            for value in ("", "0", "-1", "1.5", "abc"):
                os.environ["LABMON_PAGES_WORKERS"] = value
                result = _node([entry, "complete"])
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("LABMON_PAGES_WORKERS 必须为正整数", result.stderr)

    def test_page_group_conservation(self):
        if not shutil.which("node"):
            self.skipTest("缺少 Node")
        script = """
        const {partition, collect} = require("./tests/pages/check_parallel.js");
        const assert = require("node:assert/strict");
        const rows = ["a","b","c"].map(g => ({g, n: "one", ok: true}));
        const lanes = partition(rows, 2);
        const run = groups => rows.filter(r => groups.includes(r.g));
        (async () => {
          assert.equal((await collect(rows, lanes, run)).length, 3);
          await assert.rejects(collect(rows, lanes.slice(1), run));
          await assert.rejects(collect(rows, [...lanes, lanes[0]], run));
          await assert.rejects(collect(rows, lanes, () => []));
          await assert.rejects(collect(rows, lanes, groups => [...run(groups), ...run(groups)]));
          await assert.rejects(collect(rows, lanes, () => rows));
          await assert.rejects(collect(rows, lanes, () => { throw Error("exit 1"); }), /exit 1/);
        })().catch(err => { console.error(err); process.exitCode = 1; });
        """
        subprocess.run(["node", "-e", script], cwd=runner.ROOT, check=True, timeout=10)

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
                rc2, r2 = runner.run_tests(targets=[str(mod_file)], workers=2, worker_timeout=15.0, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual((rc1, rc2), (0, 0))
            self.assertEqual(set(r1["selected_ids"]), set(r2["selected_ids"]))
            self.assertEqual({x["id"] for x in r1["tests"]}, {x["id"] for x in r2["tests"]})
            self.assertEqual((r2["skipped"], r2["passed"]), (1, 4))
            self.assertTrue(r2["parallel"]["conservation_ok"])
            self.assertEqual({f["worker"] for f in r2["fixture_timings"]}, {0, 1})
            self.assertEqual(r1["discovered_ids_digest"], r2["discovered_ids_digest"])
            rows = [line.split("|") for line in probe_log.read_text(encoding="utf-8").splitlines() if line]
            self.assertGreaterEqual(len({r[2] for r in rows}), 2)
            self.assertGreaterEqual(len({r[3] for r in rows}), 2)

    def test_parallel_preserves_loader_error_subtest_and_non_failfast_spawn_error(self) -> None:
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
            (root / "test_broken_import.py").write_text("import nonexistent_pkg_for_loader_error_970\n", encoding="utf-8")
            rc, rep = runner.run_tests(targets=[str(root)], workers=2, worker_timeout=15.0, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual((rc, rep["ok"], rep["failed"], rep["errors"], rep["subtest_failures"]), (1, False, 1, 1, 1))

            # 非 failfast 单片启动异常不得取消同伴或丢失总报告
            ok_mod = root / "test_two_ok.py"
            ok_mod.write_text(
                "from tests.sizes import SmallTest\n"
                "class A(SmallTest):\n    def test_1(self): self.assertTrue(True)\n"
                "class B(SmallTest):\n    def test_2(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            real_sub = runner._run_shard_subprocess
            def _flaky_spawn(**kw):
                if kw["shard_index"] == 0:
                    raise OSError("simulated spawn failure")
                return real_sub(**kw)
            rep_file = root / "out.json"
            with mock.patch.object(runner, "_run_shard_subprocess", side_effect=_flaky_spawn):
                rc2, rep2 = runner.run_tests(
                    targets=[str(ok_mod)], workers=2, worker_timeout=15.0, report_path=rep_file, slowest=0, verbosity=0, stream=io.StringIO(),
                )
            self.assertEqual((rc2, rep2["ok"], rep2["passed"]), (1, False, 1))
            self.assertTrue(rep_file.is_file())
            self.assertTrue(any("启动或执行异常" in e for e in rep2["parallel"]["shard_errors"]))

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
            rc_c, rep_c = runner.run_tests(targets=[str(crash_mod)], workers=2, worker_timeout=15.0, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual((rc_c, rep_c["ok"], rep_c["parallel"]["conservation_ok"]), (1, False, False))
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
            self.assertEqual((rc_t, rep_t["ok"]), (1, False))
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
                "import os, pathlib, subprocess, sys\nfrom tests.sizes import LargeTest\n"
                "class Bg(LargeTest):\n"
                "    def test_spawn_stubborn(self):\n"
                "        code = (\n"
                "            'import os, pathlib, signal, sys, time; '\n"
                "            'signal.signal(signal.SIGTERM, signal.SIG_IGN); '\n"
                "            'p = pathlib.Path(sys.argv[1]); t = p.with_suffix(\".tmp\"); '\n"
                "            't.write_text(str(os.getpid())); os.replace(t, p); time.sleep(30)'\n"
                "        )\n"
                f"        p = pathlib.Path({str(pid_file)!r})\n"
                "        subprocess.Popen([sys.executable, '-c', code, str(p)])\n"
                "        dl = __import__('time').monotonic() + 5.0\n"
                "        while not p.is_file() and __import__('time').monotonic() < dl:\n"
                "            __import__('threading').Event().wait(0.02)\n"
                "        self.assertTrue(p.is_file())\n",
                encoding="utf-8",
            )
            rc, rep = runner.run_tests(targets=[str(mod_file)], workers=2, worker_timeout=15.0, slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual((rc, rep["ok"]), (0, True))
            bg_pid = int(pid_file.read_text(encoding="utf-8").strip())
            deadline = time.monotonic() + 2.0
            ev = threading.Event()
            while runner._is_pid_running(bg_pid) and time.monotonic() < deadline:
                ev.wait(0.02)
            self.assertFalse(runner._is_pid_running(bg_pid), f"忽略 SIGTERM 的后代进程 {bg_pid} 仍存活")

    def test_parallel_relative_target_and_cwd_preserved_outside_repo(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "fixture.txt").write_text("ok-cwd-970", encoding="utf-8")
            sub = root / "sub"
            sub.mkdir()
            (sub / "test_rel_cwd.py").write_text(
                "import pathlib\nfrom tests.sizes import SmallTest\n"
                "class R1(SmallTest):\n    def test_a(self): self.assertEqual(pathlib.Path('fixture.txt').read_text(), 'ok-cwd-970')\n"
                "class R2(SmallTest):\n    def test_b(self): self.assertEqual(pathlib.Path('fixture.txt').read_text(), 'ok-cwd-970')\n",
                encoding="utf-8",
            )
            orig_cwd = os.getcwd()
            try:
                os.chdir(root)
                rc1, r1 = runner.run_tests(targets=["sub/test_rel_cwd.py"], workers=1, slowest=0, verbosity=0, stream=io.StringIO())
                rc2, r2 = runner.run_tests(targets=["sub/test_rel_cwd.py"], workers=2, worker_timeout=15.0, slowest=0, verbosity=0, stream=io.StringIO())
            finally:
                os.chdir(orig_cwd)
            self.assertEqual((rc1, rc2, r1["passed"], r2["passed"]), (0, 0, 2, 2))
            self.assertTrue(r2["parallel"]["conservation_ok"])
            self.assertEqual({f["worker"] for f in r2["fixture_timings"]}, {0, 1})
            self.assertEqual(r1["discovered_ids_digest"], r2["discovered_ids_digest"])

    def test_parallel_sigint_terminates_all_shards_promptly(self) -> None:
        for slots in (1, 2):
            with self.subTest(slots=slots), _reserved_pool(slots):
                self._interrupt_shards(slots)

    def _interrupt_shards(self, slots):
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
                "import os, pathlib, time\nfrom tests.sizes import LargeTest\n"
                + _ATOMIC_WRITE_SNIPPET
                + f"class S1(LargeTest):\n    def test_a(self): _atomic_write(pathlib.Path({str(p1)!r}), str(os.getpid())); time.sleep(6)\n"
                + f"class S2(LargeTest):\n    def test_b(self): _atomic_write(pathlib.Path({str(p2)!r}), str(os.getpid())); time.sleep(6)\n",
                encoding="utf-8",
            )
            proc = subprocess.Popen(
                [sys.executable, str(Path(runner.__file__).resolve()), str(mod_file), "--workers", "2", "--worker-timeout", "15", "--slowest", "0", "-q"],
                env=child_slot_env(os.environ), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            self.addCleanup(lambda: (proc.kill(), proc.wait(timeout=2)) if proc.poll() is None else None)
            ev, dl = threading.Event(), time.monotonic() + 8.0
            paths = (p1, p2)
            while sum(p.is_file() for p in paths) < slots and time.monotonic() < dl:
                ev.wait(0.02)
            shard_pids = [int(p.read_text().strip()) for p in paths if p.is_file()]
            self.assertEqual(len(shard_pids), slots, "分片子进程未及时就绪")
            proc.send_signal(signal.SIGINT)
            rc = proc.wait(timeout=5.0)
            self.assertNotEqual(rc, 0)
            self.assertEqual(sum(p.is_file() for p in paths), slots)
            for spid in shard_pids:
                self.assertFalse(runner._is_pid_running(spid), f"分片进程 {spid} 成为孤儿未清理")

    def test_parallel_failfast_runs_addcleanup_for_independent_session_child(self) -> None:
        if os.name != "posix":
            self.skipTest("独立会话进程 addCleanup 清理测试仅适用于 POSIX")
        with _reserved_pool(2), tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sess_pid_f, done_f = root / "sess.pid", root / "slow.done"
            mod_file = root / "test_ff_sess.py"
            mod_file.write_text(
                "import os, pathlib, signal, subprocess, sys, threading, time\nfrom tests.sizes import LargeTest\n"
                + _ATOMIC_WRITE_SNIPPET
                + "class SlowSession(LargeTest):\n"
                "    def test_slow_with_session_child(self):\n"
                "        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True)\n"
                "        def _cleanup():\n"
                "            try: os.killpg(p.pid, signal.SIGKILL)\n"
                "            except OSError: pass\n"
                "            try: p.wait(timeout=2)\n"
                "            except Exception: pass\n"
                "        self.addCleanup(_cleanup)\n"
                f"        _atomic_write(pathlib.Path({str(sess_pid_f)!r}), str(p.pid))\n"
                "        time.sleep(10)\n"
                f"        _atomic_write(pathlib.Path({str(done_f)!r}), 'done')\n"
                "class FastFail(LargeTest):\n"
                "    def test_boom_after_ready(self):\n"
                f"        ready, dl = pathlib.Path({str(sess_pid_f)!r}), time.monotonic() + 8.0\n"
                "        while not ready.is_file() and time.monotonic() < dl:\n"
                "            threading.Event().wait(0.02)\n"
                "        self.assertTrue(ready.is_file())\n"
                "        self.fail('trigger failfast')\n",
                encoding="utf-8",
            )
            rc, rep = runner.run_tests(
                targets=[str(mod_file)], workers=2, failfast=True, worker_timeout=15.0, slowest=0, verbosity=0, stream=io.StringIO(),
            )
            self.assertEqual((rc, rep["ok"], rep["failed"]), (1, False, 1))
            self.assertFalse(done_f.is_file(), "慢分片应在完成前被 failfast 取消")
            sess_pid = int(sess_pid_f.read_text(encoding="utf-8").strip())
            self.assertFalse(runner._is_pid_running(sess_pid), f"独立会话子进程 {sess_pid} 未被 addCleanup 回收")


if __name__ == "__main__":
    unittest.main()
