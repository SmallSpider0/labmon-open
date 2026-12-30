"""校验 CI 矩阵、执行结果与模拟门禁，输出耗时、回归与 PR 增量摘要。"""
from __future__ import annotations

import argparse
import json
import math
import os
import time
from collections import Counter
from datetime import datetime
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import run as runner  # noqa: E402

ALL_SIZE_BUCKETS = runner.ALL_SIZE_BUCKETS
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


_STATIC_GATES = {
    "ruff": ("ruff", "ruff 检查"),
    "pkg": ("pkg-install", "安装包导入校验"),
    "pyright": ("pyright", "pyright 零新增类型门禁"),
    "checkjs": ("checkJs", "前端 checkJs 零报错门禁"),
}


def write_test_gate(output_path: Path, *, matrix=False, **outcomes: str) -> dict[str, Any]:
    """仅明确成功的步骤可通过，跳过、取消和空结果均阻断。"""
    payload = {f"{key}_ok": value == "success" for key, value in outcomes.items()}
    if matrix:
        env = os.environ
        payload.update(suite=env["CI_SUITE"], python_version=env["PY_VER"], shard_index=int(env["CI_INDEX"]),
                       shard_count=int(env["CI_COUNT"]), run_attempt=int(env["GITHUB_RUN_ATTEMPT"]), commit=env["GITHUB_SHA"])
        if "sim" in outcomes and payload["shard_index"] != 0:
            del payload["sim_ok"]
            payload["sim_outcome"] = outcomes["sim"]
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


def _artifact_paths(root, version, plan, attempt, errors):
    """只取同片最新轮。最新轮缺文件或失败时禁止借旧轮补绿。"""
    expected = {(suite, i) for suite, runners in plan.items() for i in range(len(runners))}
    latest = {}
    seen = set()
    for path in root.glob("test-report-*"):
        m = re.fullmatch(r"test-report-(\w+)-py([\d.]+)-shard-(\d+)-attempt-(\d+)", path.name)
        if not m:
            errors.append("报告目录名称不合法")
            continue
        suite, python, index, number = m.groups()
        key, n = (suite, int(index)), int(number)
        if python != version or key not in expected or not 1 <= n <= attempt or (key, n) in seen:
            errors.append(f"重复或意外矩阵片 {path.name}")
            continue
        seen.add((key, n))
        if key not in latest or n > latest[key][0]:
            latest[key] = n, path
    if expected != latest.keys():
        errors.append(f"缺少矩阵片 {sorted(expected - latest.keys())}")
    return latest


