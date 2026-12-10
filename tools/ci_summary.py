"""CI 按尺寸并行测试汇总门控与测试/源码增量比统计（Part of #897 T6，纯标准库）。

职责：
1. `write-fast-gate`：在 tests-fast 结尾按步骤真实 outcome 写入门控标记（仅全部 success 时为 true）；
2. `summarize`：在轻量汇总 job `tests` 中校验 fast/large 作业未取消、报告与门控全部通过、
   两路用例总数满足零漏跑零重叠断言，合并尺寸耗时表与全局最慢 20 项写入 `$GITHUB_STEP_SUMMARY`，
   并在 pull_request（Python 3.11）下展示 `git diff --numstat` 的测试/源码新增行数比（不阻断 CI）。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

ALL_SIZE_BUCKETS: tuple[str, ...] = ("small", "medium", "large", "unclassified")
_RENAME_BRACE_RE = re.compile(r"\{[^{}]*=>\s*([^{}]*)\}")
_SOURCE_PREFIXES: tuple[str, ...] = ("labmon/", "tools/")
_TEST_PREFIX: str = "tests/"
_RATIO_WARN_THRESHOLD: float = 2.0


def _write_utf8_lf(path: Path, text: str, *, append: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = "a" if append else "w"
    with open(path, mode, encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def write_fast_gate(
    output_path: Path,
    *,
    flake8_outcome: str,
    tests_outcome: str,
    sim_outcome: str,
) -> dict[str, bool]:
    """按各步骤真实 outcome 写出 fast 门控标记，绝不在失败/跳过时置 true。"""
    payload = {
        "flake8_ok": str(flake8_outcome).strip().lower() == "success",
        "tests_ok": str(tests_outcome).strip().lower() == "success",
        "sim_ok": str(sim_outcome).strip().lower() == "success",
    }
    _write_utf8_lf(output_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload


def _load_json_dict(path: Path | None, label: str, errors: list[str]) -> dict[str, Any] | None:
    if path is None or not path.is_file():
        errors.append(f"缺少 {label} 文件：{path}")
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        errors.append(f"读取 {label} 失败（{path}）：{exc}")
        return None
    if not isinstance(raw, dict):
        errors.append(f"{label} 格式错误：顶层必须为 JSON 对象")
        return None
    return raw


def _normalize_numstat_path(raw_path: str) -> str:
    """将 git diff --numstat 中的重命名路径规范化为目标路径。"""
    path = raw_path.strip()
    if "=>" in path:
        if "{" in path and "}" in path:
            path = _RENAME_BRACE_RE.sub(r"\1", path)
        else:
            path = path.split("=>", 1)[1].strip()
    path = path.replace("\\", "/")
    while "//" in path:
        path = path.replace("//", "/")
    return path.lstrip("/")


def compute_numstat_ratio(numstat_text: str) -> dict[str, Any]:
    """解析 `git diff --numstat` 文本，计算 tests/ 与 labmon/·tools/ 的新增行数比。"""
    test_added = 0
    source_added = 0
    test_files = 0
    source_files = 0
    for line in numstat_text.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t", 2)
        if len(parts) < 3:
            continue
        added_str, _deleted_str, raw_path = parts
        if added_str == "-":
            continue
        try:
            added = int(added_str)
        except ValueError:
            continue
        norm = _normalize_numstat_path(raw_path)
        if norm.startswith(_TEST_PREFIX):
            test_added += added
            test_files += 1
        elif norm.startswith(_SOURCE_PREFIXES):
            source_added += added
            source_files += 1

    ratio: float | None = (test_added / source_added) if source_added > 0 else None
    warn = bool(ratio is not None and ratio > _RATIO_WARN_THRESHOLD)
    return {
        "test_added": test_added,
        "source_added": source_added,
        "test_files": test_files,
        "source_files": source_files,
        "ratio": round(ratio, 2) if ratio is not None else None,
        "warn": warn,
    }


def _run_git_numstat(diff_base: str, cwd: Path | None = None) -> tuple[str | None, str | None]:
    """执行 `git diff --numstat <diff_base> HEAD`，失败仅返回错误消息而不阻断 CI。"""
    try:
        proc = subprocess.run(
            ["git", "diff", "--numstat", diff_base, "HEAD"],
            cwd=str(cwd) if cwd is not None else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if proc.returncode != 0:
        msg = (proc.stderr or "").strip() or f"exit={proc.returncode}"
        return None, msg
    return proc.stdout, None


def _extract_test_records(report: dict[str, Any]) -> list[dict[str, Any]]:
    items = report.get("tests")
    if isinstance(items, list) and items:
        return [x for x in items if isinstance(x, dict)]
    slowest = report.get("slowest")
    if isinstance(slowest, list):
        return [x for x in slowest if isinstance(x, dict)]
    return []


def _check_zero_miss_zero_overlap(
    fast: dict[str, Any],
    large: dict[str, Any],
    errors: list[str],
) -> dict[str, int]:
    """零漏跑与零重叠断言：校验 fast 与 large 100% 互斥覆盖全部已发现用例。"""
    try:
        fast_total = int(fast["total"])
        fast_filtered = int(fast["filtered_out"])
        large_total = int(large["total"])
        large_filtered = int(large["filtered_out"])
    except (KeyError, TypeError, ValueError) as exc:
        errors.append(f"报告缺少用例计数整数字段：{exc}")
        return {"fast_total": 0, "large_total": 0, "discovered_fast": 0, "discovered_large": 0}

    discovered_fast = fast_total + fast_filtered
    discovered_large = large_total + large_filtered
    combined = fast_total + large_total

    if combined != discovered_fast:
        errors.append(
            f"零漏跑/零重叠断言失败：fast.total({fast_total}) + large.total({large_total}) = {combined} "
            f"!= fast.total + fast.filtered_out ({discovered_fast})"
        )
    if discovered_fast != discovered_large:
        errors.append(
            f"两路用例发现总数不一致：fast({discovered_fast}) != large({discovered_large})"
        )
    if combined <= 0:
        errors.append("合并后总用例数为 0，疑似测试发现异常")

    fast_ids = {str(r.get("id")) for r in fast.get("tests", []) if isinstance(r, dict) and r.get("id")}
    large_ids = {str(r.get("id")) for r in large.get("tests", []) if isinstance(r, dict) and r.get("id")}
    overlap = sorted(fast_ids & large_ids)
    if overlap:
        sample = ", ".join(overlap[:5])
        errors.append(f"检测到 fast 与 large 存在重复执行的用例（共 {len(overlap)} 项，示例：{sample}）")

    return {
        "fast_total": fast_total,
        "large_total": large_total,
        "discovered_fast": discovered_fast,
        "discovered_large": discovered_large,
    }


def merge_reports(
    fast: dict[str, Any] | None,
    large: dict[str, Any] | None,
    *,
    slowest_n: int = 20,
) -> dict[str, Any]:
    """合并 fast 与 large 两份测试报告的尺寸耗时与全局最慢列表。"""
    reports = [r for r in (fast, large) if isinstance(r, dict)]
    sizes: dict[str, dict[str, Any]] = {
        b: {"count": 0, "duration_s": 0.0} for b in ALL_SIZE_BUCKETS
    }
    total = passed = skipped = failed = errors_cnt = 0
    sum_duration = 0.0
    max_duration = 0.0
    all_records: list[dict[str, Any]] = []

    for rep in reports:
        total += int(rep.get("total", 0))
        passed += int(rep.get("passed", 0))
        skipped += int(rep.get("skipped", 0))
        failed += int(rep.get("failed", 0))
        errors_cnt += int(rep.get("errors", 0))
        dur = float(rep.get("duration_s", 0.0))
        sum_duration += dur
        max_duration = max(max_duration, dur)
        rep_sizes = rep.get("sizes")
        if isinstance(rep_sizes, dict):
            for bucket in ALL_SIZE_BUCKETS:
                info = rep_sizes.get(bucket)
                if isinstance(info, dict):
                    sizes[bucket]["count"] += int(info.get("count", 0))
                    sizes[bucket]["duration_s"] += float(info.get("duration_s", 0.0))
        all_records.extend(_extract_test_records(rep))

    for bucket in sizes.values():
        bucket["duration_s"] = round(bucket["duration_s"], 4)

    ranked = sorted(
        all_records,
        key=lambda r: (-float(r.get("duration_s", 0.0)), str(r.get("id", ""))),
    )
    return {
        "total": total,
        "passed": passed,
        "skipped": skipped,
        "failed": failed,
        "errors": errors_cnt,
        "sum_duration_s": round(sum_duration, 4),
        "wall_duration_s": round(max_duration, 4),
        "sizes": sizes,
        "slowest": ranked[: max(0, slowest_n)],
    }


def format_ci_summary_md(
    *,
    python_version: str,
    ok: bool,
    errors: Sequence[str],
    merged: dict[str, Any],
    fast_gate: dict[str, Any] | None,
    ratio_info: dict[str, Any] | None = None,
    ratio_error: str | None = None,
) -> str:
    """生成写入 `$GITHUB_STEP_SUMMARY` 的 Markdown 汇总报告。"""
    status_word = "PASS" if ok else "FAIL"
    lines = [
        f"## CI 测试汇总（Python {python_version} | {status_word}）",
        "",
    ]
    if errors:
        lines.append("### 门控拦截原因")
        lines.append("")
        for err in errors:
            lines.append(f"- {err}")
        lines.append("")

    gate_flake8 = "PASS" if (fast_gate and fast_gate.get("flake8_ok") is True) else "FAIL"
    gate_sim = "PASS" if (fast_gate and fast_gate.get("sim_ok") is True) else "FAIL"
    lines.extend([
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 总用例数（fast + large） | {merged['total']} |",
        f"| 通过 / 跳过 / 失败 / 错误 | {merged['passed']} / {merged['skipped']} / {merged['failed']} / {merged['errors']} |",
        f"| 门控：`flake8` / `sim (20 seeds)` | {gate_flake8} / {gate_sim} |",
        f"| 累计耗时 / 并行估算墙钟 | {merged['sum_duration_s']:.2f}s / {merged['wall_duration_s']:.2f}s |",
        "",
        "### 按尺寸耗时汇总",
        "",
        "| 尺寸 | 用例数 | 累计耗时 (s) |",
        "|---|---:|---:|",
    ])
    for bucket in ALL_SIZE_BUCKETS:
        info = merged["sizes"][bucket]
        lines.append(f"| `{bucket}` | {info['count']} | {info['duration_s']:.3f} |")

    slowest = merged.get("slowest") or []
    if slowest:
        lines.extend([
            "",
            f"### 全局最慢的 {len(slowest)} 项用例",
            "",
            "| 耗时 (s) | 尺寸 | 状态 | 用例 |",
            "|---:|---|---|---|",
        ])
        for item in slowest:
            lines.append(
                f"| {float(item.get('duration_s', 0.0)):.3f} "
                f"| `{item.get('size', 'unclassified')}` "
                f"| {item.get('status', 'unknown')} "
                f"| `{item.get('id', '')}` |"
            )

    if ratio_info is not None:
        lines.extend([
            "",
            "### PR 测试/源码新增行数比（仅展示，不阻断 CI）",
            "",
            "| 分类 | 涉及文件数 | 新增行数 |",
            "|---|---:|---:|",
            f"| 测试代码（`tests/`） | {ratio_info['test_files']} | {ratio_info['test_added']} |",
            f"| 源码（`labmon/`、`tools/`） | {ratio_info['source_files']} | {ratio_info['source_added']} |",
            "",
        ])
        ratio = ratio_info.get("ratio")
        if ratio is not None:
            lines.append(f"- 测试/源码新增行数比：**{ratio:.2f}x**")
            if ratio_info.get("warn"):
                lines.append(
                    f"- 提示：比值超过 {_RATIO_WARN_THRESHOLD:g}x，请在 PR 正文「测试增量」栏说明理由（本指标不阻断 CI）。"
                )
        elif ratio_info["test_added"] > 0:
            lines.append("- 源码（`labmon/`、`tools/`）新增 0 行，仅含测试/文档改动，不计比值。")
        else:
            lines.append("- 本 PR 未新增 `tests/` 或 `labmon/`·`tools/` 代码行。")
    elif ratio_error:
        lines.extend([
            "",
            "### PR 测试/源码新增行数比（仅展示，不阻断 CI）",
            "",
            f"- 跳过统计（获取 git diff 失败：{ratio_error}）。",
        ])

    return "\n".join(lines) + "\n"


def evaluate_and_summarize(
    *,
    python_version: str,
    fast_result: str,
    large_result: str,
    fast_report_path: Path,
    fast_gate_path: Path,
    large_report_path: Path,
    summary_out: Path | None = None,
    diff_base: str = "",
    slowest_n: int = 20,
    repo_root: Path | None = None,
) -> tuple[int, str, list[str]]:
    """执行全部门控校验并生成 Markdown 汇总，返回 (exit_code, summary_md, errors)。"""
    errors: list[str] = []

    norm_fast = str(fast_result or "").strip().lower()
    norm_large = str(large_result or "").strip().lower()
    if norm_fast in ("cancelled", "skipped"):
        errors.append(f"上游作业 tests-fast 状态异常：{norm_fast}")
    if norm_large in ("cancelled", "skipped"):
        errors.append(f"上游作业 tests-large 状态异常：{norm_large}")

    fast_report = _load_json_dict(fast_report_path, "tests-fast 报告", errors)
    fast_gate = _load_json_dict(fast_gate_path, "tests-fast 门控标记", errors)
    large_report = _load_json_dict(large_report_path, "tests-large 报告", errors)

    if fast_report is not None and fast_report.get("ok") is not True:
        errors.append(
            f"tests-fast 单测未通过：failed={fast_report.get('failed')}, errors={fast_report.get('errors')}"
        )
    if large_report is not None and large_report.get("ok") is not True:
        errors.append(
            f"tests-large 单测未通过：failed={large_report.get('failed')}, errors={large_report.get('errors')}"
        )

    if fast_gate is not None:
        if fast_gate.get("flake8_ok") is not True:
            errors.append("tests-fast 的 flake8 检查未通过")
        if "tests_ok" in fast_gate and fast_gate.get("tests_ok") is not True:
            errors.append("tests-fast 的 small,medium 测试步骤未通过")
        if fast_gate.get("sim_ok") is not True:
            errors.append("tests-fast 的 sim（20 种子不变量模拟）未通过")

    if fast_report is not None and large_report is not None:
        _check_zero_miss_zero_overlap(fast_report, large_report, errors)

    merged = merge_reports(fast_report, large_report, slowest_n=slowest_n)

    ratio_info: dict[str, Any] | None = None
    ratio_error: str | None = None
    if diff_base.strip():
        out_text, err_text = _run_git_numstat(diff_base.strip(), cwd=repo_root)
        if out_text is not None:
            ratio_info = compute_numstat_ratio(out_text)
        else:
            ratio_error = err_text or "未知错误"

    ok = len(errors) == 0
    md = format_ci_summary_md(
        python_version=python_version,
        ok=ok,
        errors=errors,
        merged=merged,
        fast_gate=fast_gate,
        ratio_info=ratio_info,
        ratio_error=ratio_error,
    )
    if summary_out is not None:
        _write_utf8_lf(summary_out, md, append=True)
    return (0 if ok else 1), md, errors


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tools/ci_summary.py",
        description="labmon CI 测试门控与汇总摘要工具",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_gate = sub.add_parser("write-fast-gate", help="记录 tests-fast 门控标记 JSON")
    p_gate.add_argument("--output", required=True, help="输出 JSON 路径")
    p_gate.add_argument("--flake8-outcome", required=True, help="flake8 步骤 outcome")
    p_gate.add_argument("--tests-outcome", required=True, help="small,medium 测试步骤 outcome")
    p_gate.add_argument("--sim-outcome", required=True, help="sim 模拟步骤 outcome")

    p_sum = sub.add_parser("summarize", help="合并 fast/large 报告并执行门控断言")
    p_sum.add_argument("--python-version", required=True, help="Python 版本标签，如 3.11")
    p_sum.add_argument("--fast-result", required=True, help="needs.tests-fast.result")
    p_sum.add_argument("--large-result", required=True, help="needs.tests-large.result")
    p_sum.add_argument("--fast-report", required=True, help="tests-fast 报告 JSON 路径")
    p_sum.add_argument("--fast-gate", required=True, help="tests-fast 门控标记 JSON 路径")
    p_sum.add_argument("--large-report", required=True, help="tests-large 报告 JSON 路径")
    p_sum.add_argument("--summary-out", default="", help="可选：追加写入 Markdown 摘要路径（如 $GITHUB_STEP_SUMMARY）")
    p_sum.add_argument("--diff-base", default="", help="可选：PR base SHA，用于统计测试/源码新增行数比")
    p_sum.add_argument("--slowest", type=int, default=20, help="全局最慢列表条数（默认 20）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.cmd == "write-fast-gate":
        payload = write_fast_gate(
            Path(args.output),
            flake8_outcome=args.flake8_outcome,
            tests_outcome=args.tests_outcome,
            sim_outcome=args.sim_outcome,
        )
        print(f"已写入 fast 门控标记：{json.dumps(payload, ensure_ascii=False)}")
        return 0

    summary_path = Path(args.summary_out) if args.summary_out else None
    rc, md, errors = evaluate_and_summarize(
        python_version=args.python_version,
        fast_result=args.fast_result,
        large_result=args.large_result,
        fast_report_path=Path(args.fast_report),
        fast_gate_path=Path(args.fast_gate),
        large_report_path=Path(args.large_report),
        summary_out=summary_path,
        diff_base=args.diff_base,
        slowest_n=max(0, int(args.slowest)),
    )
    print(md, end="")
    if errors:
        for err in errors:
            print(f"[CI 门控失败] {err}", file=sys.stderr)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
