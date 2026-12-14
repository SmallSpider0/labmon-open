"""CI 按尺寸并行测试汇总门控与测试/源码增量比统计（Part of #897 T6，纯标准库）。

职责：
1. `write-fast-gate`：在 tests-fast 结尾按步骤真实 outcome 写入门控标记（仅全部 success 时为 true）；
2. `summarize`：在轻量汇总 job `tests` 中校验 fast/large 作业未取消、报告与门控全部通过、
   两路用例总数满足零漏跑零重叠断言，合并尺寸耗时表与全局最慢 20 项写入 `$GITHUB_STEP_SUMMARY`，
   并在 pull_request（Python 3.11）下展示测试/源码新增行数比与帮助文档核对提醒（不阻断 CI）。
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
_HELP_JS = "labmon/overview_js/help.js"
_BOARD_SOURCES = ("labmon/overview_js/", "labmon/overview.html")
# 以 / 结尾的规则匹配目录，其余精确匹配。摘要只显示表内固定文案。
_HELP_RULES = (
    (_BOARD_SOURCES, "docs/intro.html#board", "看板示意图与操作入口"),
    (_BOARD_SOURCES, _HELP_JS, "就地帮助与操作入口"),
    (("labmon/push.py",), "docs/intro.html#push-guide", "手机推送配置图"),
    (("labmon/colab.py", "labmon/colab_launch.py", "labmon/colab_relay.py", "labmon/ephemeral.py"),
     "docs/intro.html#a-ephemeral", "临时主机接入图"),
    (("labmon/worker/", "labmon/labmon_worker.py"), "docs/intro.html#a-sim", "调度推演图"),
    (("labmon/renew.py", "labmon/fleetops.py"), "docs/intro.html#a-renew", "续租流程图"),
    (("labmon/disk.py",), "docs/intro.html#board", "共享盘入口与用量"),
    (("labmon/users.py",), "docs/intro.html#parts", "账号与权限"),
    (("labmon/disk.py", "labmon/users.py", "labmon/deploy.py", "tools/deploy.py"), "README.md", "部署、上手流程与模块列表"),
)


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
    ruff_outcome: str | None = None,
    pkg_outcome: str | None = None,
    pyright_outcome: str | None = None,
) -> dict[str, Any]:
    """按各步骤真实 outcome 写出 fast 门控标记，绝不在失败/跳过时置 true。"""
    payload: dict[str, Any] = {
        "flake8_ok": str(flake8_outcome).strip().lower() == "success",
        "tests_ok": str(tests_outcome).strip().lower() == "success",
        "sim_ok": str(sim_outcome).strip().lower() == "success",
    }
    if ruff_outcome is not None and str(ruff_outcome).strip() != "":
        payload["ruff_ok"] = str(ruff_outcome).strip().lower() == "success"
    if pkg_outcome is not None and str(pkg_outcome).strip() != "":
        payload["pkg_ok"] = str(pkg_outcome).strip().lower() == "success"
    if pyright_outcome is not None and str(pyright_outcome).strip() != "":
        payload["pyright_ok"] = str(pyright_outcome).strip().lower() == "success"
    _write_utf8_lf(output_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return payload


def write_large_gate(
    output_path: Path,
    *,
    tests_outcome: str,
    checkjs_outcome: str | None = None,
) -> dict[str, Any]:
    """按各步骤真实 outcome 写出 large 门控标记，绝不在失败/跳过时置 true。"""
    payload: dict[str, Any] = {
        "tests_ok": str(tests_outcome).strip().lower() == "success",
    }
    if checkjs_outcome is not None and str(checkjs_outcome).strip() != "":
        payload["checkjs_ok"] = str(checkjs_outcome).strip().lower() == "success"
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
    """从同一份 git diff --numstat 提取改动路径和测试/源码新增行数比。"""
    changed_paths: set[str] = set()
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
        norm = _normalize_numstat_path(raw_path)
        changed_paths.add(norm)
        if added_str == "-":
            continue
        try:
            added = int(added_str)
        except ValueError:
            continue
        if norm.startswith(_TEST_PREFIX):
            test_added += added
            test_files += 1
        elif norm.startswith(_SOURCE_PREFIXES):
            source_added += added
            source_files += 1

    ratio: float | None = (test_added / source_added) if source_added > 0 else None
    warn = bool(ratio is not None and ratio > _RATIO_WARN_THRESHOLD)
    return {
        "changed_paths": sorted(changed_paths),
        "test_added": test_added,
        "source_added": source_added,
        "test_files": test_files,
        "source_files": source_files,
        "ratio": round(ratio, 2) if ratio is not None else None,
        "warn": warn,
    }


def _help_reminders(changed_paths: Sequence[str]) -> list[str]:
    """逐份排除已改文档，同一目录下多个源码文件只提示一次。"""
    paths = set(changed_paths)
    sources = paths - {_HELP_JS}

    def matches(pattern: str) -> bool:
        if pattern.endswith("/"):
            return any(path.startswith(pattern) for path in sources)
        return pattern in sources

    rows: list[str] = []
    for patterns, target, topic in _HELP_RULES:
        if target.partition("#")[0] in paths:
            continue
        hits = [f"`{pattern}`" for pattern in patterns if matches(pattern)]
        if hits:
            rows.append(f"| {'、'.join(hits)} | `{target}` | {topic} |")
    if not rows:
        return []
    return [
        "", "### 帮助文档核对提醒（不阻断 CI）", "",
        "| 改动范围 | 建议核对 | 核对内容 |", "|---|---|---|", *rows,
    ]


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


def _parse_discovery_slice(report: dict[str, Any], label: str, errors: list[str]) -> tuple[int, int, int, list[str]] | None:
    """提取并校验单路报告的发现口径字段（discovered_total / selected_total / filtered_out / selected_ids）。"""
    missing = [k for k in ("discovered_total", "selected_total", "filtered_out", "selected_ids") if k not in report]
    if missing:
        errors.append(f"{label} 缺少发现口径字段：{', '.join(missing)}")
        return None
    raw_ids = report.get("selected_ids")
    if not isinstance(raw_ids, list) or not all(isinstance(x, str) and x for x in raw_ids):
        errors.append(f"{label} 的 selected_ids 必须为非空字符串列表")
        return None
    for key in ("discovered_total", "selected_total", "filtered_out"):
        if isinstance(report[key], bool):
            errors.append(f"{label} 的 {key} 不能为布尔值")
            return None
    try:
        discovered = int(report["discovered_total"])
        selected = int(report["selected_total"])
        filtered_out = int(report["filtered_out"])
    except (TypeError, ValueError) as exc:
        errors.append(f"{label} 的发现口径计数字段非法：{exc}")
        return None
    if selected < 0 or filtered_out < 0 or discovered < 0:
        errors.append(f"{label} 的发现口径计数不能为负数")
        return None
    if selected + filtered_out != discovered:
        errors.append(
            f"{label} 发现口径自洽性失败：selected_total({selected}) + filtered_out({filtered_out}) != discovered_total({discovered})"
        )
    if len(raw_ids) != selected:
        errors.append(f"{label} 的 selected_ids 长度({len(raw_ids)}) 与 selected_total({selected}) 不一致")
    if len(set(raw_ids)) != len(raw_ids):
        errors.append(f"{label} 的 selected_ids 内部存在重复用例 ID")
    return discovered, selected, filtered_out, raw_ids


def _check_parallel_health(
    report: dict[str, Any],
    label: str,
    errors: list[str],
) -> dict[str, Any] | None:
    """校验多进程分片报告中的并发元信息，任一分片异常或守恒失败均阻断汇总门。"""
    if "parallel" not in report or report["parallel"] is None:
        return None
    par = report["parallel"]
    if not isinstance(par, dict):
        errors.append(f"{label} 的 parallel 字段格式错误：必须为 JSON 对象")
        return None

    workers = par.get("workers")
    shards_total = par.get("shards_total")
    shards_ok = par.get("shards_ok")
    conservation_ok = par.get("conservation_ok")
    shard_errors = par.get("shard_errors")
    shards = par.get("shards")

    if conservation_ok is not True:
        errors.append(f"{label} 并行分片守恒校验未通过（conservation_ok={conservation_ok!r}）")
    if isinstance(shard_errors, list):
        for se in shard_errors:
            errors.append(f"{label} 分片错误：{se}")
    elif shard_errors not in (None, []):
        errors.append(f"{label} 的 parallel.shard_errors 格式非法")

    if isinstance(shards_total, bool) or isinstance(shards_ok, bool):
        errors.append(f"{label} 的 parallel 分片计数字段不能为布尔值")
    else:
        try:
            st_int = int(shards_total)
            ok_int = int(shards_ok)
        except (TypeError, ValueError):
            errors.append(f"{label} 的 parallel 分片计数字段非法")
        else:
            if st_int < 0 or ok_int < 0:
                errors.append(f"{label} 的 parallel 分片计数不能为负数")
            if ok_int != st_int:
                errors.append(f"{label} 存在未通过分片：shards_ok({ok_int}) != shards_total({st_int})")
            if not isinstance(shards, list):
                errors.append(f"{label} 缺少有效的 parallel.shards 分片明细列表")
            else:
                if len(shards) != st_int:
                    errors.append(f"{label} 的 parallel.shards 长度({len(shards)}) != shards_total({st_int})")
                seen_idx: set[int] = set()
                for sh in shards:
                    if not isinstance(sh, dict):
                        errors.append(f"{label} 的 parallel.shards 含非对象条目")
                        continue
                    raw_idx = sh.get("index")
                    if isinstance(raw_idx, bool) or not isinstance(raw_idx, int) or raw_idx < 0:
                        errors.append(f"{label} 的 parallel.shards 含非法片号：{raw_idx!r}")
                    elif raw_idx in seen_idx:
                        errors.append(f"{label} 的 parallel.shards 存在重复片号：#{raw_idx}")
                    else:
                        seen_idx.add(raw_idx)
                    raw_sel = sh.get("selected")
                    if isinstance(raw_sel, bool) or not isinstance(raw_sel, int) or raw_sel < 0:
                        errors.append(f"{label} 分片 #{raw_idx} 的 selected 计数非法：{raw_sel!r}")
                    if (
                        sh.get("ok") is not True
                        or sh.get("timed_out") is not False
                        or sh.get("cancelled") is not False
                        or sh.get("returncode") != 0
                    ):
                        errors.append(
                            f"{label} 分片 #{raw_idx} 失败"
                            f"（ok={sh.get('ok')!r}, rc={sh.get('returncode')!r}, "
                            f"timed_out={sh.get('timed_out')!r}, cancelled={sh.get('cancelled')!r}）"
                        )

    return {
        "workers": workers,
        "shards_total": shards_total,
        "shards_ok": shards_ok,
        "conservation_ok": conservation_ok is True,
    }


def _check_zero_miss_zero_overlap(
    fast: dict[str, Any],
    large: dict[str, Any],
    errors: list[str],
) -> dict[str, int]:
    """基于发现口径（不受 setUpClass/setUpModule 整类跳过压缩影响）执行零漏跑与零重叠断言。"""
    f_slice = _parse_discovery_slice(fast, "tests-fast 报告", errors)
    l_slice = _parse_discovery_slice(large, "tests-large 报告", errors)
    if f_slice is None or l_slice is None:
        return {"fast_selected": 0, "large_selected": 0, "discovered_fast": 0, "discovered_large": 0}

    discovered_fast, fast_selected, _fast_filtered, fast_ids_list = f_slice
    discovered_large, large_selected, _large_filtered, large_ids_list = l_slice
    combined_selected = fast_selected + large_selected

    if discovered_fast != discovered_large:
        errors.append(
            f"两路用例发现总数不一致：fast({discovered_fast}) != large({discovered_large})"
        )
    if combined_selected != discovered_fast:
        errors.append(
            f"零漏跑/零重叠断言失败：fast.selected_total({fast_selected}) + large.selected_total({large_selected}) = {combined_selected} "
            f"!= discovered_total({discovered_fast})"
        )
    if combined_selected <= 0:
        errors.append("合并后发现并选中的总用例数为 0，疑似测试发现异常")

    overlap = sorted(set(fast_ids_list) & set(large_ids_list))
    if overlap:
        sample = ", ".join(overlap[:5])
        errors.append(f"检测到 fast 与 large 存在重复选中的用例（共 {len(overlap)} 项，示例：{sample}）")

    return {
        "fast_selected": fast_selected,
        "large_selected": large_selected,
        "discovered_fast": discovered_fast,
        "discovered_large": discovered_large,
    }


def merge_reports(
    fast: dict[str, Any] | None,
    large: dict[str, Any] | None,
    *,
    slowest_n: int = 20,
) -> dict[str, Any]:
    """合并 fast 与 large 两份测试报告的发现计数、结果记录统计、尺寸耗时与全局最慢列表。"""
    reports = [r for r in (fast, large) if isinstance(r, dict)]
    sizes: dict[str, dict[str, Any]] = {
        b: {"count": 0, "duration_s": 0.0} for b in ALL_SIZE_BUCKETS
    }
    total = passed = skipped = failed = errors_cnt = 0
    sum_duration = 0.0
    max_duration = 0.0
    all_records: list[dict[str, Any]] = []

    fast_selected = int(fast["selected_total"]) if isinstance(fast, dict) and isinstance(fast.get("selected_total"), int) else 0
    large_selected = int(large["selected_total"]) if isinstance(large, dict) and isinstance(large.get("selected_total"), int) else 0
    discovered_total = (
        int(fast["discovered_total"])
        if isinstance(fast, dict) and isinstance(fast.get("discovered_total"), int)
        else (
            int(large["discovered_total"])
            if isinstance(large, dict) and isinstance(large.get("discovered_total"), int)
            else fast_selected + large_selected
        )
    )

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
        "discovered_total": discovered_total,
        "fast_selected": fast_selected,
        "large_selected": large_selected,
        "selected_total": fast_selected + large_selected,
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
    large_gate: dict[str, Any] | None = None,
    fast_parallel: dict[str, Any] | None = None,
    large_parallel: dict[str, Any] | None = None,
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
    gate_parts = [f"flake8={gate_flake8}"]
    if fast_gate and "ruff_ok" in fast_gate:
        gate_parts.append(f"ruff={'PASS' if fast_gate.get('ruff_ok') is True else 'FAIL'}")
    if fast_gate and "pkg_ok" in fast_gate:
        gate_parts.append(f"pkg={'PASS' if fast_gate.get('pkg_ok') is True else 'FAIL'}")
    if fast_gate and "pyright_ok" in fast_gate:
        gate_parts.append(f"pyright={'PASS' if fast_gate.get('pyright_ok') is True else 'FAIL'}")
    if large_gate and "checkjs_ok" in large_gate:
        gate_parts.append(f"checkJs={'PASS' if large_gate.get('checkjs_ok') is True else 'FAIL'}")
    gate_parts.append(f"sim={gate_sim}")
    parallel_parts: list[str] = []
    for pname, pinfo in (("fast", fast_parallel), ("large", large_parallel)):
        if pinfo is not None:
            cons = "PASS" if pinfo.get("conservation_ok") else "FAIL"
            parallel_parts.append(
                f"{pname}={pinfo.get('workers')}w ({pinfo.get('shards_ok')}/{pinfo.get('shards_total')}, 守恒 {cons})"
            )
    lines.extend([
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 发现并选中用例数（fast + large） | {merged['selected_total']} / {merged['discovered_total']}（{merged['fast_selected']} + {merged['large_selected']}） |",
        f"| 执行结果记录数（通过 / 跳过 / 失败 / 错误） | {merged['total']}（{merged['passed']} / {merged['skipped']} / {merged['failed']} / {merged['errors']}） |",
        f"| 门控：`{' / '.join(gate_parts)}` | {' / '.join(p.split('=', 1)[1] for p in gate_parts)} |",
        f"| 累计耗时 / 并行估算墙钟 | {merged['sum_duration_s']:.2f}s / {merged['wall_duration_s']:.2f}s |",
    ])
    if parallel_parts:
        lines.append(f"| 并行分片 | {'；'.join(parallel_parts)} |")
    lines.extend([
        "",
        "### 按尺寸耗时汇总（按结果记录）",
        "",
        "| 尺寸 | 记录数 | 累计耗时 (s) |",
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
        lines.extend(_help_reminders(ratio_info.get("changed_paths", [])))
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
    large_gate_path: Path | None = None,
    require_type_gates: bool = False,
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
    large_gate = (
        _load_json_dict(large_gate_path, "tests-large 门控标记", errors)
        if large_gate_path is not None
        else None
    )

    if fast_report is not None and (
        fast_report.get("ok") is not True
        or int(fast_report.get("failed", 0)) > 0
        or int(fast_report.get("errors", 0)) > 0
    ):
        errors.append(
            f"tests-fast 单测未通过：failed={fast_report.get('failed')}, errors={fast_report.get('errors')}"
        )
    if large_report is not None and (
        large_report.get("ok") is not True
        or int(large_report.get("failed", 0)) > 0
        or int(large_report.get("errors", 0)) > 0
    ):
        errors.append(
            f"tests-large 单测未通过：failed={large_report.get('failed')}, errors={large_report.get('errors')}"
        )

    fast_parallel = _check_parallel_health(fast_report, "tests-fast 报告", errors) if fast_report is not None else None
    large_parallel = _check_parallel_health(large_report, "tests-large 报告", errors) if large_report is not None else None

    if fast_gate is not None:
        if fast_gate.get("flake8_ok") is not True:
            errors.append("tests-fast 的 flake8 检查未通过")
        if "ruff_ok" in fast_gate and fast_gate.get("ruff_ok") is not True:
            errors.append("tests-fast 的 ruff 检查未通过")
        if "pkg_ok" in fast_gate and fast_gate.get("pkg_ok") is not True:
            errors.append("tests-fast 的安装包导入校验未通过")
        if "pyright_ok" in fast_gate and fast_gate.get("pyright_ok") is not True:
            errors.append("tests-fast 的 pyright 零新增类型门禁未通过")
        if "tests_ok" in fast_gate and fast_gate.get("tests_ok") is not True:
            errors.append("tests-fast 的 small,medium 测试步骤未通过")
        if fast_gate.get("sim_ok") is not True:
            errors.append("tests-fast 的 sim（20 种子不变量模拟）未通过")
    if require_type_gates and (fast_gate is None or "pyright_ok" not in fast_gate):
        errors.append("tests-fast 缺少必填的 pyright 门控标记")

    if large_gate is not None:
        if "tests_ok" in large_gate and large_gate.get("tests_ok") is not True:
            errors.append("tests-large 的 large 测试步骤未通过")
        if "checkjs_ok" in large_gate and large_gate.get("checkjs_ok") is not True:
            errors.append("tests-large 的前端 checkJs 零报错门禁未通过")
    if require_type_gates and (large_gate is None or "checkjs_ok" not in large_gate):
        errors.append("tests-large 缺少必填的前端 checkJs 门控标记")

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
        large_gate=large_gate,
        fast_parallel=fast_parallel,
        large_parallel=large_parallel,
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
    p_gate.add_argument("--ruff-outcome", default="", help="可选：ruff 步骤 outcome")
    p_gate.add_argument("--pkg-outcome", default="", help="可选：安装包导入校验步骤 outcome")
    p_gate.add_argument("--pyright-outcome", default="", help="可选：pyright 零新增类型门禁步骤 outcome")

    p_lgate = sub.add_parser("write-large-gate", help="记录 tests-large 门控标记 JSON")
    p_lgate.add_argument("--output", required=True, help="输出 JSON 路径")
    p_lgate.add_argument("--tests-outcome", required=True, help="large 测试步骤 outcome")
    p_lgate.add_argument("--checkjs-outcome", default="", help="可选：前端 checkJs 零报错门禁步骤 outcome")

    p_sum = sub.add_parser("summarize", help="合并 fast/large 报告并执行门控断言")
    p_sum.add_argument("--python-version", required=True, help="Python 版本标签，如 3.11")
    p_sum.add_argument("--fast-result", required=True, help="needs.tests-fast.result")
    p_sum.add_argument("--large-result", required=True, help="needs.tests-large.result")
    p_sum.add_argument("--fast-report", required=True, help="tests-fast 报告 JSON 路径")
    p_sum.add_argument("--fast-gate", required=True, help="tests-fast 门控标记 JSON 路径")
    p_sum.add_argument("--large-report", required=True, help="tests-large 报告 JSON 路径")
    p_sum.add_argument("--large-gate", default="", help="可选：tests-large 门控标记 JSON 路径")
    p_sum.add_argument("--require-type-gates", action="store_true", help="强制要求 pyright 与 checkJs 门控标记存在且通过")
    p_sum.add_argument("--summary-out", default="", help="可选：追加写入 Markdown 摘要路径（如 $GITHUB_STEP_SUMMARY）")
    p_sum.add_argument("--diff-base", default="", help="可选：PR base SHA，用于统计新增行数比与提示核对帮助文档")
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
            ruff_outcome=args.ruff_outcome or None,
            pkg_outcome=args.pkg_outcome or None,
            pyright_outcome=args.pyright_outcome or None,
        )
        print(f"已写入 fast 门控标记：{json.dumps(payload, ensure_ascii=False)}")
        return 0

    if args.cmd == "write-large-gate":
        payload = write_large_gate(
            Path(args.output),
            tests_outcome=args.tests_outcome,
            checkjs_outcome=args.checkjs_outcome or None,
        )
        print(f"已写入 large 门控标记：{json.dumps(payload, ensure_ascii=False)}")
        return 0

    summary_path = Path(args.summary_out) if args.summary_out else None
    large_gate_path = Path(args.large_gate) if args.large_gate else None
    rc, md, errors = evaluate_and_summarize(
        python_version=args.python_version,
        fast_result=args.fast_result,
        large_result=args.large_result,
        fast_report_path=Path(args.fast_report),
        fast_gate_path=Path(args.fast_gate),
        large_report_path=Path(args.large_report),
        large_gate_path=large_gate_path,
        require_type_gates=bool(args.require_type_gates),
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