def _validate_execution(report, slots, cases, version):
    """用真实发现的作用域复核结果，保留整类/模块跳过的压缩语义。"""
    ids = [tid for slot in slots for tid in slot]
    par = report["parallel"]
    rows = report["tests"]
    if not isinstance(rows, list) or not isinstance(report["selected_ids"], list):
        raise ValueError("用例清单格式不符")
    if (not ids or Counter(report["selected_ids"]) != Counter(ids)
            or report["discovered_total"] != len(cases) or report["total"] != len(rows)
            or not isinstance(report["fixture_timings"], list)
            or par["workers"] != 4 or par["shards_total"] != len(slots)
            or par["shards_ok"] != len(slots) or par["shard_errors"] != []
            or report["selected_total"] != len(ids) or report["filtered_out"] != len(cases) - len(ids)
            or sorted((s["index"], s["selected"]) for s in par["shards"]) != list(enumerate(map(len, slots)))):
        raise ValueError("执行槽或 ID 与计划不符")
    counts = Counter(r["status"] for r in rows)
    if (report["passed"] != counts["passed"] + counts["xfail"] or report["skipped"] != counts["skipped"]
            or report["subtest_errors"] or report["subtest_failures"]):
        raise ValueError("结果计数与记录不符")
    for r in rows:
        if type(r["worker"]) is not int or not 0 <= r["worker"] < len(slots):
            raise ValueError("结果槽号无效")
        if r["status"] not in ("passed", "xfail", "skipped"):
            raise ValueError("存在异常结果")
    for r in [report, *rows, *report["fixture_timings"], *par["shards"]]:
        if type(r["duration_s"]) not in (int, float) or not math.isfinite(r["duration_s"]) or r["duration_s"] < 0:
            raise ValueError("耗时无效")
    for slot in par["shards"]:
        if not math.isfinite(slot["unattributed_s"]) or not 0 <= slot["unattributed_s"] <= slot["duration_s"]:
            raise ValueError("未归因耗时无效")
    for fx in report["fixture_timings"]:
        if not isinstance(fx["id"], str):
            raise ValueError("夹具 ID 无效")
    if version == "3.11":
        required = {tid for tid in ids if tid.rsplit(".", 1)[0] in runner.TYPE_CLASSES | {runner.PAGE_CLASS}}
        if required - {r["id"] for r in rows if r["status"] == "passed"}:
            raise ValueError("类型或页面资源测试未通过")
    shards = [runner._make_shard_result(i, slot, returncode=0, report={
        "ok": report["ok"], "matched_ids": slot, "tests": [r for r in rows if r["worker"] == i],
    }) for i, slot in enumerate(slots)]
    maps = runner._collect_scope_maps([cases[tid] for tid in ids])
    ok, issues = runner.verify_shard_conservation(ids, *maps, shards, failfast=False)
    if not ok:
        raise ValueError(issues[0])
    rebuilt = runner.build_report(rows, duration_s=report["duration_s"], slowest_n=0,
                                  size_spec=report["size_spec"], filtered_out=report["filtered_out"])
    if report["sizes"] != rebuilt["sizes"]:
        raise ValueError("分尺寸统计与执行记录不符")


def read_matrix(root, version, errors):
    if version != f"{sys.version_info.major}.{sys.version_info.minor}":
        raise ValueError("汇总解释器与矩阵版本不符")
    with runner.isolated_test_env():
        discovered = list(runner._iter_cases(runner.discover_tests()))
        plan, digests = runner.ci_plan(discovered, version, runner.load_timings(runner.DEFAULT_TIMINGS))
    cases = {case.id(): case for case in discovered}
    paths = _artifact_paths(root, version, plan, int(os.environ["GITHUB_RUN_ATTEMPT"]), errors)
    shards = {}
    selected = Counter()
    for (suite, index), (n, path) in sorted(paths.items()):
        label = f"{suite}-{index}"
        report = _load_json_dict(path / ".report.json", label + " 报告", errors)
        gate = _load_json_dict(path / ".gate.json", label + " 门控", errors)
        identity = dict(suite=suite, python_version=version, shard_index=index, shard_count=len(plan[suite]),
                        commit=os.environ["GITHUB_SHA"], run_attempt=n)
        try:
            if not report or not gate or any(obj[k] != v or type(obj[k]) is not type(v)
                                             for obj in (gate, report) for k, v in identity.items()):
                raise ValueError("报告或门控身份不符")
            if report["schema_version"] != 2 or any(report[k] != v for k, v in digests.items()):
                raise ValueError("发现或计划摘要不符")
            if (suite, index) != ("fast", 0) and ("sim_ok" in gate or gate.get("sim_outcome") != ("skipped" if suite == "fast" else None)):
                raise ValueError("sim 重复或意外执行")
            _validate_execution(report, plan[suite][index], cases, version)
            selected.update(report["selected_ids"])
            shards[suite, index] = report, gate
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            errors.append(f"{label} 无效：{exc}")
    if not cases or selected != Counter(cases.keys()):
        errors.append("分片 selected_ids 与独立发现全集不守恒")
    return shards


