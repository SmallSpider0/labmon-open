"""主机能力模型防回退棘轮测试与工作流契约校验（#690 U1 / #704）。

- 逐文件统计 labmon/ 下非注释/非文档字符串代码行里 6 个旧谓词模式的出现次数：
  `is_standalone(`、`is_agent(`、`.get("ephemeral")`、`h.ephemeral`、`member_auto`、`isColabHost`；
- 基线存在 tests/caps_ratchet.json，只许降不许升（未入表文件基线视为 0）；
- 白名单仅含 labmon/config.py、labmon/caps.py、labmon/link.py；
- 校验 docs/concepts.md、AGENTS.md、.github/pull_request_template.md、docs/workflow.html、README.md 静态契约。
"""
from __future__ import annotations

import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = Path(__file__).resolve().parent / "caps_ratchet.json"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import _repo_scan as SCAN  # noqa: E402
from tests.sizes import LargeTest, SmallTest  # noqa: E402
from tests._repo_scan import (  # noqa: E402
    py_code_lines as _py_code_lines,
    strip_js_html_comments as _strip_js_html_comments,
)

WHITELIST: frozenset[str] = frozenset({
    "labmon/config.py",
    "labmon/caps.py",
    "labmon/link.py",
})

PATTERNS: dict[str, re.Pattern[str]] = {
    "is_standalone(": re.compile(r"\bis_standalone\("),
    "is_agent(": re.compile(r"\bis_agent\("),
    '.get("ephemeral")': re.compile(r"""\.get\(\s*["']ephemeral["']"""),
    "h.ephemeral": re.compile(r"\b[A-Za-z_]\w*\.ephemeral\b"),
    "member_auto": re.compile(r"\bmember_auto\b"),
    "isColabHost": re.compile(r"\bisColabHost\b"),
}


_ANY_PATTERN_RE = re.compile("|".join(f"(?:{rx.pattern})" for rx in PATTERNS.values()))


def count_in_lines(lines: list[str] | tuple[str, ...]) -> dict[str, int]:
    """统计已剥离注释的代码行中各旧谓词模式的出现次数。"""
    counts: dict[str, int] = {}
    for ln in lines:
        if not _ANY_PATTERN_RE.search(ln):
            continue
        for key, rx in PATTERNS.items():
            hits = len(rx.findall(ln))
            if hits:
                counts[key] = counts.get(key, 0) + hits
    return counts


def count_in_text(src: str, suffix: str) -> dict[str, int]:
    """统计单份源码中各旧谓词模式的出现次数（忽略注释与 Python docstring）。"""
    if suffix == ".py":
        lines = _py_code_lines(src)
    else:
        cleaned = _strip_js_html_comments(src, is_html=(suffix == ".html"))
        lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    return count_in_lines(lines)


def scan_repo(root: Path = ROOT) -> dict[str, dict[str, int]]:
    """扫描 labmon/ 下所有非白名单 .py / .js / .html 文件的旧谓词计数。"""
    result: dict[str, dict[str, int]] = {}
    for _p, rel in SCAN.iter_files(root, "labmon", (".py", ".js", ".html")):
        if rel in WHITELIST:
            continue
        counts = count_in_lines(SCAN.code_lines(root, rel))
        if counts:
            result[rel] = {k: counts[k] for k in sorted(counts)}
    return result


def check_ratchet(actual: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]) -> list[str]:
    """比较实际计数与基线，返回所有超限项（actual > baseline）的错误说明。"""
    errors: list[str] = []
    for rel in sorted(set(actual) | set(baseline)):
        if rel in WHITELIST:
            continue
        act_f = actual.get(rel, {})
        base_f = baseline.get(rel, {})
        for key in sorted(set(act_f) | set(base_f)):
            a = int(act_f.get(key, 0))
            b = int(base_f.get(key, 0))
            if a > b:
                errors.append(
                    f"{rel}: 模式 {key!r} 出现 {a} 次，超过棘轮基线 {b} 次"
                    "（请改用 labmon.caps.host_caps / caps_of_entry / supports）"
                )
    return errors


