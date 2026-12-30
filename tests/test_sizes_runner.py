"""测试三尺寸基类（tests/sizes.py）、零依赖运行器（tests/run.py）与套件棘轮 AST 扫描器单测（Part of #897 T1）。"""
from __future__ import annotations

import ast
import contextlib
import http.server
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from tests import run as runner
from tests import sizes
from tests import test_suite_ratchet as ratchet


def _run_case(cls: type[unittest.TestCase], method_name: str) -> unittest.TestResult:
    res = unittest.TestResult()
    cls(method_name).run(res)
    return res


class SmallTestGuardsTest(sizes.SmallTest):
    """验证 SmallTest 资源硬门控、嵌套恢复、截止时间与 REQUIRES 资源标签门控。"""

    def test_blocks_sleep_subprocess_socket_and_thread(self) -> None:
        # 1. time.sleep 被拦截（通过属性引用调用，避免触发 AST time.sleep 棘轮）
        sleep_fn = time.sleep
        with self.assertRaisesRegex(AssertionError, "SmallTest 禁止调用 time.sleep"):
            sleep_fn(0.01)

        # 2. subprocess.Popen / run 被拦截
        with self.assertRaisesRegex(AssertionError, "subprocess.Popen"):
            subprocess.Popen([sys.executable, "-c", "pass"])
        with self.assertRaisesRegex(AssertionError, "subprocess.run"):
            subprocess.run([sys.executable, "-c", "pass"], check=False)

        # 3. socket.connect / connect_ex 均被拦截（即便是 127.0.0.1）
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        with self.assertRaisesRegex(AssertionError, "socket.connect"):
            sock.connect(("127.0.0.1", 9))
        with self.assertRaisesRegex(AssertionError, "socket.connect"):
            sock.connect_ex(("127.0.0.1", 9))

        # 4. threading.Thread.start 被拦截
        th = threading.Thread(target=lambda: None)
        with self.assertRaisesRegex(AssertionError, "threading.Thread.start"):
            th.start()

    def test_guards_apply_without_super_setup_and_restore_cleanly(self) -> None:
        class _NoSuperSmall(sizes.SmallTest):
            def setUp(self) -> None:
                self.custom_flag = True

            def test_still_guarded(self) -> None:
                self.assertTrue(self.custom_flag)
                with self.assertRaises(AssertionError):
                    subprocess.run(["echo", "hi"], check=False)

        before_run = subprocess.run
        res = _run_case(_NoSuperSmall, "test_still_guarded")
        self.assertTrue(res.wasSuccessful(), f"意外失败：{res.failures} {res.errors}")
        self.assertIs(subprocess.run, before_run)

    def test_deadline_exceeded_fails_with_case_name(self) -> None:
        class _SlowSmall(sizes.SmallTest):
            TEST_DEADLINE_S = 0.02

            def test_busy_wait_exceeds_deadline(self) -> None:
                end = time.monotonic() + 0.05
                while time.monotonic() < end:
                    pass

        res = _run_case(_SlowSmall, "test_busy_wait_exceeds_deadline")
        self.assertEqual(len(res.failures), 1)
        tb = res.failures[0][1]
        self.assertIn("test_busy_wait_exceeds_deadline", tb)
        self.assertIn("超出 small 尺寸截止时间", tb)

    def test_requires_skips_when_resource_disabled(self) -> None:
        executed: list[bool] = []

        class _NeedNodeLarge(sizes.LargeTest):
            REQUIRES = frozenset({"node"})

            def test_should_skip(self) -> None:
                executed.append(True)

        with mock.patch.dict(os.environ, {sizes.DISABLE_RESOURCES_ENV: "node"}):
            res = _run_case(_NeedNodeLarge, "test_should_skip")
        self.assertEqual(len(res.skipped), 1)
        self.assertIn("node", res.skipped[0][1])
        self.assertEqual(executed, [])

    def test_requires_skips_before_setup_class(self) -> None:
        events: list[str] = []

        class _WithSetUpClass(sizes.LargeTest):
            REQUIRES = frozenset({"bash"})

            @classmethod
            def setUpClass(cls) -> None:
                events.append("setUpClass")

            def test_body(self) -> None:
                events.append("body")

        with mock.patch.dict(os.environ, {sizes.DISABLE_RESOURCES_ENV: "bash"}):
            res = unittest.TestResult()
            unittest.TestSuite([_WithSetUpClass("test_body")]).run(res)
        self.assertEqual(len(res.skipped), 1)
        self.assertIn("bash", res.skipped[0][1])
        self.assertEqual(res.errors, [])
        self.assertEqual(events, [])

    def test_loopback_address_classification(self) -> None:
        cases = [
            (("127.0.0.1", 8080), True),
            (("127.0.1.9", 80), True),
            (("::1", 8080, 0, 0), True),
            (("::1%lo0", 8080, 0, 0), True),
            (("::ffff:127.0.0.1", 8080, 0, 0), True),
            (("localhost", 8000), True),
            (("LOCALHOST", 8000), True),
            (("", 8000), True),
            ("/tmp/local.sock", True),
            (b"/tmp/local.sock", True),
            (("example.com", 443), False),
            (("8.8.8.8", 53), False),
            (("10.0.0.1", 8080), False),
            (("2001:db8::1", 443, 0, 0), False),
        ]
        for addr, expected in cases:
            with self.subTest(addr=addr):
                self.assertEqual(sizes.is_loopback_address(addr), expected)

    def test_check_requires_table(self) -> None:
        self.assertIsNone(sizes.check_requires((), disabled=()))
        self.assertIsNotNone(sizes.check_requires(("node",), disabled=("node",)))
        self.assertIsNotNone(sizes.check_requires(("subprocess",), disabled=("subprocess",)))
        self.assertIsNone(sizes.check_requires(("subprocess",), disabled=()))
        with mock.patch.object(sizes.shutil, "which", return_value=None):
            self.assertIn("node", sizes.check_requires(("node",), disabled=()) or "")
        with mock.patch.object(sizes.shutil, "which", return_value="/usr/bin/node"):
            self.assertIsNone(sizes.check_requires(("node",), disabled=()))

    def test_scale_timeout_only_relaxes(self) -> None:
        with mock.patch.dict(os.environ, {sizes.DEADLINE_SCALE_ENV: ""}):
            self.assertEqual(sizes.scale_timeout(120), 120.0)
            self.assertEqual(self.perf_limit(120), 120.0)
        with mock.patch.dict(os.environ, {sizes.DEADLINE_SCALE_ENV: "2.5"}):
            self.assertEqual(sizes.scale_timeout(120), 300.0)
            self.assertEqual(self.perf_limit(30), 75.0)
        with mock.patch.dict(os.environ, {sizes.DEADLINE_SCALE_ENV: "0.5"}):
            self.assertEqual(sizes.scale_timeout(120), 120.0)
            self.assertEqual(self.perf_limit(120), 120.0)
        with mock.patch.dict(os.environ, {sizes.DEADLINE_SCALE_ENV: "bad"}):
            self.assertEqual(sizes.scale_timeout(30), 30.0)


