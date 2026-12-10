"""轻量标准库黄金文件比对与更新帮手（Part of #897 T3，零第三方依赖）。

用法：
    assert_golden(self, "deps_board_v1.json", payload)
    LABMON_UPDATE_GOLDEN=1 python -m unittest tests.test_cross_host_deps
"""
from __future__ import annotations

import difflib
import json
import os
from pathlib import Path
from typing import Any

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
UPDATE_GOLDEN_ENV = "LABMON_UPDATE_GOLDEN"


def _render_golden(actual: Any, *, is_json: bool) -> str:
    if is_json:
        return json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    text = str(actual).replace("\r\n", "\n").replace("\r", "\n")
    return text if (not text or text.endswith("\n")) else text + "\n"


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def assert_golden(
    case: Any,
    rel_name: str,
    actual: Any,
    *,
    golden_dir: Path | str | None = None,
    json_mode: bool | None = None,
) -> Path:
    """将 actual 规范化后与 tests/golden/<rel_name> 比对；LABMON_UPDATE_GOLDEN=1 时重写基线。"""
    base = GOLDEN_DIR if golden_dir is None else Path(golden_dir)
    target = base / rel_name
    is_json = (target.suffix.lower() == ".json" or isinstance(actual, (dict, list))) if json_mode is None else bool(json_mode)
    rendered = _render_golden(actual, is_json=is_json)

    if os.environ.get(UPDATE_GOLDEN_ENV) == "1":
        _write_lf(target, rendered)
        return target

    hint = f"若预期输出已变更，可执行 {UPDATE_GOLDEN_ENV}=1 python -m unittest {case.id()} 刷新黄金文件。"
    if not target.is_file():
        case.fail(f"黄金文件不存在：{target}\n{hint}")

    expected = target.read_text(encoding="utf-8").replace("\r\n", "\n")
    if expected != rendered:
        diff = "".join(difflib.unified_diff(
            expected.splitlines(keepends=True),
            rendered.splitlines(keepends=True),
            fromfile=f"golden/{rel_name}",
            tofile=f"actual/{rel_name}",
        ))
        case.fail(f"黄金文件不匹配（{rel_name}）：\n{diff}\n{hint}")
    return target
