"""零依赖标准库测试运行器（Part of #897 T1）。

用法示例：
    python tests/run.py --size small,medium
    python tests/run.py --size all --slowest 20 --report /tmp/report.json --summary-md /tmp/summary.md
    python tests/run.py tests/test_pure.py --slowest 5 -v
    python tests/run.py sim --seeds 50 --start 1 --steps 8

特性：
- 纯标准库实现，兼容 Python 3.11 / 3.12 / 3.13（补齐 3.11 缺失的 --durations）；
- 按 SmallTest / MediumTest / LargeTest 尺寸过滤，--size all 100% 覆盖全部存量用例；
- 自动注入离线隔离环境变量（临时 LABMON_STATE、空 LABMON_HOSTS、禁通知/钥匙串/内网），结束自动关闭 store 连接并清理；
- 仅在显式传入 --report / --summary-md 时写文件，默认不污染工作树。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import sys
import tempfile
import time
import unittest
import unittest.util as _unittest_util
from pathlib import Path
from typing import Any, Iterator, Sequence

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests.sizes import DISABLE_RESOURCES_ENV, VALID_SIZES, test_size_of  # noqa: E402

NO_HOSTS_PATH = str(TESTS_DIR / "_no_user_hosts.toml")
ALL_SIZE_BUCKETS: tuple[str, ...] = (*VALID_SIZES, "unclassified")


def parse_size_spec(spec: str) -> tuple[bool, frozenset[str]]:
    """解析 --size 参数，返回 (is_all, selected_sizes)。"""
    raw = (spec or "all").strip().lower()
    if not raw or raw == "all":
        return True, frozenset(VALID_SIZES)
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if not parts:
        raise ValueError(f"无效的 --size 参数：{spec!r}")
    if "all" in parts:
        unknown = [p for p in parts if p != "all" and p not in VALID_SIZES]
        if unknown:
            raise ValueError(f"未知尺寸标签：{unknown!r}（可选：{', '.join(VALID_SIZES)}, all）")
        return True, frozenset(VALID_SIZES)
    unknown = [p for p in parts if p not in VALID_SIZES]
    if unknown:
        raise ValueError(f"未知尺寸标签：{unknown!r}（可选：{', '.join(VALID_SIZES)}, all）")
    return False, frozenset(parts)


def _discover_dir(loader: unittest.TestLoader, target_dir: Path) -> unittest.TestSuite:
    """按 unittest discover -s tests 同口径发现目录（兼容 tests/ 无 __init__.py）。"""
    resolved = target_dir.resolve()
    tests_root = TESTS_DIR.resolve()
    if resolved == tests_root:
        return loader.discover(start_dir=str(resolved), top_level_dir=str(resolved))
    try:
        resolved.relative_to(tests_root)
        if (resolved / "__init__.py").is_file():
            return loader.discover(start_dir=str(resolved), top_level_dir=str(tests_root))
    except ValueError:
        pass
    return loader.discover(start_dir=str(resolved), top_level_dir=str(resolved))


def _target_to_suite(loader: unittest.TestLoader, target: str) -> unittest.TestSuite:
    """将文件路径、目录路径或点分模块/用例名统一加载为 TestSuite。"""
    norm = target.replace("\\", "/").strip()
    cand = Path(target)
    if not cand.is_absolute():
        rel_cand = ROOT / norm
        if rel_cand.exists():
            cand = rel_cand
    if cand.exists():
        resolved = cand.resolve()
        if resolved.is_dir():
            return _discover_dir(loader, resolved)
        if resolved.is_file() and resolved.suffix == ".py":
            try:
                rel = resolved.relative_to(ROOT).with_suffix("")
                mod_name = ".".join(rel.parts)
                return loader.loadTestsFromName(mod_name)
            except ValueError:
                return loader.discover(
                    start_dir=str(resolved.parent),
                    pattern=resolved.name,
                    top_level_dir=str(resolved.parent),
                )
    return loader.loadTestsFromName(target)


def discover_tests(targets: Sequence[str] = ()) -> unittest.TestSuite:
    """发现全部测试或指定目标路径/模块对应的测试套件。"""
    loader = unittest.defaultTestLoader
    if not targets:
        return _discover_dir(loader, TESTS_DIR)
    suite = unittest.TestSuite()
    for target in targets:
        suite.addTests(_target_to_suite(loader, target))
    return suite


def _iter_cases(suite: unittest.TestSuite | unittest.TestCase) -> Iterator[unittest.TestCase]:
    if isinstance(suite, unittest.TestSuite):
        for item in suite:
            yield from _iter_cases(item)
    elif suite is not None:
        yield suite


def _is_loader_error(case: unittest.TestCase) -> bool:
    return case.__class__.__name__ == "_FailedTest"


def filter_suite(
    suite: unittest.TestSuite,
    *,
    is_all: bool,
    sizes: frozenset[str],
    include_unclassified: bool = False,
) -> tuple[unittest.TestSuite, int]:
    """按尺寸过滤测试套件，返回 (filtered_suite, filtered_out_count)。"""
    selected = unittest.TestSuite()
    skipped_by_size = 0
    for case in _iter_cases(suite):
        if _is_loader_error(case) or is_all:
            selected.addTest(case)
            continue
        sz = test_size_of(case)
        if sz in sizes or (sz is None and include_unclassified):
            selected.addTest(case)
        else:
            skipped_by_size += 1
    return selected, skipped_by_size


def _safe_test_id(test: Any) -> str:
    fn = getattr(test, "id", None)
    if callable(fn):
        try:
            return str(fn())
        except Exception:
            pass
    return str(test)


_HOLDER_TARGET_RE = re.compile(r"\(([^()]+)\)\s*$")


def _collect_class_sizes(suite: unittest.TestSuite) -> dict[str, str]:
    """预先收集测试套件中所有测试类的 strclass -> size 映射，供类级 setUpClass 跳过/报错归类。"""
    mapping: dict[str, str] = {}
    for case in _iter_cases(suite):
        cls = case.__class__
        sz = test_size_of(cls)
        if sz:
            mapping[_unittest_util.strclass(cls)] = sz
    return mapping


def _resolve_size(test: Any, tid: str, class_sizes: dict[str, str]) -> str:
    direct = test_size_of(test)
    if direct:
        return direct
    m = _HOLDER_TARGET_RE.search(tid)
    if m:
        sz = class_sizes.get(m.group(1).strip())
        if sz:
            return sz
    return "unclassified"


_STATUS_PRIORITY: dict[str, int] = {
    "passed": 0,
    "xfail": 1,
    "skipped": 2,
    "xpass": 3,
    "failed": 4,
    "error": 5,
}


class TimedTestResult(unittest.TextTestResult):
    """记录每条用例的尺寸、耗时与结果状态（覆盖 unittest.TestResult 全部 7 个终态回调）。"""

    def __init__(
        self,
        stream: Any,
        descriptions: bool,
        verbosity: int,
        *,
        class_sizes: dict[str, str] | None = None,
    ) -> None:
        super().__init__(stream, descriptions, verbosity)
        self._class_sizes: dict[str, str] = dict(class_sizes or {})
        self._starts: dict[str, float] = {}
        self._status: dict[str, tuple[str, str | None]] = {}
        self.records: list[dict[str, Any]] = []
        self.subtest_failures: int = 0
        self.subtest_errors: int = 0

    def _merge_status(self, tid: str, status: str, reason: str | None = None) -> None:
        """按严格优先级（error > failed > xpass > skipped > xfail > passed）归并同一用例的状态。"""
        prev = self._status.get(tid)
        if prev is None or _STATUS_PRIORITY.get(status, -1) > _STATUS_PRIORITY.get(prev[0], -1):
            self._status[tid] = (status, reason)
        elif prev[0] == status and reason and not prev[1]:
            self._status[tid] = (status, reason)

    def _record_non_case_event(self, test: Any, status: str, reason: str | None = None) -> None:
        """为未经过 startTest/stopTest 的类级或模块级事件（如 setUpClass 跳过/报错）直接补记报告条目。"""
        tid = _safe_test_id(test)
        rec: dict[str, Any] = {
            "id": tid,
            "size": _resolve_size(test, tid, self._class_sizes),
            "duration_s": 0.0,
            "status": status,
        }
        if reason:
            rec["reason"] = reason
        self.records.append(rec)

    def _active_tid(self, test: Any) -> str | None:
        """定位当前处于活跃 startTest 中的用例 id（兼容 _SubTest.test_case 指向父用例）。"""
        tid = _safe_test_id(test)
        if tid in self._starts:
            return tid
        parent = getattr(test, "test_case", None)
        if parent is not None:
            ptid = _safe_test_id(parent)
            if ptid in self._starts:
                return ptid
        return None

    def startTest(self, test: unittest.TestCase) -> None:
        self._starts[_safe_test_id(test)] = time.monotonic()
        super().startTest(test)

    def addSuccess(self, test: unittest.TestCase) -> None:
        self._merge_status(_safe_test_id(test), "passed")
        super().addSuccess(test)

    def addFailure(self, test: unittest.TestCase, err: Any) -> None:
        active = self._active_tid(test)
        if active is not None:
            self._merge_status(active, "failed")
        else:
            self._record_non_case_event(test, "failed")
        super().addFailure(test, err)

    def addError(self, test: unittest.TestCase, err: Any) -> None:
        active = self._active_tid(test)
        if active is not None:
            self._merge_status(active, "error")
        else:
            self._record_non_case_event(test, "error")
        super().addError(test, err)

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        active = self._active_tid(test)
        if active is not None:
            self._merge_status(active, "skipped", reason)
        else:
            self._record_non_case_event(test, "skipped", reason)
        super().addSkip(test, reason)

    def addExpectedFailure(self, test: unittest.TestCase, err: Any) -> None:
        self._merge_status(_safe_test_id(test), "xfail")
        super().addExpectedFailure(test, err)

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        self._merge_status(_safe_test_id(test), "xpass")
        super().addUnexpectedSuccess(test)

    def addSubTest(self, test: unittest.TestCase, subtest: Any, err: Any) -> None:
        if err is not None:
            is_failure = issubclass(err[0], test.failureException)
            if is_failure:
                self.subtest_failures += 1
                self._merge_status(_safe_test_id(test), "failed")
            else:
                self.subtest_errors += 1
                self._merge_status(_safe_test_id(test), "error")
        super().addSubTest(test, subtest, err)

    def stopTest(self, test: unittest.TestCase) -> None:
        tid = _safe_test_id(test)
        t0 = self._starts.pop(tid, None)
        elapsed = (time.monotonic() - t0) if t0 is not None else 0.0
        status, reason = self._status.pop(tid, ("unknown", None))
        rec: dict[str, Any] = {
            "id": tid,
            "size": _resolve_size(test, tid, self._class_sizes),
            "duration_s": round(elapsed, 4),
            "status": status,
        }
        if reason:
            rec["reason"] = reason
        self.records.append(rec)
        super().stopTest(test)


@contextlib.contextmanager
def isolated_test_env(disable_resources: Sequence[str] = ()) -> Iterator[Path]:
    """为单次测试运行注入离线隔离环境变量，结束时释放 SQLite 连接并恢复环境。"""
    managed_keys = (
        "LABMON_STATE",
        "LABMON_HOSTS",
        "LABMON_NO_NOTIFY",
        "LABMON_NO_KEYCHAIN",
        "LABMON_LAN",
        "LABMON_NO_HOSTCHECK",
        "LABMON_FAKE_DISK_FREE_GB",
        DISABLE_RESOURCES_ENV,
    )
    saved = {k: os.environ.get(k) for k in managed_keys}
    tmp_dir = tempfile.TemporaryDirectory(prefix="labmon-test-state-")
    state_path = Path(tmp_dir.name)
    try:
        os.environ["LABMON_STATE"] = str(state_path)
        os.environ["LABMON_HOSTS"] = NO_HOSTS_PATH
        os.environ["LABMON_NO_NOTIFY"] = "1"
        os.environ["LABMON_NO_KEYCHAIN"] = "1"
        os.environ["LABMON_LAN"] = "off"
        os.environ["LABMON_NO_HOSTCHECK"] = "1"
        os.environ.setdefault("LABMON_FAKE_DISK_FREE_GB", "200")
        if disable_resources:
            existing = [x.strip() for x in os.environ.get(DISABLE_RESOURCES_ENV, "").split(",") if x.strip()]
            merged = list(dict.fromkeys([*existing, *[x.strip() for x in disable_resources if x.strip()]]))
            os.environ[DISABLE_RESOURCES_ENV] = ",".join(merged)
        yield state_path
    finally:
        store_mod = sys.modules.get("labmon.store")
        if store_mod is not None and hasattr(store_mod, "close_all"):
            try:
                store_mod.close_all()
            except Exception:
                pass
        try:
            tmp_dir.cleanup()
        except OSError:
            pass
        for k, prev in saved.items():
            if prev is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev


def build_report(
    records: Sequence[dict[str, Any]],
    *,
    duration_s: float,
    slowest_n: int,
    size_spec: str,
    filtered_out: int,
    result: unittest.TestResult,
    selected_ids: Sequence[str] | None = None,
    selected_total: int | None = None,
    discovered_total: int | None = None,
) -> dict[str, Any]:
    """根据运行记录与筛选前后发现用例汇总尺寸分布、状态统计与最慢用例报告。"""
    sizes_summary: dict[str, dict[str, Any]] = {
        b: {"count": 0, "duration_s": 0.0} for b in ALL_SIZE_BUCKETS
    }
    passed = failed = errors = skipped = 0
    for rec in records:
        bucket = rec["size"] if rec["size"] in sizes_summary else "unclassified"
        sizes_summary[bucket]["count"] += 1
        sizes_summary[bucket]["duration_s"] += float(rec["duration_s"])
        st = rec["status"]
        if st in ("passed", "xfail"):
            passed += 1
        elif st in ("failed", "xpass"):
            failed += 1
        elif st == "error":
            errors += 1
        elif st == "skipped":
            skipped += 1
    for bucket in sizes_summary.values():
        bucket["duration_s"] = round(bucket["duration_s"], 4)
    ranked = sorted(records, key=lambda r: (-float(r["duration_s"]), r["id"]))
    slowest = ranked[: max(0, slowest_n)] if slowest_n > 0 else []
    sel_ids = (
        [str(tid) for tid in selected_ids]
        if selected_ids is not None
        else [str(r["id"]) for r in records if isinstance(r, dict) and r.get("id")]
    )
    sel_total = int(selected_total) if selected_total is not None else (
        len(sel_ids) if selected_ids is not None else len(records)
    )
    disc_total = int(discovered_total) if discovered_total is not None else (sel_total + int(filtered_out))
    return {
        "size_spec": size_spec,
        "ok": result.wasSuccessful(),
        # 发现口径（筛选前/后测试方法数与 ID，不受 setUpClass/setUpModule 整类跳过压缩影响）
        "discovered_total": disc_total,
        "selected_total": sel_total,
        "selected_ids": sel_ids,
        # 运行结果记录口径（与 records 逐条状态汇总一致；subTest 明细另计）
        "total": len(records),
        "passed": passed,
        "failed": failed,
        "errors": errors,
        "skipped": skipped,
        "subtest_failures": int(getattr(result, "subtest_failures", 0)),
        "subtest_errors": int(getattr(result, "subtest_errors", 0)),
        "filtered_out": filtered_out,
        "duration_s": round(duration_s, 4),
        "sizes": sizes_summary,
        "slowest": slowest,
        "tests": list(records),
    }


def format_slowest_text(report: dict[str, Any]) -> str:
    """格式化终端输出的最慢 N 项用例列表。"""
    slowest = report.get("slowest") or []
    if not slowest:
        return ""
    lines = [f"\n最慢的 {len(slowest)} 项用例（总计 {report['total']} 项，耗时 {report['duration_s']:.2f}s）："]
    for item in slowest:
        lines.append(f"  {item['duration_s']:6.3f}s  [{item['size']:<12}]  {item['id']} ({item['status']})")
    return "\n".join(lines) + "\n"


def format_summary_md(report: dict[str, Any]) -> str:
    """生成可供 CI Job Summary 使用的 Markdown 耗时与尺寸统计摘要。"""
    status_word = "PASS" if report["ok"] else "FAIL"
    sel_total = int(report.get("selected_total", report["total"]))
    disc_total = int(report.get("discovered_total", sel_total + int(report["filtered_out"])))
    lines = [
        f"## 测试报告（{status_word} | `--size {report['size_spec']}`）",
        "",
        "| 指标 | 数值 |",
        "|---|---|",
        f"| 发现 / 选中 / 过滤跳过 | {disc_total} / {sel_total} / {report['filtered_out']} |",
        f"| 结果记录数（通过 / 跳过 / 失败 / 错误） | {report['total']}（{report['passed']} / {report['skipped']} / {report['failed']} / {report['errors']}） |",
        f"| 总耗时 | {report['duration_s']:.2f}s |",
        "",
        "### 按尺寸统计",
        "",
        "| 尺寸 | 用例数 | 累计耗时 (s) |",
        "|---|---:|---:|",
    ]
    for bucket in ALL_SIZE_BUCKETS:
        info = report["sizes"][bucket]
        if info["count"] > 0:
            lines.append(f"| `{bucket}` | {info['count']} | {info['duration_s']:.3f} |")
    slowest = report.get("slowest") or []
    if slowest:
        lines.extend([
            "",
            f"### 最慢的 {len(slowest)} 项用例",
            "",
            "| 耗时 (s) | 尺寸 | 状态 | 用例 |",
            "|---:|---|---|---|",
        ])
        for item in slowest:
            lines.append(
                f"| {item['duration_s']:.3f} | `{item['size']}` | {item['status']} | `{item['id']}` |"
            )
    return "\n".join(lines) + "\n"


def _write_utf8_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tests/run.py",
        description="labmon 零依赖标准库测试运行器（支持按尺寸过滤、耗时排名与报告输出）",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="可选：指定测试文件、目录或点分模块/用例名；省略时发现 tests/ 下全部用例",
    )
    parser.add_argument(
        "--size",
        default="all",
        help="筛选尺寸：small | medium | large | all，支持逗号组合如 small,medium（默认 all）",
    )
    parser.add_argument(
        "--include-unclassified",
        action="store_true",
        help="按尺寸筛选时，同时纳入尚未声明 TEST_SIZE 的存量用例（--size all 时默认已全部纳入）",
    )
    parser.add_argument(
        "--slowest",
        type=int,
        default=20,
        help="打印最慢的 N 项用例（默认 20，传 0 关闭）",
    )
    parser.add_argument(
        "--report",
        default="",
        help="可选：写出 JSON 报告路径（未传入时不写盘，不污染工作树）",
    )
    parser.add_argument(
        "--summary-md",
        default="",
        help="可选：写出 Markdown 摘要路径（供 CI Job Summary 使用）",
    )
    parser.add_argument(
        "--disable-resource",
        action="append",
        default=[],
        help="可选：禁用特定资源标签（如 posix / bash / node），可重复或逗号分隔",
    )
    parser.add_argument("-v", "--verbose", action="count", default=0, help="提高输出详细度")
    parser.add_argument("-q", "--quiet", action="store_true", help="静默模式（verbosity=0）")
    parser.add_argument("--failfast", action="store_true", help="首个失败/错误后立即停止")
    return parser


def run_tests(
    targets: Sequence[str] = (),
    *,
    size: str = "all",
    include_unclassified: bool = False,
    slowest: int = 20,
    report_path: str | Path | None = None,
    summary_md_path: str | Path | None = None,
    disable_resources: Sequence[str] = (),
    verbosity: int = 1,
    failfast: bool = False,
    stream: Any = None,
) -> tuple[int, dict[str, Any]]:
    """编程式运行测试并返回 (exit_code, report_dict)。"""
    is_all, sizes = parse_size_spec(size)
    out = sys.stderr if stream is None else stream
    denied: list[str] = []
    for item in disable_resources:
        denied.extend(tok.strip() for tok in str(item).split(",") if tok.strip())

    with isolated_test_env(disable_resources=denied):
        full_suite = discover_tests(targets)
        filtered, filtered_out = filter_suite(
            full_suite,
            is_all=is_all,
            sizes=sizes,
            include_unclassified=include_unclassified,
        )
        selected_ids = [_safe_test_id(case) for case in _iter_cases(filtered)]
        selected_total = len(selected_ids)
        discovered_total = selected_total + filtered_out
        class_sizes = _collect_class_sizes(filtered)
        t0 = time.monotonic()
        runner = unittest.TextTestRunner(
            stream=out,
            verbosity=verbosity,
            failfast=failfast,
            resultclass=lambda s, d, v: TimedTestResult(s, d, v, class_sizes=class_sizes),
        )
        result = runner.run(filtered)
        elapsed = time.monotonic() - t0

    assert isinstance(result, TimedTestResult)
    report = build_report(
        result.records,
        duration_s=elapsed,
        slowest_n=max(0, slowest),
        size_spec=size,
        filtered_out=filtered_out,
        result=result,
        selected_ids=selected_ids,
        selected_total=selected_total,
        discovered_total=discovered_total,
    )
    if slowest > 0:
        text = format_slowest_text(report)
        if text:
            out.write(text)
            out.flush()
    if report_path:
        _write_utf8_lf(Path(report_path), json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if summary_md_path:
        _write_utf8_lf(Path(summary_md_path), format_summary_md(report))
    return (0 if result.wasSuccessful() else 1), report


def build_sim_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tests/run.py sim",
        description="确定性多机调度模拟与不变量批量验证（Part of #897 T4）",
    )
    parser.add_argument(
        "--seeds",
        type=int,
        default=20,
        help="要运行的确定性随机种子数量（默认 20）",
    )
    parser.add_argument(
        "--start",
        type=int,
        default=1,
        help="起始种子号（默认 1，连续运行 start .. start+seeds-1）",
    )
    parser.add_argument(
        "--steps",
        type=int,
        default=8,
        help="每个种子的步进轮数（默认 8）",
    )
    parser.add_argument(
        "--failfast",
        action="store_true",
        help="首个失败种子后立即停止",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="仅输出最终汇总与失败详情")
    return parser


def run_sim_cli(argv: Sequence[str], *, stream: Any = None) -> int:
    """执行 tests/run.py sim --seeds N [--start S] [--steps K] 子命令，返回退出码。"""
    parser = build_sim_arg_parser()
    args = parser.parse_args(list(argv))
    if args.seeds <= 0:
        parser.error("--seeds 必须为正整数")
    if args.steps <= 0:
        parser.error("--steps 必须为正整数")

    from tests.sim.runner import format_repro_cmd, run_seeds

    out = sys.stdout if stream is None else stream
    seeds = list(range(int(args.start), int(args.start) + int(args.seeds)))
    t0 = time.monotonic()
    with isolated_test_env():
        results = run_seeds(seeds, steps=int(args.steps), failfast=bool(args.failfast))
    elapsed = time.monotonic() - t0
    passed = sum(1 for r in results if r.ok)
    failed = [r for r in results if not r.ok]
    launched = sum(r.launched for r in results)
    finished = sum(r.finished for r in results)
    alerts = sum(r.alerts_seen for r in results)

    for res in failed:
        out.write((res.error or f"seed={res.seed} failed") + "\n")
        out.write(f"快速复现：{format_repro_cmd(res.seed, res.steps)}\n")

    status = "PASS" if not failed else "FAIL"
    out.write(
        f"[sim] {status}: {passed}/{len(results)} 种子通过"
        f"（start={args.start}, steps={args.steps}, 放行={launched}, 收尾={finished}, "
        f"告警校验={alerts}, 总耗时 {elapsed:.2f}s）\n"
    )
    out.flush()
    return 0 if not failed else 1


def main(argv: Sequence[str] | None = None, *, stream: Any = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "sim":
        return run_sim_cli(raw_argv[1:], stream=stream)
    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)
    try:
        parse_size_spec(args.size)
    except ValueError as exc:
        parser.error(str(exc))
    verbosity = 0 if args.quiet else (1 + int(args.verbose))
    rc, _ = run_tests(
        targets=args.targets,
        size=args.size,
        include_unclassified=args.include_unclassified,
        slowest=args.slowest,
        report_path=args.report or None,
        summary_md_path=args.summary_md or None,
        disable_resources=args.disable_resource,
        verbosity=verbosity,
        failfast=args.failfast,
        stream=stream,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