class MediumTestGuardsTest(sizes.MediumTest):
    """验证 MediumTest 允许本机回环 HTTP 与线程，但禁止子进程与对外网络连接。"""

    def test_allows_local_http_and_threads(self) -> None:
        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                body = b"pong"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args) -> None:  # noqa: A002
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.addCleanup(srv.server_close)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self.addCleanup(lambda: (srv.shutdown(), th.join(timeout=2.0)))

        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(f"http://127.0.0.1:{port}/ping", timeout=3) as resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"pong")

    def test_blocks_subprocess_and_external_socket(self) -> None:
        with self.assertRaisesRegex(AssertionError, "MediumTest 禁止启动子进程"):
            subprocess.Popen([sys.executable, "-c", "pass"])
        with self.assertRaisesRegex(AssertionError, "MediumTest 禁止启动子进程"):
            subprocess.run([sys.executable, "-c", "pass"], check=False)

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.addCleanup(sock.close)
        with self.assertRaisesRegex(AssertionError, "MediumTest 禁止对外网络连接"):
            sock.connect(("example.com", 80))
        with self.assertRaisesRegex(AssertionError, "MediumTest 禁止对外网络连接"):
            sock.connect_ex(("8.8.8.8", 443))

    def test_medium_deadline_exceeded_fails_with_case_name(self) -> None:
        class _SlowMedium(sizes.MediumTest):
            TEST_DEADLINE_S = 0.02

            def test_exceeds_medium_deadline(self) -> None:
                end = time.monotonic() + 0.05
                while time.monotonic() < end:
                    pass

        err_buf = io.StringIO()
        with mock.patch.object(sizes.sys, "stderr", err_buf):
            res = _run_case(_SlowMedium, "test_exceeds_medium_deadline")
        self.assertEqual(len(res.failures), 1)
        self.assertIn("test_exceeds_medium_deadline", res.failures[0][1])
        self.assertIn("超出 medium 尺寸截止时间", res.failures[0][1])

    def test_teardown_and_cleanup_exceeding_deadline_fail(self) -> None:
        def _busy_wait(sec: float) -> None:
            end = time.monotonic() + sec
            while time.monotonic() < end:
                pass

        class _SlowTearDown(sizes.MediumTest):
            TEST_DEADLINE_S = 0.01

            def test_fast_body(self) -> None:
                self.assertTrue(True)

            def tearDown(self) -> None:
                _busy_wait(0.04)

        class _SlowCleanup(sizes.MediumTest):
            TEST_DEADLINE_S = 0.01

            def test_fast_body_slow_cleanup(self) -> None:
                self.addCleanup(_busy_wait, 0.04)

        for cls, name in ((_SlowTearDown, "test_fast_body"), (_SlowCleanup, "test_fast_body_slow_cleanup")):
            with self.subTest(case=name), mock.patch.object(sizes.sys, "stderr", io.StringIO()):
                res = _run_case(cls, name)
            self.assertEqual(len(res.failures), 1)
            self.assertIn(name, res.failures[0][1])
            self.assertIn("含清理阶段", res.failures[0][1])
            self.assertIn("超出 medium 尺寸截止时间", res.failures[0][1])

    def test_cold_worker_subdir_discovery(self) -> None:
        # 冷导入整个 tests/worker 子包放进 MediumTest（15s 预算），避免慢机冷跑撞上 SmallTest 2s 线
        worker_suite = runner.discover_tests(["tests/worker"])
        self.assertGreater(worker_suite.countTestCases(), 0)