def _workflow_clocks(root):
    """截至汇总时的墙钟。调度等待按创建到第一个上游开始计，执行取最慢上游。"""
    def epoch(value):
        return datetime.fromisoformat(value.strip().replace("Z", "+00:00")).timestamp()

    created = os.environ.get("CI_RUN_CREATED_AT")
    try:
        start = epoch(created or (root / "created").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None, None
    wall = max(0, time.time() - start)
    try:
        jobs = json.loads((root / "jobs.json").read_text(encoding="utf-8"))
        spans = [(epoch(j["started_at"]), epoch(j["completed_at"])) for j in jobs
                 if j["completed_at"] and not j["name"].startswith("tests (")]
        return wall, max(end - begin for begin, end in spans), max(0, min(spans)[0] - start)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return wall, None, None


def sla_level(seconds):
    return "🔴" if seconds > 180 else "🟡" if seconds > 150 else "🟢"


def _performance(root, reports, errors):
    wall, job, queue = _workflow_clocks(root)
    lines = ["", "### 性能与分片", ""]
    if wall is None:
        lines.append("⚠️ 缺少创建时间，无法估算工作流墙钟")
        print("::warning::缺少工作流创建时间")
    elif os.environ.get("GITHUB_EVENT_NAME", "pull_request") != "pull_request":
        lines.append(f"工作流墙钟约 {wall:.2f}s（多版本兼容矩阵，单独统计）")
    else:
        msg = f"{sla_level(wall)} 工作流墙钟约 {wall:.2f}s（创建至汇总，目标 150s，上限 180s）"
        lines.append(f"**{msg}**")
        if wall > 150:
            print(f"::warning::{msg}")
        if wall > 180 and os.environ.get("CI_SLA_STRICT") == "1" and os.environ.get("GITHUB_RUN_ATTEMPT", "1") == "1":
            errors.append(msg)
    if job is not None:
        lines.append(f"- 首批排队 {queue:.2f}s，最慢上游作业 {job:.2f}s")
    else:
        lines.append("- 未取得上游排队与执行时间")
    lines.extend(["", "| 任务 | 轮次 | 通过槽数 | 测试阶段 | 夹具累计 | 未归因累计 |", "|---|---:|---:|---:|---:|---:|"])
    loads = {}
    fixtures = []
    warnings = []
    for rep in reports:
        suite = rep["suite"]
        name = f"{suite}-{rep['shard_index']}"
        slots = rep["parallel"]["shards"]
        fx = rep["fixture_timings"]
        fixtures.extend(fx)
        hidden = 0
        for slot in slots:
            seconds = slot["duration_s"]
            loads.setdefault(suite, []).append(seconds)
            gap = slot["unattributed_s"]
            hidden += gap
            if gap > 10 and gap > seconds * 0.1:
                warnings.append(f"{name} 槽 {slot['index']} 未归因 {gap:.2f}s（{gap/seconds:.1%}）")
        lines.append(f"| {name} | {rep['run_attempt']} | {rep['parallel']['shards_ok']}/{len(slots)} | {rep['duration_s']:.2f}s | "
                     f"{sum(f['duration_s'] for f in fx):.2f}s | {hidden:.2f}s |")
    lines.append("")
    for suite, values in loads.items():
        if len(values) < 2 or not max(values):
            continue
        ratio = sum(values) / len(values) / max(values)
        msg = f"{suite} 执行槽均衡率 {ratio:.1%}"
        lines.append("- " + ("🔴 " if ratio < .8 else "🟡 " if ratio < .9 else "") + msg)
        if ratio < .9:
            print(f"::{'warning' if ratio < .8 else 'notice'}::{msg}")
    for msg in warnings:
        print(f"::notice::{msg}")
        lines.append("- " + msg)
    for row in sorted(fixtures, key=lambda r: -r["duration_s"])[:5]:
        lines.append(f"- 夹具 {row['duration_s']:.2f}s `{row['id']}`")
    history = runner.load_timings(runner.DEFAULT_TIMINGS)
    slow = []
    for rep in reports:
        for row in rep["tests"]:
            old, now = history.get(row["id"]), row["duration_s"]
            if (old is None and now > 2) or (old is not None and now > old * 1.3 and now - old >= 1):
                slow.append((now, row["id"], old))
    for now, tid, old in sorted(slow, reverse=True)[:10]:
        base = "无历史" if old is None else f"历史 {old:.2f}s"
        lines.append(f"- 慢测 {now:.2f}s（{base}）`{tid}`")
    return "\n".join(lines) + "\n"


def merge_reports(reports, *, slowest_n=10):
    """合并所有分片，页面计入慢测总数。"""
    sizes: dict[str, dict[str, Any]] = {
        b: {"count": 0, "duration_s": 0.0} for b in ALL_SIZE_BUCKETS
    }
    total = passed = skipped = failed = errors_cnt = 0
    sum_duration = 0.0
    max_duration = 0.0
    all_records: list[dict[str, Any]] = []

    fast_selected = sum(r.get("selected_total", 0) for r in reports if r["suite"] == "fast")
    large_selected = sum(r.get("selected_total", 0) for r in reports if r["suite"] != "fast")
    discovered_total = reports[0].get("discovered_total", 0) if reports else 0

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
    job_results: dict[str, str],
    gate_status: dict[str, bool],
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

    jobs = " / ".join(f"{name}={result or '缺失'}" for name, result in job_results.items())
    gates = " / ".join(f"{name}={'PASS' if passed else 'FAIL'}" for name, passed in gate_status.items())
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
        f"| 上游作业 | `{jobs}` |",
        f"| 门控 | `{gates}` |",
        f"| 累计耗时 / 最慢测试阶段 | {merged['sum_duration_s']:.2f}s / {merged['wall_duration_s']:.2f}s |",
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
    static_result: str,
    static_outcomes: dict[str, str],
    web_result: str | None = None,
    fast_result: str,
    large_result: str,
    artifacts: Path | None = None,
    worker_result: str | None = None,
    fast_report_path: Path | None = None,
    fast_gate_path: Path | None = None,
    large_report_path: Path | None = None,
    large_gate_path: Path | None = None,
    summary_out: Path | None = None,
    diff_base: str = "",
    slowest_n: int = 10,
    repo_root: Path | None = None,
) -> tuple[int, str, list[str]]:
    """执行全部门控校验并生成 Markdown 汇总，返回 (exit_code, summary_md, errors)。"""
    errors: list[str] = []

    job_results = {"static-gates": static_result}
    if web_result is not None:
        job_results["web-gates"] = web_result
    if artifacts is not None:
        job_results["worker-py38"] = worker_result or ""
        job_results["web-gates"] = web_result or ""
    job_results["tests-fast"] = fast_result
    job_results["tests-large"] = large_result
    for job, result in job_results.items():
        if result != "success":
            errors.append(f"上游作业 {job} 状态异常：{result or '缺失'}")

    gate_status = {}
    for key, (name, label) in _STATIC_GATES.items():
        outcome = static_outcomes.get(key)
        gate_status[name] = outcome == "success"
        if outcome != "success":
            errors.append(f"static-gates 的 {label}未通过（{outcome or '缺少步骤结果'}）")

    if artifacts is not None:
        try:
            shards = read_matrix(artifacts, python_version, errors)
        except (OSError, ValueError, KeyError) as exc:
            errors.append(f"独立发现或读取矩阵失败：{exc}")
            shards = {}
    else:
        shards = {
            (key, 0): (_load_json_dict(r, f"tests-{key} 报告", errors), _load_json_dict(g, f"tests-{key} 门控标记", errors))
            for key, r, g in (("fast", fast_report_path, fast_gate_path), ("large", large_report_path, large_gate_path))
        }
    reports = []
    parallel = {}
    seen = set()
    totals = set()
    for (suite, index), (report, gate) in shards.items():
        name = "small,medium" if suite == "fast" else suite
        gate_status[f"{name}-{index}"] = bool(gate and gate.get("tests_ok") is True)
        if not gate_status[f"{name}-{index}"]:
            errors.append(f"tests-{suite} 的 {name} 测试步骤未通过")
        if report is None:
            continue
        if report.get("ok") is not True or report.get("failed") != 0 or report.get("errors") != 0:
            errors.append(f"tests-{suite} 单测未通过")
        parallel[suite] = _check_parallel_health(report, f"tests-{suite} 报告", errors)
        parsed = _parse_discovery_slice(report, f"tests-{suite} 报告", errors)
        if parsed:
            totals.add(parsed[0])
            if seen.intersection(parsed[3]):
                errors.append("零漏跑/零重叠断言失败，分片间存在重复选中的用例")
            seen.update(parsed[3])
        reports.append(dict(report, suite=suite))
    sim = shards.get(("fast", 0), (None, None))[1]
    gate_status["sim"] = bool(sim and sim.get("sim_ok") is True)
    if not gate_status["sim"]:
        errors.append("tests-fast 的 sim（20 种子不变量模拟）未通过")
    if len(totals) > 1:
        errors.append("两路用例发现总数不一致")
    if not seen or totals != {len(seen)}:
        errors.append("零漏跑/零重叠断言失败")
    merged = merge_reports(reports, slowest_n=slowest_n)
    performance = _performance(artifacts, reports, errors) if artifacts is not None else ""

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
        job_results=job_results,
        gate_status=gate_status,
        fast_parallel=None if artifacts else parallel.get("fast"),
        large_parallel=None if artifacts else parallel.get("large"),
        ratio_info=ratio_info,
        ratio_error=ratio_error,
    )
    md += performance
    if summary_out is not None:
        _write_utf8_lf(summary_out, md, append=True)
    return (0 if ok else 1), md, errors


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tools/ci_summary.py",
        description="labmon CI 测试门控与汇总摘要工具",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    for name in ("fast", "large"):
        gate = sub.add_parser(f"write-{name}-gate", help=f"记录 tests-{name} 门控标记 JSON")
        gate.add_argument("--matrix", action="store_true")
        gate.add_argument("--output", required=True, help="输出 JSON 路径")
        gate.add_argument("--tests-outcome", required=True, help="测试步骤 outcome")
        if name == "fast":
            gate.add_argument("--sim-outcome", required=True, help="sim 模拟步骤 outcome")

    p_sum = sub.add_parser("summarize", help="合并 fast/large 报告并执行门控断言")
    p_sum.add_argument("--python-version", required=True, help="Python 版本标签，如 3.11")
    p_sum.add_argument("--static-result", required=True, help="needs.static-gates.result")
    p_sum.add_argument("--static-outcomes", required=True, help="静态门禁各步骤 outcome 的 JSON 对象")
    p_sum.add_argument("--web-result", default=None, help="可选：needs.web-gates.result（传入时非 success 即阻断）")
    p_sum.add_argument("--fast-result", required=True, help="needs.tests-fast.result")
    p_sum.add_argument("--large-result", required=True, help="needs.tests-large.result")
    p_sum.add_argument("--worker-result", required=True)
    p_sum.add_argument("--artifacts", type=Path, required=True)
    p_sum.add_argument("--summary-out", default="", help="可选：追加写入 Markdown 摘要路径（如 $GITHUB_STEP_SUMMARY）")
    p_sum.add_argument("--diff-base", default="", help="可选：PR base SHA，用于统计新增行数比与提示核对帮助文档")
    p_sum.add_argument("--slowest", type=int, default=10, help="全局最慢列表条数（默认 10）")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.cmd in ("write-fast-gate", "write-large-gate"):
        outcomes = {"tests": args.tests_outcome}
        if args.cmd == "write-fast-gate":
            outcomes["sim"] = args.sim_outcome
        payload = write_test_gate(Path(args.output), matrix=args.matrix, **outcomes)
        print(f"已写入门控标记：{json.dumps(payload, ensure_ascii=False)}")
        return 0

    try:
        static_outcomes = json.loads(args.static_outcomes)
    except ValueError:
        static_outcomes = {}
    summary_path = Path(args.summary_out) if args.summary_out else None
    rc, md, errors = evaluate_and_summarize(
        python_version=args.python_version,
        static_result=args.static_result,
        static_outcomes=static_outcomes if isinstance(static_outcomes, dict) else {},
        web_result=args.web_result,
        fast_result=args.fast_result,
        large_result=args.large_result,
        artifacts=args.artifacts,
        worker_result=args.worker_result,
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
