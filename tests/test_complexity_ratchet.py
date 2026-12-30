"""函数增量门禁的计分样例、边界与真实工作树回归。"""
import io
import os
import tempfile
from contextlib import redirect_stdout
from dataclasses import replace
from datetime import date
from pathlib import Path
from unittest.mock import patch

from tests.sizes import LargeTest, SmallTest
from tools import complexity_gate as gate
from tools import gate_base

FILE = "labmon/example.py"


def branches(n):
    return "def f(x):\n" + "".join(f"    if x == {i}: return {i}\n" for i in range(n))


class ComplexityTest(SmallTest):
    def test_formula_and_independent_scopes(self):
        source = """class A:
    async def f(self, x):
        def inner(y):
            return y if y else 0
        if x and x.a and x.b:
            for y in x:
                if y: return inner(y)
        elif x is None:
            return None
"""
        found = gate.measure(source)
        self.assertEqual(found["A.f"].metrics, gate.Metrics(7, 8, 3, 6))
        self.assertEqual(found["A.f.inner"].metrics, gate.Metrics(2, 1, 1, 1))

    def test_match_except_and_comprehension(self):
        source = """def f(x):
    try:
        match x:
            case 1: return 1
            case y if y: return 2
            case _: return 0
    except ValueError:
        return [z for z in x if z]
"""
        self.assertEqual(gate.measure(source)["f"].metrics, gate.Metrics(6, 8, 3, 10))

    def test_layout_and_declarations(self):
        generated = "    table = {\n" + "".join(f"        {i}: '值',\n" for i in range(200)) + "    }\n"
        before = "def f():\n    return run(1, 2)\n"
        after = "def f():\n    '说明'\n\n    # 注释\n" + generated + "    return run(1,\n               2)\n"
        self.assertEqual(gate.measure(before), gate.measure(after))
        self.assertEqual(gate.measure(after)["f"].metrics.lloc, 1)
        self.assertEqual(gate.compare({}, {FILE: after}), [])

    def test_thresholds_and_long_flat_code(self):
        for metrics, blocked in [
            ((15, 25, 5, 150), False), ((16, 15, 2, 20), True), ((12, 26, 4, 40), True),
            ((7, 21, 6, 20), True), ((10, 15, 3, 151), False), ((11, 15, 3, 151), True),
        ]:
            self.assertEqual(gate.Metrics(*metrics).over_limit(), blocked)
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(gate.compare({}, {FILE: "def f():\n" + "    run()\n" * 151}), [])
            self.assertIn("LLOC=151", out.getvalue())
        errors = gate.compare({}, {FILE: branches(15)})
        self.assertIn(FILE + ":1:f", errors[0])
        self.assertIn("提取", errors[0])

    def test_existing_changes(self):
        old = {FILE: branches(16)}
        with redirect_stdout(io.StringIO()) as out:
            for change in (-1, 0, 1, 2):
                self.assertEqual(gate.compare(old, {FILE: branches(16 + change)}), [])
            self.assertIn("小修", out.getvalue())
        self.assertIn("ΔCC=+3", gate.compare(old, {FILE: branches(19)})[0])
        deep = "def f(x):\n" + "".join("    " * n + "if x:\n" for n in range(1, 7))
        before = {FILE: deep + "    " * 7 + "return x\n"}
        deeper = deep + "    " * 7 + "if x: return x\n"
        self.assertIn("嵌套变化=+1", gate.compare(before, {FILE: deeper})[0])
        same_depth = before[FILE] + "    " * 6 + "if x: return x\n"
        self.assertIn("ΔCog=+6", gate.compare(before, {FILE: same_depth})[0])

    def test_small_fix_counts_added_statements_instead_of_net_lines(self):
        old = gate.measure(branches(16) + "    old()\n" * 21)["f"]
        for added in (20, 21):
            current = gate.measure(branches(16) + "    new()\n" * added)["f"]
            rule, message = gate.classify(current, old)
            self.assertEqual(rule, "")
            self.assertEqual("小修" in message, added == 20)
            self.assertIn(f"新增有效行={added}", message)

    def test_migration_cannot_hide_a_copy(self):
        old = {FILE: branches(16)}
        moved = {"labmon/b.py": branches(16).replace("def f", "def g")}
        self.assertEqual(gate.compare(old, moved), [])
        self.assertTrue(gate.compare(old, {**old, **moved}))
        self.assertTrue(gate.compare(old, {"labmon/b.py": branches(19)}))

    def test_exemption_expiry_match_and_maximum(self):
        today = date(2030, 1, 2)
        ex = gate.Exemption("new", FILE, "f", gate.Metrics(16, 15, 1, 30), "待拆分分发逻辑", "维护组", today)

        def check(entry, source=branches(15)):
            return gate.compare({}, {FILE: source}, (entry,), today=today)

        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(check(ex), [])
            self.assertIn("限期豁免", out.getvalue())
        self.assertIn("超出豁免上限", check(ex, branches(16))[0])
        self.assertIn("清理失效豁免", check(ex, branches(1))[0])
        self.assertIn("过期", check(replace(ex, expires=date(2030, 1, 1)))[0])
        self.assertIn("无效", check(replace(ex, owner=""))[0])

    def test_existing_exemption_in_worktree(self):
        ex = gate.Exemption("new", FILE, "f", gate.Metrics(16, 15, 1, 30), "待拆分", "维护组", date.today())
        with tempfile.TemporaryDirectory() as tmp, patch.object(gate, "resolve_base", return_value="base"), \
                patch.object(gate, "changed_sources", return_value={}) as changes:
            root = Path(tmp)
            target = root / FILE
            target.parent.mkdir()
            (target.parent / "unrelated.py").write_text("不应解析(", encoding="utf-8")
            with patch.object(gate, "EXEMPTIONS", (ex,)):
                self.assertIn("清理失效豁免", gate.check(root)[0])
                target.write_text(branches(15), encoding="utf-8")
                self.assertEqual(gate.check(root), [])
                changes.return_value = {FILE: branches(15)}
                target.write_text("# 仅改注释\n" + branches(15), encoding="utf-8")
                self.assertEqual(gate.check(root), [])
                for source in ("def g(): pass\n", branches(14)):
                    with self.subTest(source=source):
                        target.write_text(source, encoding="utf-8")
                        self.assertIn("清理失效豁免", gate.check(root)[0])
            changes.return_value = {}
            target.write_text(branches(16), encoding="utf-8")
            with patch.object(gate, "EXEMPTIONS", (replace(ex, rule="growth"),)):
                self.assertIn("超出豁免上限", gate.check(root)[0])
            with patch.object(gate, "EXEMPTIONS", (replace(ex, expires=date.min),)):
                self.assertIn("已过期", gate.check(root)[0])

    def test_growth_exemption_without_delta_or_base(self):
        ex = gate.Exemption("growth", FILE, "f", gate.Metrics(16, 15, 1, 30), "待拆分", "维护组", date.today())
        for previous in (None, {FILE: branches(15)}):
            with self.subTest(previous=previous), redirect_stdout(io.StringIO()):
                self.assertEqual(gate.compare(previous, {FILE: branches(15)}, (ex,)), [])
                self.assertIn("超出豁免上限", gate.compare(previous, {FILE: branches(16)}, (ex,))[0])

    def test_git_base_and_worktree_paths(self):
        with patch.dict(os.environ, LABMON_COMPLEXITY_BASE="branch"), patch.object(
                gate_base, "_git", side_effect=["123", "123", "M\0labmon/a.py\0A\0labmon/b.py\0", "old", "labmon/c.py\0"]) as git:
            root = Path(".")
            base = gate_base.resolve_base(root)
            self.assertIn("branch^{commit}", git.call_args_list[0].args)
            self.assertEqual(gate_base.changed_sources(root, base),
                             {"labmon/a.py": "old", "labmon/b.py": None, "labmon/c.py": None})

    def test_base_reads_actual_changed_source_and_applies_exemptions(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "labmon").mkdir()
            (root / FILE).write_text(branches(19), encoding="utf-8")
            with patch.object(gate, "resolve_base", return_value="base") as resolve, \
                    patch.object(gate, "changed_sources", return_value={FILE: branches(16)}):
                self.assertIn("[growth]", gate.check(root, "branch")[0])
                resolve.assert_called_once_with(root, "branch")
                ex = gate.Exemption("growth", FILE, "f", gate.Metrics(20, 19, 1, 38), "待提取分支", "维护组", date.today())
                with patch.object(gate, "EXEMPTIONS", (ex,)), redirect_stdout(io.StringIO()):
                    self.assertEqual(gate.check(root), [])

    def test_no_base_is_advisory(self):
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()) as out:
            root = Path(tmp)
            (root / "labmon").mkdir()
            (root / FILE).write_text(branches(20), encoding="utf-8")
            with patch.object(gate_base, "_git", side_effect=FileNotFoundError):
                self.assertEqual(gate.check(root), [])
            self.assertIn("仅自检 1 个函数", out.getvalue())


class RepositoryComplexityTest(LargeTest):
    def test_repository(self):
        errors = gate.check()
        self.assertEqual(errors, [], "\n".join(errors))
