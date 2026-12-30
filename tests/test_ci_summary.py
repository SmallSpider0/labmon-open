"""CI 按尺寸并行汇总门控脚本（tools/ci_summary.py）与 checks.yml 契约单测（Part of #897 T6）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import tools.ci_summary as CS
from tests import run as test_runner
from tests.sizes import LargeTest, SmallTest

REPO = Path(__file__).resolve().parent.parent
CHECKS_YML = REPO / ".github" / "workflows" / "checks.yml"


def _make_report(
    *,
    ok: bool = True,
    size_spec: str = "small,medium",
    filtered_out: int = 2,
    records: list[dict] | None = None,
    selected_ids: list[str] | None = None,
    selected_total: int | None = None,
    discovered_total: int | None = None,
    duration_s: float = 1.5,
) -> dict:
    recs = list(records) if records is not None else [
        {"id": "tests.test_a.A.test_1", "size": "small", "duration_s": 0.2, "status": "passed"},
        {"id": "tests.test_b.B.test_2", "size": "medium", "duration_s": 1.1, "status": "passed"},
    ]
    sizes = {b: {"count": 0, "duration_s": 0.0} for b in CS.ALL_SIZE_BUCKETS}
    passed = failed = errors = skipped = 0
    for r in recs:
        b = r["size"] if r["size"] in sizes else "unclassified"
        sizes[b]["count"] += 1
        sizes[b]["duration_s"] = round(sizes[b]["duration_s"] + float(r["duration_s"]), 4)
        st = r["status"]
        if st == "passed":
            passed += 1
        elif st == "failed":
            failed += 1
        elif st == "error":
            errors += 1
        elif st == "skipped":
            skipped += 1
    sel_ids = list(selected_ids) if selected_ids is not None else [r["id"] for r in recs]
    sel_total = len(sel_ids) if selected_total is None else selected_total
    disc_total = (sel_total + filtered_out) if discovered_total is None else discovered_total
    return {
        "size_spec": size_spec,
        "ok": ok,
        "discovered_total": disc_total,
        "selected_total": sel_total,
        "selected_ids": sel_ids,
        "total": len(recs),
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "filtered_out": filtered_out,
        "duration_s": duration_s,
        "sizes": sizes,
        "slowest": sorted(recs, key=lambda x: (-float(x["duration_s"]), x["id"])),
        "tests": recs,
    }


def _write_json(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    return path


_STATIC_OK = dict.fromkeys(("ruff", "pkg", "pyright", "checkjs"), "success")


def _evaluate(**kwargs):
    kwargs.setdefault("static_result", "success")
    kwargs.setdefault("static_outcomes", _STATIC_OK)
    if "large_gate_path" not in kwargs:
        kwargs["large_gate_path"] = _write_json(kwargs["fast_gate_path"].with_name("large-gate.json"), {"tests_ok": True})
    return CS.evaluate_and_summarize(**kwargs)


class CiSummarySmallTest(SmallTest):
    """验证 tools/ci_summary.py 的门控标记、合并摘要、真实上游集成、失败拦截、零漏跑断言与测试/源码比统计。"""

    def test_write_fast_gate_strict_outcomes(self) -> None:
        cases = [
            ("all_ok", "success", "success", {"tests_ok": True, "sim_ok": True}),
            ("both_skipped", "skipped", "skipped", {"tests_ok": False, "sim_ok": False}),
            ("tests_fail", "failure", "skipped", {"tests_ok": False, "sim_ok": False}),
            ("sim_fail", "success", "failure", {"tests_ok": True, "sim_ok": False}),
            ("cancelled", "cancelled", "skipped", {"tests_ok": False, "sim_ok": False}),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, tst, sim, expected in cases:
                with self.subTest(case=name):
                    out = Path(td) / f"{name}.json"
                    got = CS.write_test_gate(out, tests=tst, sim=sim)
                    self.assertEqual(got, expected)
                    raw = out.read_bytes()
                    self.assertNotIn(b"\r\n", raw)
                    self.assertEqual(json.loads(raw.decode("utf-8")), expected)

    def test_merge_and_summary_happy_path_and_matrix_failure(self) -> None:
        fast_recs = [
            {"id": "tests.t1.T.test_s", "size": "small", "duration_s": 0.15, "status": "passed"},
            {"id": "tests.t2.T.test_m", "size": "medium", "duration_s": 2.40, "status": "passed"},
        ]
        large_recs = [
            {"id": "tests.t3.T.test_l", "size": "large", "duration_s": 4.80, "status": "passed"},
            {"id": "tests.t4.T.test_u", "size": "unclassified", "duration_s": 0.60, "status": "skipped"},
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f_rep = _write_json(root / "fast.json", _make_report(filtered_out=2, records=fast_recs, duration_s=2.6))
            f_gate = _write_json(root / "gate.json", {"tests_ok": True, "sim_ok": True})
            l_rep = _write_json(root / "large.json", _make_report(size_spec="large", filtered_out=2, records=large_recs, duration_s=5.5))
            summary_out = root / "summary.md"

            # 任一矩阵失败时，即使当前版本产物全绿也不能放行。
            for key in ("static_result", "fast_result", "large_result"):
                for result in ("failure", "cancelled", "skipped", ""):
                    states = dict(static_result="success", fast_result="success", large_result="success")
                    states[key] = result
                    with self.subTest(key=key, result=result):
                        rc, md, errs = _evaluate(
                            python_version="3.11", fast_report_path=f_rep, fast_gate_path=f_gate,
                            large_report_path=l_rep, **states,
                        )
                        self.assertEqual(rc, 1)
                        self.assertIn("状态异常", md)
            rc, md, errs = _evaluate(
                python_version="3.11",
                fast_result="success",
                large_result="success",
                fast_report_path=f_rep,
                fast_gate_path=f_gate,
                large_report_path=l_rep,
                summary_out=summary_out,
                slowest_n=3,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(errs, [])
            self.assertIn("Python 3.11 | PASS", md)
            self.assertIn("| 发现并选中用例数（fast + large） | 4 / 4（2 + 2） |", md)
            self.assertIn("| 执行结果记录数（通过 / 跳过 / 失败 / 错误） | 4（3 / 1 / 0 / 0） |", md)
            self.assertIn("| `small` | 1 | 0.150 |", md)
            self.assertIn("| `medium` | 1 | 2.400 |", md)
            self.assertIn("| `large` | 1 | 4.800 |", md)
            self.assertIn("| `unclassified` | 1 | 0.600 |", md)
            self.assertLess(md.index("test_l"), md.index("test_m"))
            self.assertLess(md.index("test_m"), md.index("test_u"))
            self.assertEqual(summary_out.read_text(encoding="utf-8"), md)

    def test_real_upstream_run_tests_integration_with_setupclass_skip(self) -> None:
        """真实上游 tests/run.py 生成 fast/large 报告：含 setUpClass 整类 SkipTest（3 方法）不得误报漏跑。"""
        mod_src = (
            "import unittest\n"
            "from tests.sizes import SmallTest, MediumTest, LargeTest\n"
            "class S(SmallTest):\n"
            "    def test_s1(self): self.assertEqual(1, 1)\n"
            "    def test_s2(self): self.assertEqual(2, 2)\n"
            "class M(MediumTest):\n"
            "    def test_m1(self): self.assertTrue(True)\n"
            "class SkippedLarge(LargeTest):\n"
            "    @classmethod\n"
            "    def setUpClass(cls):\n"
            "        raise unittest.SkipTest('模拟缺少可选环境，整类跳过')\n"
            "    def test_l1(self): self.fail('should not run')\n"
            "    def test_l2(self): self.fail('should not run')\n"
            "    def test_l3(self): self.fail('should not run')\n"
            "class LegacyCase(unittest.TestCase):\n"
            "    def test_u1(self): self.assertTrue(True)\n"
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mod_file = root / "test_upstream_skip_demo.py"
            mod_file.write_text(mod_src, encoding="utf-8")
            f_path = root / ".report-fast.json"
            l_path = root / ".report-large.json"
            g_path = root / ".fast-gate.json"

            rc_f, f_rep = test_runner.run_tests(
                targets=[str(mod_file)], size="small,medium", slowest=0,
                report_path=f_path, verbosity=0, stream=io.StringIO(),
            )
            rc_l, l_rep = test_runner.run_tests(
                targets=[str(mod_file)], size="large", include_unclassified=True, slowest=0,
                report_path=l_path, verbosity=0, stream=io.StringIO(),
            )
            CS.write_test_gate(g_path, tests="success", sim="success")

            self.assertEqual((rc_f, rc_l), (0, 0))
            self.assertEqual((f_rep["discovered_total"], f_rep["selected_total"], f_rep["filtered_out"], f_rep["total"]), (7, 3, 4, 3))
            # 3 个 LargeTest 方法因 setUpClass 跳过压缩为 1 条记录 + 1 条 LegacyCase = total 2，但 selected_total 仍为 4
            self.assertEqual((l_rep["discovered_total"], l_rep["selected_total"], l_rep["filtered_out"], l_rep["total"]), (7, 4, 3, 2))
            self.assertEqual(l_rep["skipped"], 1)

            rc, md, errs = _evaluate(
                python_version="3.11", fast_result="success", large_result="success",
                fast_report_path=f_path, fast_gate_path=g_path, large_report_path=l_path,
            )
            self.assertEqual(rc, 0, f"整类 setUpClass SkipTest 不应误报漏跑：{errs}")
            self.assertEqual(errs, [])
            self.assertIn("7 / 7（3 + 4）", md)
            self.assertIn("| 执行结果记录数（通过 / 跳过 / 失败 / 错误） | 5（4 / 1 / 0 / 0） |", md)

    def test_gate_failures_return_nonzero(self) -> None:
        base_fast = _make_report(filtered_out=1, records=[{"id": "a.test_1", "size": "small", "duration_s": 0.1, "status": "passed"}])
        base_large = _make_report(size_spec="large", filtered_out=1, records=[{"id": "b.test_2", "size": "large", "duration_s": 0.5, "status": "passed"}])
        base_gate = {"tests_ok": True, "sim_ok": True}
        cases = [
            ("fast_cancelled", "cancelled", "success", base_fast, base_gate, base_large, "tests-fast 状态异常"),
            ("large_cancelled", "success", "cancelled", base_fast, base_gate, base_large, "tests-large 状态异常"),
            ("fast_not_ok", "failure", "success", {**base_fast, "ok": False, "failed": 1}, base_gate, base_large, "tests-fast 单测未通过"),
            ("large_not_ok", "success", "failure", base_fast, base_gate, {**base_large, "ok": False, "errors": 1}, "tests-large 单测未通过"),
            ("missing_fast_report", "failure", "success", None, base_gate, base_large, "缺少 tests-fast 报告"),
            ("missing_large_report", "success", "failure", base_fast, base_gate, None, "缺少 tests-large 报告"),
            ("missing_gate", "failure", "success", base_fast, None, base_large, "缺少 tests-fast 门控标记"),
            ("fast_missing", "success", "success", base_fast, {"sim_ok": True}, base_large, "small,medium 测试步骤未通过"),
            ("sim_missing", "success", "success", base_fast, {"tests_ok": True}, base_large, "sim（20 种子不变量模拟）未通过"),
            ("sim_failed", "failure", "success", base_fast, {**base_gate, "sim_ok": False}, base_large, "sim（20 种子不变量模拟）未通过"),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, fr, lr, frep, fgate, lrep, expect_err in cases:
                with self.subTest(case=name):
                    sub = Path(td) / name
                    p_f = _write_json(sub / "f.json", frep) if frep is not None else sub / "missing_f.json"
                    p_g = _write_json(sub / "g.json", fgate) if fgate is not None else sub / "missing_g.json"
                    p_l = _write_json(sub / "l.json", lrep) if lrep is not None else sub / "missing_l.json"
                    rc, md, errs = _evaluate(
                        python_version="3.12", fast_result=fr, large_result=lr,
                        fast_report_path=p_f, fast_gate_path=p_g, large_report_path=p_l,
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("FAIL", md)
                    self.assertTrue(any(expect_err in e for e in errs), f"未命中期望错误 {expect_err!r}：{errs}")

    def test_zero_miss_and_zero_overlap_assertions(self) -> None:
        r1 = {"id": "t.test_1", "size": "small", "duration_s": 0.1, "status": "passed"}
        r2 = {"id": "t.test_2", "size": "large", "duration_s": 0.2, "status": "passed"}
        r3 = {"id": "t.test_3", "size": "unclassified", "duration_s": 0.3, "status": "passed"}
        no_disc = _make_report(filtered_out=1, records=[r1])
        del no_disc["discovered_total"]
        cases = [
            ("missed_unclassified", _make_report(filtered_out=2, records=[r1]), _make_report(filtered_out=2, records=[r2]), "零漏跑/零重叠断言失败"),
            ("double_counted", _make_report(filtered_out=1, records=[r1, r2]), _make_report(filtered_out=1, records=[r2, r3]), "零漏跑/零重叠断言失败"),
            ("discovered_mismatch", _make_report(filtered_out=1, records=[r1]), _make_report(filtered_out=2, records=[r2]), "两路用例发现总数不一致"),
            ("overlapping_ids", _make_report(filtered_out=1, records=[r1]), _make_report(filtered_out=1, records=[r1]), "重复选中的用例"),
            ("missing_discovery_field", no_disc, _make_report(filtered_out=1, records=[r2]), "缺少发现口径字段"),
            ("inconsistent_slice", _make_report(filtered_out=1, records=[r1], discovered_total=9), _make_report(filtered_out=1, records=[r2]), "发现口径自洽性失败"),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, frep, lrep, expect_err in cases:
                with self.subTest(case=name):
                    sub = Path(td) / name
                    p_f = _write_json(sub / "f.json", frep)
                    p_g = _write_json(sub / "g.json", {"tests_ok": True, "sim_ok": True})
                    p_l = _write_json(sub / "l.json", lrep)
                    rc, _md, errs = _evaluate(
                        python_version="3.13", fast_result="success", large_result="success",
                        fast_report_path=p_f, fast_gate_path=p_g, large_report_path=p_l,
                    )
                    self.assertEqual(rc, 1)
                    self.assertTrue(any(expect_err in e for e in errs), f"未命中 {expect_err!r}：{errs}")

    def test_compute_numstat_ratio_and_nonblocking_summary(self) -> None:
        numstat_cases = [
            ("normal", "120\t10\tlabmon/a.py\n30\t5\ttools/b.py\n150\t20\ttests/test_a.py\n50\t0\tdocs/x.md\n", 150, 150, 1.0, False),
            ("warn_gt_2", "40\t2\tlabmon/a.py\n81\t0\ttests/test_a.py\n-\t-\ttests/bin.dat\n", 81, 40, 2.02, True),
            ("rename_paths", "20\t5\tlabmon/{old.py => new.py}\n50\t0\told_t.py => tests/new_t.py\n", 50, 20, 2.5, True),
            ("pure_tests", "95\t0\ttests/test_only.py\n", 95, 0, None, False),
            ("docs_only", "60\t10\tdocs/dev-workflow.md\n", 0, 0, None, False),
        ]
        for label, text, exp_t, exp_s, exp_r, exp_w in numstat_cases:
            with self.subTest(case=label):
                info = CS.compute_numstat_ratio(text)
                self.assertEqual((info["test_added"], info["source_added"], info["ratio"], info["warn"]), (exp_t, exp_s, exp_r, exp_w))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            p_f = _write_json(root / "f.json", _make_report(filtered_out=1, records=[{"id": "a.test_1", "size": "small", "duration_s": 0.1, "status": "passed"}]))
            p_g = _write_json(root / "g.json", {"tests_ok": True, "sim_ok": True})
            p_l = _write_json(root / "l.json", _make_report(filtered_out=1, records=[{"id": "b.test_2", "size": "large", "duration_s": 0.2, "status": "passed"}]))
            with mock.patch.object(CS, "_run_git_numstat", return_value=("10\t0\tlabmon/x.py\n35\t0\ttests/test_x.py\n", None)):
                rc, md, errs = _evaluate(
                    python_version="3.11", fast_result="success", large_result="success",
                    fast_report_path=p_f, fast_gate_path=p_g, large_report_path=p_l, diff_base="abc123",
                )
            self.assertEqual((rc, errs), (0, []))
            self.assertIn("3.50x", md)
            self.assertIn("比值超过 2x", md)
            with mock.patch.object(CS, "_run_git_numstat", return_value=(None, "bad revision")):
                rc2, md2, errs2 = _evaluate(
                    python_version="3.11", fast_result="success", large_result="success",
                    fast_report_path=p_f, fast_gate_path=p_g, large_report_path=p_l, diff_base="abc123",
                )
            self.assertEqual((rc2, errs2), (0, []))
            self.assertIn("跳过统计", md2)

    def test_help_reminders_in_job_summary(self) -> None:
        """按文档消除提醒，同类路径合并，帮助文件本身不算看板源码。"""
        intro, help_js, readme = "docs/intro.html", "labmon/overview_js/help.js", "README.md"
        board = "labmon/overview_js/hosts.js"
        cases = [
            ([board, "labmon/overview_js/list.js"], [intro + "#board", help_js]),
            ([board, intro], [help_js]),
            ([board, help_js], [intro + "#board"]),
            ([board, help_js, intro], []),
            ([help_js], []),
            (["labmon/push.py"], [intro + "#push-guide"]),
            (["tools/deploy.py"], [readme]),
            (["labmon/colab.py"], [intro + "#a-ephemeral"]),
            (["labmon/colab_launch.py"], [intro + "#a-ephemeral"]),
            (["labmon/colab_relay.py", "labmon/worker/pure.py"], [intro + "#a-ephemeral", intro + "#a-sim"]),
            (["labmon/{old.py => renew.py}", "labmon/fleetops.py"], [intro + "#a-renew"]),
            (["labmon/disk.py"], ["共享盘", readme]),
            (["labmon/users.py", readme], ["权限"]),
            (["labmon/users.py", intro], [readme]),
            (["tests/test_renew.py"], []),
            (["labmon/renew.py.bak", "labmon/workerctl.py"], []),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fast = _write_json(root / "fast.json", _make_report())
            large = _write_json(root / "large.json", _make_report(selected_ids=["c", "d"]))
            gate = _write_json(root / "gate.json", {"tests_ok": True, "sim_ok": True})
            for paths, expected in cases:
                diff = "".join(f"0\t1\t{path}\n" for path in paths)
                with self.subTest(paths=paths), mock.patch.object(CS, "_run_git_numstat", return_value=(diff, None)):
                    rc, md, errors = _evaluate(
                        python_version="3.11", fast_result="success", large_result="success",
                        fast_report_path=fast, fast_gate_path=gate, large_report_path=large, diff_base="abc123",
                    )
                    self.assertEqual((rc, errors), (0, []))
                    self.assertEqual("帮助文档核对提醒" in md, bool(expected))
                    for hint in expected:
                        self.assertEqual(md.count(hint), 1)
                    for doc in (intro, help_js, readme):
                        if doc in paths:
                            self.assertNotIn(doc, md)

    def test_missing_git_skips_help_reminders(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.object(CS.subprocess, "run", side_effect=FileNotFoundError):
            root = Path(td)
            rc, md, errors = _evaluate(
                python_version="3.11", fast_result="success", large_result="success", diff_base="abc123",
                fast_report_path=_write_json(root / "fast.json", _make_report()),
                fast_gate_path=_write_json(root / "gate.json", {"tests_ok": True, "sim_ok": True}),
                large_report_path=_write_json(root / "large.json", _make_report(selected_ids=["c", "d"])),
            )
            self.assertEqual((rc, errors), (0, []))
            self.assertIn("跳过统计", md)
            self.assertNotIn("帮助文档核对提醒", md)

    def test_cli_entrypoints_and_checks_yml_contract(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gate_p = root / "gate.json"
            lgate_p = root / "large-gate.json"
            with contextlib.redirect_stdout(io.StringIO()):
                rc_f = CS.main([
                    "write-fast-gate", "--output", str(gate_p),
                    "--tests-outcome", "success", "--sim-outcome", "success",
                ])
                rc_l = CS.main([
                    "write-large-gate", "--output", str(lgate_p),
                    "--tests-outcome", "success",
                ])
            self.assertEqual((rc_f, rc_l), (0, 0))
            self.assertTrue(json.loads(gate_p.read_text(encoding="utf-8"))["sim_ok"])
            self.assertTrue(json.loads(lgate_p.read_text(encoding="utf-8"))["tests_ok"])

            p_f = _write_json(root / "f.json", _make_report(filtered_out=1, records=[{"id": "a.test_1", "size": "small", "duration_s": 0.1, "status": "passed"}]))
            p_l = _write_json(root / "l.json", _make_report(size_spec="large", filtered_out=1, records=[{"id": "b.test_2", "size": "large", "duration_s": 0.2, "status": "passed"}]))
            rc_s, md_s, errs_s = _evaluate(
                python_version="3.11", fast_result="success", large_result="success",
                fast_report_path=p_f, fast_gate_path=gate_p, large_report_path=p_l,
                large_gate_path=lgate_p,
            )
            self.assertEqual((rc_s, errs_s), (0, []))
            self.assertIn("pyright=PASS", md_s)
            self.assertIn("checkJs=PASS", md_s)

    def test_checks_yml_contract(self):
        text = CHECKS_YML.read_text(encoding="utf-8")
        self.assertNotIn("pyright-trial", text)
        self.assertNotIn("-m flake8", text)
        self.assertIn("    name: tests (${{ matrix.python-version }})", text)
        self.assertIn("shard: [0, 1, 2, 3, pages]", text)
        self.assertEqual(text.count("--ci-shard-index"), 2)
        self.assertIn("if: matrix.shard == 0", text)
        self.assertIn("if: matrix.python-version == '3.11' && matrix.shard == 0", text)
        self.assertIn("    if: always()", text.split("  tests:\n")[1])
        for needle in (
            "name: checks", "tests-fast:", "tests-large:", "  tests:", "  worker-py38:",
            "--size small,medium --workers 4",
            "ruff check labmon tools", "ruff check --target-version py38 --select F",
            "tools/check_installed_pkg.py", "pyright==1.1.414", "tools/type_gate.py pyright",
            "typescript@7.0.2", "tools/type_gate.py checkjs", "LABMON_REQUIRE_TSC",
            "tools/ci_summary.py write-large-gate", "--artifacts", "--static-outcomes", "--web-result", "LABMON_REQUIRE_PYRIGHT",
            "tools/py38_smoke.py", "tests/run.py sim --seeds 20 --steps 8",
            "--size large --include-unclassified --workers 4", "include-hidden-files: true",
            "needs: [static-gates, web-gates, tests-fast, tests-large, worker-py38]", "tools/ci_summary.py summarize",
        ):
            self.assertIn(needle, text, f"checks.yml 缺少关键配置：{needle}")

        static, matrix = text.split("  tests-fast:")
        self.assertIn("  static-gates:", static)
        self.assertIn("  web-gates:", static)
        for cmd in ("npm --prefix web ci", "npm --prefix web run typecheck", "npm --prefix web run test", "npm --prefix web run build", "git diff --exit-code -- labmon/web_dist"):
            self.assertIn(cmd, static)
            self.assertNotIn(cmd, matrix)
        self.assertIn("toJSON(needs.static-gates.outputs)", matrix)
        for cmd in ("tools/type_gate.py checkjs", "tools/type_gate.py pyright", "ruff check", "tools/check_installed_pkg.py"):
            self.assertIn(cmd, static)
            self.assertNotIn(cmd, matrix)
        self.assertIn("typescript@7.0.2", matrix)
        expression = """python-version: ${{ fromJSON(github.event_name == 'pull_request' && '["3.11"]' || '["3.11","3.12","3.13"]') }}"""
        self.assertEqual(matrix.count(expression), 3)

    def test_worker_py38_setup(self) -> None:
        worker = CHECKS_YML.read_text(encoding="utf-8").split("  worker-py38:")[1]
        self.assertNotIn("container:", worker)
        for step in ('runs-on: ubuntu-latest', 'uv python install 3.8', 'uv python find 3.8',
                     '"$PY38" -m py_compile', 'import labmon_worker', 'tools/issue_watch.py seen', '"$PY38" tools/py38_smoke.py'):
            self.assertIn(step, worker)

    def _matrix(self, root, version):
        cases = []
        for base, count in ((LargeTest, 18), (SmallTest, 9)):
            for i in range(count):
                cls = type(f"Case{i}", (base,), {"__module__": base.__name__, "test_a": lambda self: None})
                cases.append(cls("test_a"))
        for key in sorted(test_runner.TYPE_CLASSES | {test_runner.PAGE_CLASS}):
            mod, name = key.split(".")
            cls = type(name, (LargeTest,), {"__module__": mod, "test_a": lambda self: None})
            cases.append(cls("test_a"))
        plan, digests = test_runner.ci_plan(cases, version, {})
        self.enterContext(mock.patch.object(CS.runner, "discover_tests", side_effect=lambda: unittest.TestSuite(cases)))
        self.enterContext(mock.patch.dict(os.environ, GITHUB_SHA="demo", GITHUB_RUN_ATTEMPT="2", CI_SLA_STRICT="0"))
        for suite, runners in plan.items():
            for i, slots in enumerate(runners):
                identity = dict(commit="demo", python_version=version, run_attempt=1, suite=suite, shard_index=i, shard_count=len(runners))
                directory = root / f"test-report-{suite}-py{version}-shard-{i}-attempt-1"
                gate = dict(identity, tests_ok=True)
                if (suite, i) == ("fast", 0):
                    gate["sim_ok"] = True
                elif suite == "fast":
                    gate["sim_outcome"] = "skipped"
                _write_json(directory / ".gate.json", gate)
                ids = [tid for slot in slots for tid in slot]
                results = []
                for j, slot in enumerate(slots):
                    records = [dict(id=tid, size="large", status="passed", duration_s=.1) for tid in slot]
                    results.append(test_runner._make_shard_result(j, slot, returncode=0, duration_s=1,
                                   report=dict(ok=True, tests=records)))
                report = test_runner._aggregate_parallel_report(
                    shard_results=results, duration_s=1, slowest_n=10, size_spec=suite, filtered_out=len(cases)-len(ids),
                    selected_ids=ids, discovered_total=len(cases), workers=4, conservation_ok=True, shard_errors=[])
                _write_json(directory / ".report.json", dict(report, **identity, **digests))
        return plan

    def test_matrix_conservation_and_attempts(self):
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        plan = self._matrix(root, version)
        self.assertEqual(set(plan), {"fast", "large", "pages"} if version == "3.11" else {"fast", "large"})
        for runner_index, slots in enumerate(plan["large"]):
            for slot in slots:
                if any(t.rsplit(".", 1)[0] in test_runner.TYPE_CLASSES for t in slot):
                    self.assertEqual(runner_index, 0)
        errors = []
        self.assertEqual(len(CS.read_matrix(root, version, errors)), sum(map(len, plan.values())))
        self.assertEqual(errors, [])
        original = root / f"test-report-fast-py{version}-shard-0-attempt-1"
        newer = original.with_name(original.name[:-1] + "2")
        rep, gate = (json.loads((original / f".{k}.json").read_text(encoding="utf-8")) for k in ("report", "gate"))
        rep["run_attempt"] = gate["run_attempt"] = 2
        ids = rep["selected_ids"]
        for field, bad in [("selected_ids", ids[:-1]), ("selected_ids", ids + ids[:1]),
                           ("selected_ids", ["replacement", *ids[1:]]), ("tests", []),
                           ("commit", "other"), ("plan_digest", "other"), ("discovered_ids_digest", "other"),
                           ("python_version", "3.9"), ("parallel", None), ("run_attempt", 1)]:
            _write_json(newer / ".report.json", dict(rep, **{field: bad}))
            _write_json(newer / ".gate.json", gate)
            CS.read_matrix(root, version, errors := [])
            self.assertTrue(errors, field)
        path = _write_json(newer / ".report.json", rep)
        for bad in (dict(gate, run_attempt=1), dict(gate, commit="other"), {}):
            _write_json(newer / ".gate.json", bad)
            CS.read_matrix(root, version, errors := [])
            self.assertTrue(errors)
        _write_json(newer / ".gate.json", gate)
        self.assertEqual(CS.read_matrix(root, version, errors := [])["fast", 0][0]["run_attempt"], 2)
        self.assertEqual(errors, [])
        for raw in ("", "{", "{}"):
            path.write_text(raw, encoding="utf-8")
            CS.read_matrix(root, version, errors := [])
            self.assertTrue(errors)
        path.unlink()
        CS.read_matrix(root, version, errors := [])
        self.assertTrue(errors)

    def test_missing_shard_duplicate_sim_and_skipped_resource(self):
        version = f"{sys.version_info.major}.{sys.version_info.minor}"
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self._matrix(root, version)
        folder = root / f"test-report-large-py{version}-shard-0-attempt-1"
        gate = folder / ".gate.json"
        payload = json.loads(gate.read_text(encoding="utf-8"))
        _write_json(gate, dict(payload, sim_ok=True))
        CS.read_matrix(root, version, errors := [])
        self.assertIn("sim 重复", str(errors))
        _write_json(gate, payload)
        if version == "3.11":
            path = folder / ".report.json"
            report = json.loads(path.read_text(encoding="utf-8"))
            for row in report["tests"]:
                if "TypeGateLargeTest" in row["id"]:
                    row["status"] = "skipped"
                    report["passed"] -= 1
                    report["skipped"] += 1
            _write_json(path, report)
            CS.read_matrix(root, version, errors := [])
            self.assertIn("资源测试未通过", str(errors))
        folder.rename(root / "gone")
        CS.read_matrix(root, version, errors := [])
        self.assertIn("缺少矩阵片", str(errors))

    def test_clock_separates_initial_queue_slowest_job_and_summary(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        start = "2026-01-01T00:00:00Z"
        jobs = [
            dict(name="tests-fast (3.11, 0)", started_at="2026-01-01T00:00:08Z", completed_at="2026-01-01T00:01:08Z"),
            dict(name="tests-large (3.11, 1)", started_at="2026-01-01T00:00:10Z", completed_at="2026-01-01T00:02:10Z"),
            dict(name="tests (3.11)", started_at="2026-01-01T00:02:15Z", completed_at=None),
        ]
        (root / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
        with mock.patch.dict(os.environ, CI_RUN_CREATED_AT=start):
            wall, job, queue = CS._workflow_clocks(root)
            self.assertGreaterEqual(wall, 0)
            self.assertEqual((job, queue), (120, 8))

    def test_gate_records_real_attempt_and_sim_owner(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for index, outcome in (("0", "success"), ("1", "skipped")):
            with mock.patch.dict(os.environ, CI_INDEX=index, CI_COUNT="2", PY_VER="3.11", GITHUB_SHA="demo",
                                 CI_SUITE="fast", GITHUB_RUN_ATTEMPT="3"):
                payload = CS.write_test_gate(root / "gate", matrix=True, tests="success", sim=outcome)
                self.assertEqual(payload["run_attempt"], 3)
                self.assertEqual(payload["shard_index"], int(index))
                self.assertEqual(payload.get("sim_ok"), True if index == "0" else None)
                if index == "1":
                    self.assertEqual(payload["sim_outcome"], "skipped")

    def test_sla_thresholds_and_strict_mode(self):
        self.assertEqual([CS.sla_level(v) for v in (150, 150.1, 180, 180.1)], ["🟢", "🟡", "🟡", "🔴"])
        for strict in ("0", "1"):
            with mock.patch.dict(os.environ, CI_SLA_STRICT=strict, GITHUB_EVENT_NAME="pull_request", GITHUB_RUN_ATTEMPT="1"), mock.patch.object(CS, "_workflow_clocks", return_value=(181, 120, 8)), \
                    contextlib.redirect_stdout(io.StringIO()) as out:
                md = CS._performance(REPO, [], errors := [])
                self.assertIn("::warning", out.getvalue())
                self.assertIn("🔴", md)
                self.assertEqual(bool(errors), strict == "1")

    def test_summary_cli_requires_all_static_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            self._matrix(root, version)
            args = [
                "summarize", "--python-version", version,
                "--static-result", "success", "--fast-result", "success", "--large-result", "success",
                "--artifacts", str(root), "--worker-result", "success", "--web-result", "success",
            ]
            for payload, expected in ((json.dumps(_STATIC_OK), 0), ("", 1), ("{}", 1), ("null", 1)):
                out = io.StringIO()
                with self.subTest(payload=payload), contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(CS.main([*args, "--static-outcomes", payload]), expected)
                    for key in ("ruff", "pkg-install", "pyright", "checkJs"):
                        self.assertIn(key + ("=FAIL" if expected else "=PASS"), out.getvalue())

    def test_type_gates_block_failure_and_missing_when_required(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            args = dict(
                python_version="3.13", fast_result="success", large_result="success",
                fast_report_path=_write_json(root / "f.json", _make_report()),
                large_report_path=_write_json(root / "l.json", _make_report(selected_ids=["c", "d"])),
                fast_gate_path=_write_json(root / "fg.json", {"tests_ok": True, "sim_ok": True}),
            )
            for key, label in (
                ("ruff", "ruff 检查"), ("pkg", "安装包导入校验"),
                ("pyright", "pyright 零新增类型门禁"), ("checkjs", "前端 checkJs 零报错门禁"),
            ):
                for result in ("failure", "skipped", "cancelled", None):
                    outcomes = _STATIC_OK.copy()
                    if result is None:
                        del outcomes[key]
                    else:
                        outcomes[key] = result
                    with self.subTest(key=key, result=result):
                        rc, md, errs = _evaluate(**args, static_outcomes=outcomes)
                        self.assertEqual(rc, 1)
                        self.assertIn(label + "未通过", md)
                        self.assertIn("FAIL", md)
            for gate in (None, {}, {"tests_ok": False}, {"tests_ok": 1}):
                path = root / "missing.json" if gate is None else _write_json(root / "lg.json", gate)
                rc, md, errs = _evaluate(**args, large_gate_path=path)
                self.assertEqual(rc, 1)
                self.assertIn("缺少 tests-large 门控标记" if gate is None else "tests-large 的 large 测试步骤未通过", md)
            for web_st in ("failure", "skipped", "cancelled", ""):
                rc, md, errs = _evaluate(**args, web_result=web_st)
                self.assertEqual(rc, 1)
                self.assertIn("上游作业 web-gates 状态异常", md)

    def test_parallel_shard_failures_block_ci_summary_gate(self) -> None:
        base_fast = _make_report(filtered_out=2, records=[{"id": "a.test_1", "size": "small", "duration_s": 0.1, "status": "passed"}])
        base_gate = {"tests_ok": True, "sim_ok": True}
        # 使用真实上游 _aggregate_parallel_report 产出健康并行报告，再逐字段破坏验证
        shard_res = [
            test_runner._make_shard_result(
                0, ["b.test_2"], returncode=0, duration_s=0.3,
                report={"ok": True, "tests": [{"id": "b.test_2", "size": "large", "duration_s": 0.25, "status": "passed"}]},
            ),
            test_runner._make_shard_result(
                1, ["b.test_3"], returncode=0, duration_s=0.2,
                report={"ok": True, "tests": [{"id": "b.test_3", "size": "large", "duration_s": 0.15, "status": "passed"}]},
            ),
        ]
        good_large = test_runner._aggregate_parallel_report(
            shard_results=shard_res, duration_s=0.4, slowest_n=5, size_spec="large",
            filtered_out=1, selected_ids=["b.test_2", "b.test_3"], discovered_total=3,
            workers=2, conservation_ok=True, shard_errors=[],
        )
        par = good_large["parallel"]
        cases = [
            ("ok_parallel", good_large, 0, "并行分片"),
            ("missing_shards", {**good_large, "parallel": {**par, "shards": None}}, 1, "缺少有效的 parallel.shards"),
            ("dup_shard_idx", {**good_large, "parallel": {**par, "shards": [par["shards"][0], {**par["shards"][1], "index": 0}]}}, 1, "重复片号"),
            ("cancelled_shard", {**good_large, "parallel": {**par, "shards": [par["shards"][0], {**par["shards"][1], "cancelled": True}]}}, 1, "分片 #1 失败"),
            ("cancelled_missing", {**good_large, "parallel": {**par, "shards": [par["shards"][0], {k: v for k, v in par["shards"][1].items() if k != "cancelled"}]}}, 1, "分片 #1 失败"),
            ("cancelled_bad_type", {**good_large, "parallel": {**par, "shards": [par["shards"][0], {**par["shards"][1], "cancelled": "false"}]}}, 1, "分片 #1 失败"),
            ("conservation_fail", {**good_large, "parallel": {**par, "conservation_ok": False}}, 1, "守恒校验未通过"),
            ("shard_error_list", {**good_large, "parallel": {**par, "shard_errors": ["漏跑 1 项"]}}, 1, "分片错误"),
            ("shard_timeout", {**good_large, "parallel": {**par, "shards_ok": 1, "shards": [par["shards"][0], {**par["shards"][1], "ok": False, "returncode": -9, "timed_out": True}]}}, 1, "分片 #1 失败"),
            ("fake_green_failed", {**good_large, "ok": True, "failed": 1}, 1, "tests-large 单测未通过"),
        ]
        with tempfile.TemporaryDirectory() as td:
            for name, lrep, exp_rc, needle in cases:
                with self.subTest(case=name):
                    sub = Path(td) / name
                    p_f = _write_json(sub / "f.json", base_fast)
                    p_g = _write_json(sub / "g.json", base_gate)
                    p_l = _write_json(sub / "l.json", lrep)
                    rc, md, errs = _evaluate(
                        python_version="3.11", fast_result="success", large_result="success",
                        fast_report_path=p_f, fast_gate_path=p_g, large_report_path=p_l,
                    )
                    self.assertEqual(rc, exp_rc, f"case={name} errs={errs}")
                    self.assertIn(needle, md if exp_rc == 0 else "\n".join(errs))


if __name__ == "__main__":
    unittest.main()