class RunnerBehaviorTest(sizes.SmallTest):
    """验证 tests/run.py 的尺寸解析、过滤、报告写出、Markdown 摘要与环境隔离。"""

    def test_buffer_keeps_only_failed_output_and_respects_redirects(self) -> None:
        from labmon import service

        class Sample(sizes.SmallTest):
            def test_pass(self) -> None:
                print("通过标准输出")
                print("通过错误输出", file=sys.stderr)
                with contextlib.redirect_stdout(io.StringIO()) as captured:
                    service.log("显式捕获")
                self.assertIn("显式捕获", captured.getvalue())

            def test_fail(self) -> None:
                print("失败标准输出")
                print("失败错误输出", file=sys.stderr)
                self.fail("合成失败")

        for options in ([], ["--no-buffer"]):
            out, err, report = io.StringIO(), io.StringIO(), io.StringIO()
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(Sample)
            with mock.patch.object(runner, "discover_tests", return_value=suite), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                self.assertEqual(runner.main(["-j", "1", *options], stream=report), 1)
            combined = out.getvalue() + err.getvalue() + report.getvalue()
            self.assertEqual("通过标准输出" in combined, bool(options))
            self.assertEqual("通过错误输出" in combined, bool(options))
            self.assertNotIn("显式捕获", combined)
            self.assertIn("失败标准输出", combined)
            self.assertIn("失败错误输出", combined)
            self.assertIn("FAILED (failures=1)", report.getvalue())

    def test_parse_size_spec(self) -> None:
        self.assertEqual(runner.parse_size_spec("all"), (True, frozenset(sizes.VALID_SIZES)))
        self.assertEqual(runner.parse_size_spec("small"), (False, frozenset({"small"})))
        self.assertEqual(runner.parse_size_spec(" Small , Medium "), (False, frozenset({"small", "medium"})))
        self.assertEqual(runner.parse_size_spec("small,all"), (True, frozenset(sizes.VALID_SIZES)))
        for bad in ("tiny", "small,huge"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                runner.parse_size_spec(bad)

    def test_filter_suite_sizes_and_loader_errors(self) -> None:
        class _S(sizes.SmallTest):
            def test_a(self) -> None: ...

        class _M(sizes.MediumTest):
            def test_b(self) -> None: ...

        class _U(unittest.TestCase):
            def test_c(self) -> None: ...

        failed = unittest.TestLoader().loadTestsFromName("tests._missing_runner_fixture")
        raw = unittest.TestSuite([_S("test_a"), _M("test_b"), _U("test_c"), failed])

        s_all, drop_all = runner.filter_suite(raw, is_all=True, sizes=frozenset(sizes.VALID_SIZES))
        self.assertEqual(s_all.countTestCases(), 4)
        self.assertEqual(drop_all, 0)

        s_small, drop_small = runner.filter_suite(raw, is_all=False, sizes=frozenset({"small"}))
        self.assertEqual(s_small.countTestCases(), 2)  # _S + _FailedTest
        self.assertEqual(drop_small, 2)

        s_inc, drop_inc = runner.filter_suite(
            raw, is_all=False, sizes=frozenset({"small"}), include_unclassified=True,
        )
        self.assertEqual(s_inc.countTestCases(), 3)  # _S + _U + _FailedTest
        self.assertEqual(drop_inc, 1)

    def test_fixture_timings_cover_module_and_class_once(self):
        with tempfile.TemporaryDirectory() as td:
            mod = Path(td) / "test_fixture_clock.py"
            mod.write_text(
                "from tests.sizes import SmallTest\n"
                "def setUpModule(): pass\n"
                "def tearDownModule(): pass\n"
                "class Demo(SmallTest):\n"
                "    @classmethod\n    def setUpClass(cls): pass\n"
                "    @classmethod\n    def tearDownClass(cls): pass\n"
                "    def test_one(self): pass\n    def test_two(self): pass\n", encoding="utf-8")
            rc, report = runner.run_tests([str(mod)], stream=io.StringIO())
            self.assertEqual(rc, 0)
            self.assertEqual(report["schema_version"], 2)
            fixtures = report["fixture_timings"]
            self.assertEqual([r["id"].split()[0] for r in fixtures],
                             ["setUpModule", "setUpClass", "tearDownClass", "tearDownModule"])
            self.assertTrue(all(r["duration_s"] >= 0 for r in fixtures))

    def test_run_tests_outputs_report_and_summary_md(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sample = root / "test_sample_mod.py"
            sample.write_text(
                "import unittest\n"
                "from tests.sizes import SmallTest, MediumTest\n"
                "class DemoSmall(SmallTest):\n"
                "    def test_ok(self):\n"
                "        self.assertEqual(1 + 1, 2)\n"
                "class DemoMedium(MediumTest):\n"
                "    def test_m(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            rep_path = root / "out" / "report.json"
            md_path = root / "out" / "summary.md"
            buf = io.StringIO()
            rc, rep = runner.run_tests(
                targets=[str(sample)],
                size="small",
                slowest=5,
                report_path=rep_path,
                summary_md_path=md_path,
                verbosity=0,
                stream=buf,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(rep["total"], 1)
            self.assertEqual(rep["filtered_out"], 1)
            self.assertEqual(rep["discovered_total"], 2)
            self.assertEqual(rep["selected_total"], 1)
            self.assertEqual(len(rep["selected_ids"]), 1)
            self.assertIn("DemoSmall.test_ok", rep["selected_ids"][0])
            self.assertEqual(rep["sizes"]["small"]["count"], 1)
            self.assertEqual(rep["sizes"]["medium"]["count"], 0)
            self.assertIn("最慢的 1 项用例", buf.getvalue())
            raw_json = rep_path.read_bytes()
            self.assertNotIn(b"\r\n", raw_json)
            loaded = json.loads(raw_json.decode("utf-8"))
            self.assertEqual(loaded["passed"], 1)
            md = md_path.read_text(encoding="utf-8")
            self.assertIn("## 测试报告（PASS | `--size small`）", md)
            self.assertIn("DemoSmall.test_ok", md)
            # 默认不传 --report 时不向仓库 tests/ 目录写 .report.json
            default_report = runner.TESTS_DIR / ".report.json"
            self.assertFalse(default_report.exists())
            rc2, _ = runner.run_tests(targets=[str(sample)], size="small", slowest=0, verbosity=0, stream=io.StringIO())
            self.assertEqual(rc2, 0)
            self.assertFalse(default_report.exists())

    def test_isolated_env_sets_and_restores(self) -> None:
        state_key = "LABMON_" + "STATE"
        hosts_key = "LABMON_" + "HOSTS"
        before_state = os.environ.get(state_key)
        before_hosts = os.environ.get(hosts_key)
        with runner.isolated_test_env(disable_resources=("node",)) as tmp_state:
            self.assertTrue(tmp_state.is_dir())
            self.assertEqual(os.environ.get(state_key), str(tmp_state))
            self.assertEqual(os.environ.get(hosts_key), runner.NO_HOSTS_PATH)
            self.assertEqual(os.environ.get("LABMON_NO_NOTIFY"), "1")
            self.assertEqual(os.environ.get("LABMON_NO_KEYCHAIN"), "1")
            self.assertEqual(os.environ.get("LABMON_LAN"), "off")
            self.assertIn("node", os.environ.get(sizes.DISABLE_RESOURCES_ENV, ""))
        self.assertFalse(tmp_state.exists())
        self.assertEqual(os.environ.get(state_key), before_state)
        self.assertEqual(os.environ.get(hosts_key), before_hosts)

    def test_discover_dir_without_init_py(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "test_alpha.py").write_text(
                "from tests.sizes import SmallTest\n"
                "class A(SmallTest):\n"
                "    def test_one(self): self.assertTrue(True)\n",
                encoding="utf-8",
            )
            suite = runner.discover_tests([str(root)])
            self.assertEqual(suite.countTestCases(), 1)

    def test_report_records_class_level_skip_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            skip_mod = root / "test_cls_skip_mod.py"
            skip_mod.write_text(
                "from tests.sizes import LargeTest\n"
                "class NeedNodeCase(LargeTest):\n"
                "    REQUIRES = frozenset({'node'})\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        raise AssertionError('should not run')\n"
                "    def test_x(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            rep_file = root / "skip_report.json"
            rc, rep = runner.run_tests(
                targets=[str(skip_mod)],
                size="all",
                slowest=0,
                report_path=rep_file,
                disable_resources=("node",),
                verbosity=0,
                stream=io.StringIO(),
            )
            self.assertEqual(rc, 0)
            self.assertEqual(rep["total"], 1)
            self.assertEqual(rep["skipped"], 1)
            self.assertEqual(len(rep["tests"]), 1)
            self.assertEqual(rep["tests"][0]["size"], "large")
            self.assertEqual(rep["sizes"]["large"]["count"], 1)
            self.assertIn("node", rep["tests"][0].get("reason", ""))
            disk_rep = json.loads(rep_file.read_text(encoding="utf-8"))
            self.assertEqual(disk_rep["total"], 1)

            err_mod = root / "test_cls_err_mod.py"
            err_mod.write_text(
                "from tests.sizes import MediumTest\n"
                "class BrokenClass(MediumTest):\n"
                "    @classmethod\n"
                "    def setUpClass(cls):\n"
                "        raise RuntimeError('init boom')\n"
                "    def test_y(self):\n"
                "        self.assertTrue(True)\n",
                encoding="utf-8",
            )
            rc2, rep2 = runner.run_tests(
                targets=[str(err_mod)],
                size="all",
                slowest=0,
                verbosity=0,
                stream=io.StringIO(),
            )
            self.assertEqual(rc2, 1)
            self.assertEqual(rep2["total"], 1)
            self.assertEqual(rep2["errors"], 1)
            self.assertEqual(len(rep2["tests"]), 1)
            self.assertEqual(rep2["tests"][0]["size"], "medium")
            self.assertEqual(rep2["sizes"]["medium"]["count"], 1)

    def test_report_merges_subtest_failures_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod = Path(td) / "test_subtests_mod.py"
            mod.write_text(
                "from tests.sizes import SmallTest\n"
                "class SubCase(SmallTest):\n"
                "    def test_two_failures(self):\n"
                "        for i in (1, 2):\n"
                "            with self.subTest(i=i):\n"
                "                self.fail(f'bad {i}')\n"
                "    def test_failure_and_error(self):\n"
                "        with self.subTest(kind='fail'):\n"
                "            self.fail('sub fail')\n"
                "        with self.subTest(kind='err'):\n"
                "            raise RuntimeError('sub boom')\n"
                "    def test_all_pass(self):\n"
                "        for i in (1, 2):\n"
                "            with self.subTest(i=i):\n"
                "                self.assertTrue(True)\n"
                "    def test_sub_skip(self):\n"
                "        for i in (1, 2):\n"
                "            with self.subTest(i=i):\n"
                "                if i == 1:\n"
                "                    self.skipTest('skip one')\n"
                "                self.assertTrue(True)\n",
                encoding="utf-8",
            )
            rc, rep = runner.run_tests(
                targets=[str(mod)],
                size="small",
                slowest=0,
                verbosity=0,
                stream=io.StringIO(),
            )
            self.assertEqual(rc, 1)
            self.assertEqual(rep["total"], 4)
            self.assertEqual(rep["passed"], 1)
            self.assertEqual(rep["failed"], 1)
            self.assertEqual(rep["errors"], 1)
            self.assertEqual(rep["skipped"], 1)
            self.assertEqual(rep["subtest_failures"], 3)
            self.assertEqual(rep["subtest_errors"], 1)
            by_name = {r["id"].rsplit(".", 1)[-1]: r["status"] for r in rep["tests"]}
            self.assertEqual(
                by_name,
                {
                    "test_two_failures": "failed",
                    "test_failure_and_error": "error",
                    "test_all_pass": "passed",
                    "test_sub_skip": "skipped",
                },
            )
            self.assertNotIn("unknown", by_name.values())
            self.assertEqual(rep["sizes"]["small"]["count"], 4)
            self.assertEqual(rep["sizes"]["unclassified"]["count"], 0)

    def test_report_discovery_fields_preserved_on_setupclass_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            mod = Path(td) / "test_cls_skip_multi.py"
            mod.write_text(
                "import unittest\n"
                "from tests.sizes import LargeTest, SmallTest\n"
                "class S(SmallTest):\n"
                "    def test_s(self): self.assertTrue(True)\n"
                "class SkippedMulti(LargeTest):\n"
                "    @classmethod\n"
                "    def setUpClass(cls): raise unittest.SkipTest('skip cls')\n"
                "    def test_a(self): self.fail('nope')\n"
                "    def test_b(self): self.fail('nope')\n",
                encoding="utf-8",
            )
            rc, rep = runner.run_tests(
                targets=[str(mod)], size="large", slowest=0, verbosity=0, stream=io.StringIO(),
            )
            self.assertEqual(rc, 0)
            self.assertEqual(rep["discovered_total"], 3)
            self.assertEqual(rep["selected_total"], 2)
            self.assertEqual(rep["filtered_out"], 1)
            self.assertEqual(len(rep["selected_ids"]), 2)
            self.assertEqual(rep["total"], 1)
            self.assertEqual(rep["skipped"], 1)


class SuiteRatchetScannerTest(sizes.SmallTest):
    """验证套件防膨胀棘轮的 7 项 AST 扫描语义与单调下降门槛。"""

    def test_ast_ignores_comments_docstrings_and_strings(self) -> None:
        src = (
            '"""time.sleep(1) status.json write_text mock.patch("time.time") os.environ["LABMON_STATE"]"""\n'
            "import time\n"
            "# time.sleep(2) / os.environ['LABMON_HOSTS'] / time.time()\n"
            'S1 = "time.sleep(3) mock.patch(\'time.time\')"\n'
            'S2 = "(d / \'status.json\').write_text(\'{}\')"\n'
            "def f(d):\n"
            '    """docstring time.time()"""\n'
            '    (d / "queues" / "gpu.txt").write_text("job1\\n", encoding="utf-8")\n'
            '    return S1 + S2\n'
        )
        tree = ast.parse(src)
        self.assertEqual(ratchet.count_time_sleep(tree), 0)
        self.assertEqual(ratchet.count_cached_write_text(tree), 0)
        self.assertEqual(ratchet.count_time_patch(tree), 0)
        self.assertEqual(ratchet.count_manual_env_state(tree), 0)
        self.assertEqual(ratchet.count_board_time_time(tree), 0)

    def test_time_sleep_ignores_fake_clock_and_counts_aliases(self) -> None:
        src = (
            "import time\n"
            "import time as tm\n"
            "from time import sleep as my_sleep\n"
            "def f(self, clock, mod, asyncio):\n"
            "    clock.sleep(10)\n"
            "    self.clock.sleep(5)\n"
            "    asyncio.sleep(0)\n"
            "    time.sleep(0.1)\n"
            "    tm.sleep(0.1)\n"
            "    mod.time.sleep(0.1)\n"
            "    my_sleep(0.1)\n"
        )
        self.assertEqual(ratchet.count_time_sleep(ast.parse(src)), 4)

    def test_cached_write_text_tracks_sequential_compound_bindings(self) -> None:
        src = (
            "from pathlib import Path\n"
            "def f(cond, items):\n"
            "    with tmp() as td:\n"
            '        p = Path(td) / "status.json"\n'
            '        p.write_text("{}", encoding="utf-8")\n'
            '        p = Path(td) / "notes.txt"\n'
            '        p.write_text("ok", encoding="utf-8")\n'
            "        if cond:\n"
            '            q = Path(td) / "sched.json"\n'
            "        else:\n"
            '            q = Path(td) / "other.txt"\n'
            '        q.write_text("{}", encoding="utf-8")\n'
            "        for it in items:\n"
            '            r = Path(td) / "returned.json"\n'
            '            r.write_text("{}", encoding="utf-8")\n'
            '            r = Path(td) / "plain.txt"\n'
            '            r.write_text("ok", encoding="utf-8")\n'
            "        try:\n"
            '            b = Path(td) / "deps_board.json"\n'
            '            b.write_text("{}", encoding="utf-8")\n'
            "        finally:\n"
            '            b = Path(td) / "done.txt"\n'
            '            b.write_text("ok", encoding="utf-8")\n'
            '        for fp in (Path(td) / "status.json", Path(td) / "plain.txt"):\n'
            '            fp.write_text("{}", encoding="utf-8")\n'
        )
        # 5 处缓存写（with / if 分支合并 / for 顺序 / try / for 字面量元组）
        self.assertEqual(ratchet.count_cached_write_text(ast.parse(src)), 5)

    def test_ast_detects_all_seven_metrics(self) -> None:
        body_61 = "\n".join(f"        x = {i}" for i in range(60))
        src = (
            "import os, time\n"
            "from time import sleep as my_sleep\n"
            "from unittest import mock\n"
            "from tests.sizes import SmallTest\n"
            "class ClassifiedBase(SmallTest): pass\n"
            "class ClassifiedSub(ClassifiedBase):\n"
            "    def test_ok(self): pass\n"
            "class UnclassifiedCase:\n"
            "    def setUp(self):\n"
            '        self.sched_f = d / "sched.json"\n'
            "    def test_bad(self):\n"
            "        time.sleep(0.1)\n"
            "        my_sleep(0.2)\n"
            '        p = d / "status.json"\n'
            '        p.write_text("{}", encoding="utf-8")\n'
            '        self.sched_f.write_text("{}", encoding="utf-8")\n'
            '        (d / "returned.json").write_text("{}", encoding="utf-8")\n'
            '        (d / "deps_board.json").write_text("{}", encoding="utf-8")\n'
            '        (d / "queues" / "q1.json").write_text("{}", encoding="utf-8")\n'
            '        (d / "queues" / "q1.txt").write_text("a", encoding="utf-8")\n'
            '        mock.patch("labmon.serve.time.time")\n'
            '        mock.patch.object(mod, "time")\n'
            '        mock.patch("labmon.config.fmt_time")\n'
            '        old = os.environ.get("LABMON_STATE")\n'
            '        os.environ["LABMON_HOSTS"] = "/tmp/none"\n'
            "        return time.time()\n"
            "    def test_too_long(self):\n"
            f"{body_61}\n"
        )
        tree = ast.parse(src)
        self.assertEqual(ratchet.count_time_sleep(tree), 2)
        self.assertEqual(ratchet.count_cached_write_text(tree), 5)
        self.assertEqual(ratchet.count_time_patch(tree), 2)
        self.assertEqual(ratchet.count_manual_env_state(tree), 2)
        self.assertEqual(ratchet.count_board_time_time(tree), 1)
        self.assertEqual(ratchet.find_unclassified_classes(tree), ["UnclassifiedCase"])
        long_m = ratchet.find_long_test_methods(tree, "tests/fake.py")
        self.assertEqual(long_m, {"tests/fake.py::UnclassifiedCase.test_too_long": 61})

    def test_check_suite_ratchet_enforces_monotonic_decrease(self) -> None:
        base = {
            "time_sleep": {"tests/a.py": 2},
            "cached_write_text": {"tests/a.py": 1},
            "time_patch": {"tests/a.py": 1},
            "manual_env_state": {"tests/a.py": 2},
            "long_test_methods": {"tests/a.py::T.test_old": 80},
            "unclassified_test_files": ["tests/test_old.py"],
            "board_time_time": {"labmon/x.py": 3},
        }
        # 1. 全面下降或持平：通过
        better = {
            "time_sleep": {"tests/a.py": 1},
            "cached_write_text": {},
            "time_patch": {"tests/a.py": 1},
            "manual_env_state": {"tests/a.py": 1},
            "long_test_methods": {"tests/a.py::T.test_old": 75},
            "unclassified_test_files": [],
            "board_time_time": {"labmon/x.py": 2},
        }
        self.assertEqual(ratchet.check_suite_ratchet(better, base), [])

        # 2. 7 项指标任一升高或新增违规：全部拦截
        worse = {
            "time_sleep": {"tests/a.py": 2, "tests/new.py": 1},
            "cached_write_text": {"tests/a.py": 2},
            "time_patch": {"tests/a.py": 2},
            "manual_env_state": {"tests/a.py": 3},
            "long_test_methods": {"tests/a.py::T.test_old": 81, "tests/new.py::T.test_big": 61},
            "unclassified_test_files": ["tests/test_old.py", "tests/test_new.py"],
            "board_time_time": {"labmon/x.py": 4},
        }
        errs = ratchet.check_suite_ratchet(worse, base)
        self.assertEqual(len(errs), 8)
        for tag in (
            "[time_sleep]", "[cached_write_text]", "[time_patch]",
            "[manual_env_state]", "[long_test_methods]",
            "[unclassified_test_files]", "[board_time_time]",
        ):
            self.assertTrue(any(tag in e for e in errs), f"缺少回归拦截项 {tag}：{errs}")


if __name__ == "__main__":
    unittest.main()