class CapsRatchetTest(SmallTest):
    """防回退棘轮与工作流静态契约校验。"""

    def test_pool_job_limit_protocol(self):
        from labmon import caps
        from labmon.worker import common, pure
        self.assertEqual(pure.JOB_GUARD_CAP, "jobguard1")
        self.assertIn(pure.JOB_GUARD_CAP, common.CAPS)
        self.assertIn("pool_job_limit", caps.FEATURE_NEEDS)
        self.assertEqual(pure.MIGRATE_CAP, "jobmigrate1")
        self.assertIn(pure.MIGRATE_CAP, common.CAPS)
        self.assertIn("pool_auto_migrate", caps.FEATURE_NEEDS)

    def test_scratch_protocol(self):
        from labmon import caps
        from labmon.worker import common
        self.assertEqual(common.SCRATCH_CAP, "scratch1")
        self.assertIn(common.SCRATCH_CAP, common.CAPS)
        self.assertIn(common.SCRATCH_CAP, caps.FEATURE_NEEDS)

    def test_baseline_schema_valid(self):
        raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        files = raw.get("files")
        self.assertIsInstance(files, dict, "caps_ratchet.json 缺少 files 字典")
        for rel, counts in files.items():
            self.assertNotIn(rel, WHITELIST, f"白名单文件不应出现在基线中：{rel}")
            self.assertTrue((ROOT / rel).is_file(), f"基线中引用的文件不存在：{rel}")
            self.assertIsInstance(counts, dict)
            for key, val in counts.items():
                self.assertIn(key, PATTERNS, f"未知模式键：{key}")
                self.assertIsInstance(val, int)
                self.assertGreaterEqual(val, 0)

    def test_ratchet_scanner_semantics(self):
        # 1. Python 注释与 docstring 不应触发计数，真实代码行必须触发
        py_src = '''"""文档里提到 is_standalone(h) 与 member_auto 不算数。"""

def f(h):
    """docstring: is_agent(h) h.get("ephemeral")"""
    # 注释里的 is_standalone(h) 与 member_auto 不算数
    if is_standalone(h) and not is_agent(h):  # 行尾注释里的 is_standalone(h) 也不算数
        return h.get("ephemeral") or h.get("member_auto")
    return False
'''
        c_py = count_in_text(py_src, ".py")
        self.assertEqual(
            c_py,
            {
                "is_standalone(": 1,
                "is_agent(": 1,
                '.get("ephemeral")': 1,
                "member_auto": 1,
            },
        )

        # 2. JS 注释与 HTML 注释不应触发计数，真实 JS 表达式必须触发
        js_src = '''
// 注释里的 h.ephemeral 和 isColabHost 不算数
/* 块注释
   x.ephemeral isColabHost(h)
*/
const url = "https://example.test/a";
if (h.ephemeral && isColabHost(h) && !cur.member_auto) {
  return x.ephemeral;
}
'''
        c_js = count_in_text(js_src, ".js")
        self.assertEqual(c_js, {"h.ephemeral": 2, "isColabHost": 1, "member_auto": 1})

        html_src = '<!-- h.ephemeral isColabHost --><script>if (h.ephemeral) isColabHost(h);</script>'
        c_html = count_in_text(html_src, ".html")
        self.assertEqual(c_html, {"h.ephemeral": 1, "isColabHost": 1})

        # 3. 升高必败、降低通过、未入表文件新增必败、白名单豁免
        base = {"labmon/foo.py": {"is_standalone(": 2}}
        self.assertEqual(check_ratchet({"labmon/foo.py": {"is_standalone(": 1}}, base), [])
        self.assertEqual(check_ratchet({"labmon/foo.py": {"is_standalone(": 2}}, base), [])
        self.assertTrue(check_ratchet({"labmon/foo.py": {"is_standalone(": 3}}, base))
        self.assertTrue(check_ratchet({"labmon/new_file.py": {"is_agent(": 1}}, base))
        self.assertEqual(check_ratchet({"labmon/caps.py": {"is_standalone(": 99}}, base), [])

    def test_per_host_capability(self):
        from labmon import caps
        from labmon.worker import common
        self.assertEqual(caps.PER_HOST_CAP, "per_host1")
        self.assertIn(caps.PER_HOST_CAP, common.CAPS)
        self.assertIn(caps.PER_HOST_CAP, caps.FEATURE_NEEDS)

    def test_workflow_and_concepts_contract(self):
        """校验 Q8 工作流红线与 docs/concepts.md 唯一实现表登记同步。"""
        concepts = (ROOT / "docs" / "concepts.md").read_text(encoding="utf-8")
        for sym in ("labmon/caps.py", "host_caps", "caps_of_entry", "FEATURE_NEEDS", "supports", "host_tags", "CAP_PROFILES"):
            self.assertIn(sym, concepts, f"docs/concepts.md 未登记 {sym}")

        for rel in ("AGENTS.md", ".github/pull_request_template.md", "docs/workflow.html"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("FEATURE_NEEDS", txt, f"{rel} 缺少 FEATURE_NEEDS 核对要求（#690 Q8）")
            self.assertIn("test_caps_ratchet.py", txt, f"{rel} 缺少 test_caps_ratchet.py 棘轮核对要求")

        for rel in ("README.md", "README.en.md"):
            self.assertIn("labmon/caps.py", (ROOT / rel).read_text(encoding="utf-8"), rel)


class CapsSourceScanTest(LargeTest):
    def test_ratchet_no_regressions(self):
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["files"]
        actual = scan_repo(ROOT)
        errors = check_ratchet(actual, baseline)
        self.assertEqual(
            errors,
            [],
            "检测到新增旧主机类别条件判断（违反 #690 U1 棘轮红线）：\n  - " + "\n  - ".join(errors),
        )

if __name__ == "__main__":
    unittest.main()
