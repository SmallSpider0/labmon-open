"""Python pyright 零新增类型报错棘轮与前端 checkJs 零报错门禁单测（Issue #1114）。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

import tools.type_gate as TG
from tests.sizes import LargeTest, SmallTest

REPO = Path(__file__).resolve().parent.parent


class TypeGateSmallTest(SmallTest):
    """验证 pyright 基线一致性、AST 作用域抗行号漂移、防换位/新增阻断与 checkJs 门控逻辑。"""

    def test_pyright_budget_and_jsconfig_schema_consistent(self) -> None:
        counts, raw = TG.load_pyright_budget(TG.DEFAULT_PYRIGHT_BUDGET)
        self.assertEqual(raw.get("pyright_version"), TG.PINNED_PYRIGHT_VERSION)
        self.assertEqual(raw.get("config"), "pyrightconfig.json")
        self.assertEqual(raw.get("total_errors"), sum(counts.values()))
        self.assertEqual(raw.get("unique_fingerprints"), len(counts))

        pyright_cfg = json.loads(TG.DEFAULT_PYRIGHT_CONFIG.read_text(encoding="utf-8"))
        included = set(pyright_cfg["include"])
        for rel in raw["files"]:
            self.assertTrue((REPO / rel).is_file(), f"pyright 基线引用了不存在的文件：{rel}")
            self.assertIn(rel, included, f"pyright 基线文件不在 pyrightconfig.json include 中：{rel}")
        text = TG.DEFAULT_PYRIGHT_BUDGET.read_text(encoding="utf-8")
        self.assertNotIn("/Users/", text)
        self.assertNotIn("/home/", text)

        jscfg = json.loads(TG.DEFAULT_JSCONFIG.read_text(encoding="utf-8"))
        opts = jscfg.get("compilerOptions") or {}
        self.assertIs(opts.get("checkJs"), True)
        self.assertIs(opts.get("noEmit"), True)
        for pattern in jscfg.get("include", []):
            self.assertTrue(list(REPO.glob(pattern)), f"jsconfig.json include 未匹配文件：{pattern}")

    def test_scope_mapping_resists_line_shifts_and_strips_repo_paths(self) -> None:
        base_src = "class C:\n    def m(self):\n        x = 1\n\ndef outer():\n    def inner():\n        y = 2\n"
        shifted_src = "# 顶部新增多行注释\n# 第二行注释\n\n" + base_src
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mod = root / "pkg" / "a.py"
            mod.parent.mkdir(parents=True)
            mod.write_text(base_src, encoding="utf-8")
            diag_base = {
                "generalDiagnostics": [
                    {"file": str(mod), "severity": "error", "rule": "r1",
                     "range": {"start": {"line": 2}}, "message": f"bad in {mod}\n  detail"},
                    {"file": str(mod), "severity": "error", "rule": "r2",
                     "range": {"start": {"line": 6}}, "message": "inner err"},
                    {"file": str(mod), "severity": "warning", "rule": "w1",
                     "range": {"start": {"line": 0}}, "message": "ignored warning"},
                ],
            }
            fp_base, _ = TG.collect_pyright_fingerprints(diag_base, repo_root=root)

            mod.write_text(shifted_src, encoding="utf-8")
            diag_shifted = {
                "generalDiagnostics": [
                    {"file": str(mod), "severity": "error", "rule": "r1",
                     "range": {"start": {"line": 5}}, "message": f"bad in {mod}\n  detail2"},
                    {"file": str(mod), "severity": "error", "rule": "r2",
                     "range": {"start": {"line": 9}}, "message": "inner err"},
                ],
            }
            fp_shifted, _ = TG.collect_pyright_fingerprints(diag_shifted, repo_root=root)
            self.assertEqual(fp_base, fp_shifted)
            self.assertEqual(
                set(fp_base.keys()),
                {
                    ("pkg/a.py", "C.m", "r1", "bad in <repo>/pkg/a.py"),
                    ("pkg/a.py", "outer.inner", "r2", "inner err"),
                },
            )

    def test_compare_pyright_budget_blocks_added_and_swapped_errors(self) -> None:
        fp_a = ("labmon/a.py", "f1", "reportArgumentType", "msg A")
        fp_b = ("labmon/a.py", "f2", "reportArgumentType", "msg A")
        fp_c = ("labmon/b.py", "g1", "reportReturnType", "msg C")
        budget = Counter({fp_a: 2, fp_b: 1})
        cases = [
            ("exact_match", Counter({fp_a: 2, fp_b: 1}), True, 0, 0),
            ("cleaned_one", Counter({fp_a: 1, fp_b: 1}), True, 0, 1),
            ("count_increased", Counter({fp_a: 3, fp_b: 1}), False, 1, 0),
            ("new_file_error", Counter({fp_a: 2, fp_b: 1, fp_c: 1}), False, 1, 0),
            ("scope_swap_same_total", Counter({fp_a: 1, fp_b: 2}), False, 1, 1),
            ("file_swap_same_total", Counter({fp_a: 1, fp_b: 1, fp_c: 1}), False, 1, 1),
        ]
        for label, actual, exp_ok, exp_reg, exp_imp in cases:
            with self.subTest(case=label):
                res = TG.compare_pyright_budget(actual, budget)
                self.assertEqual(res["ok"], exp_ok)
                self.assertEqual(len(res["regressions"]), exp_reg)
                self.assertEqual(len(res["improvements"]), exp_imp)

    def test_pyright_gate_cli_with_synthetic_json_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            mod = root / "labmon" / "demo.py"
            mod.parent.mkdir(parents=True)
            mod.write_text("def ok():\n    return 1\n", encoding="utf-8")
            budget_p = root / "budget.json"
            TG.write_pyright_budget(Counter(), budget_path=budget_p)

            clean_p = root / "clean.json"
            clean_p.write_text(json.dumps({"version": "1.1.414", "generalDiagnostics": []}), encoding="utf-8")
            rc0, txt0 = TG.check_pyright_gate(budget_path=budget_p, repo_root=root, from_json=clean_p)
            self.assertEqual(rc0, 0)
            self.assertIn("门禁通过", txt0)

            bad_p = root / "bad.json"
            bad_p.write_text(json.dumps({
                "version": "1.1.414",
                "generalDiagnostics": [{
                    "file": str(mod), "severity": "error", "rule": "reportReturnType",
                    "range": {"start": {"line": 1}}, "message": "Type \"int\" is not assignable to \"str\"",
                }],
            }), encoding="utf-8")
            rc1, txt1 = TG.check_pyright_gate(budget_path=budget_p, repo_root=root, from_json=bad_p)
            self.assertEqual(rc1, 1)
            self.assertIn("门禁拦截", txt1)
            self.assertIn("labmon/demo.py:2 [ok]", txt1)

            with mock.patch.object(TG, "resolve_pyright_command", return_value=None):
                rc_miss, _p, err = TG.run_pyright_json(repo_root=root)
            self.assertEqual(rc_miss, 2)
            self.assertIn("未找到 pyright", err)

    def test_base_blocks_budget_increase_and_reduced_coverage(self):
        fp = ("labmon/a.py", "f", "reportReturnType", "错误")
        previous = Counter({fp: 1})
        raw = json.dumps(TG.build_pyright_budget_payload(previous))
        old_cfg = {"include": ["labmon/a.py", "labmon/b.py"]}
        with tempfile.TemporaryDirectory() as td, mock.patch.object(TG, "resolve_base", return_value="base"), \
                mock.patch.object(TG, "base_text", side_effect=lambda root, base, path:
                                  raw if path.endswith("budget.json") else json.dumps(old_cfg)):
            root = Path(td)
            cfg = root / "pyrightconfig.json"
            cfg.write_text(json.dumps(old_cfg), encoding="utf-8")
            self.assertEqual(TG.baseline_errors(root, Counter(), cfg, "base"), [])
            for extra in (fp, ("labmon/b.py", "g", "rule", "错误")):
                errors = TG.baseline_errors(root, previous + Counter({extra: 1}), cfg, "base")
                self.assertIn("预算扩大", errors[0])
            for new_cfg in ({"include": ["labmon/a.py"]}, {**old_cfg, "exclude": ["labmon/*.py"]},
                            {**old_cfg, "ignore": ["labmon"]}, {**old_cfg, "exclude": ["labmon/**/*.py"]}):
                cfg.write_text(json.dumps(new_cfg), encoding="utf-8")
                self.assertIn("覆盖缩减", TG.baseline_errors(root, previous, cfg, "base")[0])
            with mock.patch.object(TG, "resolve_base", return_value=None):
                self.assertEqual(TG.baseline_errors(root, previous, cfg, "missing"), [])

    def test_package_move_preserves_only_identical_function_budget(self):
        old = {"m.py", "m_part.py"}
        new = {"m/__init__.py", "m/part.py"}
        before = {"m.py": "def f(): return 1", "m_part.py": "class A:\n    def g(self): return 2"}
        fp = ("m_part.py", "A.g", "rule", '属性缺失 "A*"')
        target = ("m/part.py", "B.g", "rule", '属性缺失 "B*"')
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
                TG, "base_text", side_effect=lambda r, b, p: before[p]):
            root = Path(td)
            (root / "m").mkdir()
            (root / "m/__init__.py").write_text(before["m.py"])
            moved = root / "m/part.py"
            moved.write_text(before["m_part.py"].replace("class A", "class B"))
            budget = Counter({fp: 1})
            self.assertEqual(TG._package_moves(root, "base", old, new, budget), set())
            self.assertEqual(budget, Counter({target: 1}))
            self.assertEqual(TG._package_moves(root, "base", old, new - {"m/part.py"}, budget), old)
            budget = Counter({fp: 1})
            moved.write_text(before["m_part.py"].replace("return 2", "return 3"))
            TG._package_moves(root, "base", old, new, budget)
            self.assertEqual(budget, Counter({fp: 1}))
            moved.write_text("")
            self.assertEqual(TG._package_moves(root, "base", old, new, budget), old)

    def test_native_tsc_uses_cpu_slot_only_for_pinned_package(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exe = str(root / "bin" / "tsc")
            with mock.patch.object(TG, "acquire_heavy_node_lock") as heavy, mock.patch.object(TG, "acquire_cpu_slot") as cpu, \
                    mock.patch.object(TG.runner, "run_captured_tree", return_value=mock.Mock(returncode=0, stdout="", stderr="")):
                for version in ("6", TG.PINNED_TYPESCRIPT_VERSION):
                    (root / "package.json").write_text(json.dumps(dict(name="typescript", version=version)), encoding="utf-8")
                    self.assertEqual(TG.run_checkjs_gate(tsc_bin=exe)[0], 0)
                heavy.assert_called_once()
                cpu.assert_called_once()

    def test_checkjs_gate_mocked_outcomes(self) -> None:
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, LABMON_TEST_SLOT_POOL_DIR=td):
            cfg = Path(td) / "jsconfig.json"
            cfg.write_text('{"compilerOptions":{"checkJs":true,"noEmit":true}}', encoding="utf-8")
            with mock.patch.object(TG.shutil, "which", return_value=None):
                rc_miss, txt_miss = TG.run_checkjs_gate(cfg, repo_root=Path(td))
            self.assertEqual(rc_miss, 2)
            self.assertIn("未找到 tsc", txt_miss)

            ok_proc = mock.Mock(returncode=0, stdout="", stderr="")
            with mock.patch.object(TG.runner, "run_captured_tree", return_value=ok_proc):
                rc_ok, txt_ok = TG.run_checkjs_gate(cfg, repo_root=Path(td), tsc_bin="tsc")
            self.assertEqual(rc_ok, 0)
            self.assertIn("零类型报错", txt_ok)

            bad_proc = mock.Mock(returncode=2, stdout="a.js(1,7): error TS2322: Type 'string' is not assignable to type 'number'.\n", stderr="")
            with mock.patch.object(TG.runner, "run_captured_tree", return_value=bad_proc):
                rc_bad, txt_bad = TG.run_checkjs_gate(cfg, repo_root=Path(td), tsc_bin="tsc")
            self.assertEqual(rc_bad, 1)
            self.assertIn("门禁拦截", txt_bad)
            self.assertIn("TS2322", txt_bad)


class TypeGateLargeTest(LargeTest):
    """端到端验证 pyright 与前端 checkJs 真实子进程阻断能力（CI 3.11 带 LABMON_REQUIRE_TSC=1 必跑）。"""

    def test_repo_budget_against_base(self):
        # 完整检出的测试任务也检查一次，覆盖静态检查任务只能浅检出的场景。
        counts, _ = TG.load_pyright_budget()
        self.assertEqual(TG.baseline_errors(REPO, counts, TG.DEFAULT_PYRIGHT_CONFIG), [])

    def test_real_pyright_blocks_new_type_error_when_available(self) -> None:
        if not TG.resolve_pyright_command():
            if os.environ.get("LABMON_REQUIRE_PYRIGHT") == "1":
                self.fail("已启用 LABMON_REQUIRE_PYRIGHT=1，但未找到 pyright")
            self.skipTest("本机未安装 pyright，跳过真实 pyright 端到端阻断验证")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "pyrightconfig.json").write_text(
                json.dumps({"pythonVersion": "3.11", "typeCheckingMode": "basic", "include": ["m.py"]}),
                encoding="utf-8",
            )
            mod = root / "m.py"
            mod.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            budget_p = root / "budget.json"
            TG.write_pyright_budget(Counter(), budget_path=budget_p)

            rc_ok, _ = TG.check_pyright_gate(config_path=root / "pyrightconfig.json", budget_path=budget_p, repo_root=root)
            self.assertEqual(rc_ok, 0)

            mod.write_text("def add(a: int, b: int) -> int:\n    return 'not-int'\n", encoding="utf-8")
            rc_bad, txt_bad = TG.check_pyright_gate(config_path=root / "pyrightconfig.json", budget_path=budget_p, repo_root=root)
            self.assertEqual(rc_bad, 1)
            self.assertIn("m.py:2 [add]", txt_bad)

    def test_real_checkjs_passes_repo_and_blocks_type_error(self) -> None:
        if not shutil.which("tsc"):
            if os.environ.get("LABMON_REQUIRE_TSC") == "1":
                self.fail("已启用 LABMON_REQUIRE_TSC=1，但未找到 tsc")
            self.skipTest("本机未安装 tsc，跳过真实 checkJs 端到端阻断验证")

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_repo = TG.main(["checkjs", "--config", str(TG.DEFAULT_JSCONFIG)])
        self.assertEqual(rc_repo, 0, buf.getvalue())

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "jsconfig.json"
            cfg.write_text(
                json.dumps({"compilerOptions": {"target": "ES2022", "allowJs": True, "checkJs": True, "noEmit": True, "types": []}, "include": ["bad.js"]}),
                encoding="utf-8",
            )
            (root / "bad.js").write_text("/** @type {number} */\nconst broken = 'wrong';\n", encoding="utf-8")
            rc_bad, txt_bad = TG.run_checkjs_gate(cfg, repo_root=root)
            self.assertEqual(rc_bad, 1)
            self.assertIn("TS2322", txt_bad)


if __name__ == "__main__":
    unittest.main()
