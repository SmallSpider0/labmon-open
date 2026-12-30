"""分级文档预算。按磁盘上的 UTF-8 字节计，按需概念页只提示拆分。"""
import io
import re
from contextlib import redirect_stdout
from pathlib import Path

from tests.sizes import SmallTest

ROOT = Path(__file__).resolve().parents[1]
# 路径或通配符 → 提醒起点、硬上限
BUDGETS = {
    "AGENTS.md": (14_400, 16_000),
    "skills/lab-experiments/SKILL.md": (11_250, 12_500),
    "docs/concepts.md": (56_000, 64_000),
    "docs/dev-workflow.md": (12_600, 14_000),
    "CONTRIBUTING.md": (7_200, 8_000),
    ".github/pull_request_template.md": (3_150, 3_500),
    "docs/workflow/*.md": (18_000, 24_000),
    "docs/concepts/*.md": (80_000, None),
}


def section_sizes(data: bytes) -> str:
    sections = re.split(rb"(?m)(?=^#{1,6} )", data)
    sizes = []
    for section in sections:
        if section:
            title = section.split(b"\n", 1)[0].decode("utf-8") if section.startswith(b"#") else "前言"
            sizes.append((len(section), title))
    return "、".join(f"{title} {size:,} B" for size, title in sorted(sizes, reverse=True)[:5])


def check_document(rel: str, data: bytes) -> str | None:
    pattern = rel if rel in BUDGETS else Path(rel).with_name("*.md").as_posix()
    warning, limit = BUDGETS[pattern]
    size = len(data)
    if size < warning:
        return None
    label = f"{rel} {size:,} B"
    if limit is not None:
        if size > limit:
            return f"{label}，超过硬上限 {limit:,} B，请精简或下沉细则"
        print(f"提示：{label}，余量 {limit - size:,} B")
    elif size >= 96_000:
        print(f"重点提示：{label}，建议按职责拆页。较大章节体积：{section_sizes(data)}")
    else:
        print(f"提示：{label}，按需加载，可考虑拆页")
    return None


class DocBudgetTest(SmallTest):
    def test_repository(self):
        errors = []
        for pattern in BUDGETS:
            paths = sorted(ROOT.glob(pattern))
            self.assertTrue(paths, f"{pattern} 未匹配文档")
            for path in paths:
                if error := check_document(path.relative_to(ROOT).as_posix(), path.read_bytes()):
                    errors.append(error)
        self.assertEqual(errors, [], "\n".join(errors))

    def test_hard_limits_count_bytes(self):
        for path, limit in (("AGENTS.md", 16_000), ("docs/concepts.md", 64_000)):
            data = "字".encode("utf-8") + b"x" * (limit - 3)
            with self.subTest(path=path), redirect_stdout(io.StringIO()) as out:
                self.assertIsNone(check_document(path, data))
                self.assertIn("余量 0 B", out.getvalue())
                self.assertIn("超过硬上限", check_document(path, data + b"x"))

    def test_on_demand_only_advises(self):
        for size, message in ((80_001, "提示"), (96_000, "重点提示")):
            with self.subTest(size=size), redirect_stdout(io.StringIO()) as out:
                data = "## 示例\n".encode("utf-8").ljust(size, b"x")
                self.assertIsNone(check_document("docs/concepts/AGENTS.md", data))
                self.assertIn(message, out.getvalue())
                if size >= 96_000:
                    self.assertIn("示例 96,000 B", out.getvalue())
