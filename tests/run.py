"""零依赖标准库测试运行器（Part of #897 T1）。

用法示例：
    python tests/run.py pre-pr
    python tests/run.py pre-pr --ratchets-only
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
import dataclasses
import hashlib
import importlib.util
import io
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.util as _unittest_util
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.local_slot_pool import acquire_cpu_slot, child_slot_env, lower_priority  # noqa: E402
from labmon.worker import osutil as _osutil  # noqa: E402
from tests.sizes import _SizedTest, DISABLE_RESOURCES_ENV, VALID_SIZES, test_size_of  # noqa: E402

DEFAULT_SLOWEST = 5
NO_HOSTS_PATH = str(TESTS_DIR / "_no_user_hosts.toml")
ALL_SIZE_BUCKETS: tuple[str, ...] = (*VALID_SIZES, "unclassified")
SHARD_ISOLATED_ENV = "LABMON_TEST_SHARD_ISOLATED"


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


def _resolve_target_path(target: str) -> Path | None:
    """按当前工作目录优先、仓库根目录兜底解析文件系统测试目标；非路径目标返回 None。"""
    norm = target.replace("\\", "/").strip()
    cand = Path(target)
    if cand.exists():
        return cand.resolve()
    if not cand.is_absolute():
        rel_cand = ROOT / norm
        if rel_cand.exists():
            return rel_cand.resolve()
    return None


def _normalize_targets_for_manifest(targets: Sequence[str]) -> list[str]:
    """将文件系统相对路径按调用者当前工作目录规范化为绝对路径，避免子进程 cwd=ROOT 找不到目标。"""
    resolved_list: list[str] = []
    for target in targets:
        p = _resolve_target_path(target)
        resolved_list.append(str(p) if p is not None else str(target))
    return resolved_list


def _target_to_suite(loader: unittest.TestLoader, target: str) -> unittest.TestSuite:
    """将文件路径、目录路径或点分模块/用例名统一加载为 TestSuite。"""
    resolved = _resolve_target_path(target)
    if resolved is not None:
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
    selected = _TimedSuite()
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
_SETUP_CLASS_RE = re.compile(r"^setUpClass \(([^()]+)\)$")
_SETUP_MODULE_RE = re.compile(r"^setUpModule \(([^()]+)\)$")
_TEARDOWN_FIXTURE_RE = re.compile(r"^(?:tearDownClass|tearDownModule) \(([^()]+)\)$")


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


class _TimedSuite(unittest.TestSuite):
    """沿用 unittest 的跳过、异常和清理语义，在夹具边界计时。"""

    @staticmethod
    @contextlib.contextmanager
    def _measure(result, name, scope):
        start = time.monotonic()
        pos = len(result.fixture_timings)
        try:
            yield
        finally:
            # unittest 在下一模块的 setup 入口内调用上一模块的 teardown。
            nested = sum(r["duration_s"] for r in result.fixture_timings[pos:])
            elapsed = max(0.0, time.monotonic() - start - nested)
            result.fixture_timings.append({"id": f"{name} ({scope})", "duration_s": round(elapsed, 6)})

    def _handleClassSetUp(self, test, result):
        cls = type(test)
        if result._previousTestClass is cls:
            return
        with self._measure(result, "setUpClass", _unittest_util.strclass(cls)):
            super()._handleClassSetUp(test, result)

    def _tearDownPreviousClass(self, test, result):
        cls = result._previousTestClass
        if cls is None or cls is type(test):
            return
        with self._measure(result, "tearDownClass", _unittest_util.strclass(cls)):
            super()._tearDownPreviousClass(test, result)

    def _handleModuleFixture(self, test, result):
        module = type(test).__module__
        if module == self._get_previous_module(result):
            return
        with self._measure(result, "setUpModule", module):
            super()._handleModuleFixture(test, result)

    def _handleModuleTearDown(self, result):
        module = self._get_previous_module(result)
        if module is not None:
            with self._measure(result, "tearDownModule", module):
                super()._handleModuleTearDown(result)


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
        self.fixture_timings: list[dict[str, Any]] = []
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


def _merge_disabled_resources(existing_raw: str, extra: Sequence[str]) -> str:
    """合并既有与新增的资源禁用标签（唯一实现，供单进程隔离与分片子进程共用）。"""
    existing = [x.strip() for x in existing_raw.split(",") if x.strip()]
    merged = list(dict.fromkeys([*existing, *[x.strip() for x in extra if x.strip()]]))
    return ",".join(merged)


def _make_isolated_env(
    base_env: Mapping[str, str],
    *,
    state_dir: Path,
    hosts_path: str | Path,
    disable_resources: Sequence[str] = (),
    overrides_only: bool = False,
) -> dict[str, str]:
    """子进程使用完整环境，当前进程只需临时覆盖隔离相关变量。"""
    env = {
        "LABMON_STATE": str(state_dir),
        "LABMON_HOSTS": str(hosts_path),
        "LABMON_NO_NOTIFY": "1",
        "LABMON_NO_KEYCHAIN": "1",
        "LABMON_LAN": "off",
        "LABMON_NO_HOSTCHECK": "1",
        "LABMON_FAKE_DISK_FREE_GB": base_env.get("LABMON_FAKE_DISK_FREE_GB", "200"),
    }
    if disable_resources:
        env[DISABLE_RESOURCES_ENV] = _merge_disabled_resources(
            base_env.get(DISABLE_RESOURCES_ENV, ""), disable_resources,
        )
    if overrides_only:
        return env
    return {**base_env, **env, "PYTHONUNBUFFERED": "1"}


@contextlib.contextmanager
def isolated_test_env(
    disable_resources: Sequence[str] = (),
    *,
    state_dir: str | Path | None = None,
    hosts_path: str | Path | None = None,
    respect_shard_env: bool = False,
) -> Iterator[Path]:
    """为单次测试运行注入离线隔离环境变量，结束时释放 SQLite 连接并恢复环境。

    当显式传入 state_dir 或处于并行分片子进程（LABMON_TEST_SHARD_ISOLATED=1）时，
    尊重父进程指定的隔离状态目录与 hosts 路径，不再覆写为新的临时目录。
    """
    in_shard = bool(respect_shard_env and os.environ.get(SHARD_ISOLATED_ENV) == "1")
    external_state = state_dir if state_dir is not None else (os.environ.get("LABMON_STATE") if in_shard else None)
    tmp_dir: tempfile.TemporaryDirectory[str] | None = None
    if external_state:
        state_path = Path(external_state)
        state_path.mkdir(parents=True, exist_ok=True)
    else:
        tmp_dir = tempfile.TemporaryDirectory(prefix="labmon-test-state-")
        state_path = Path(tmp_dir.name)

    if hosts_path is not None:
        resolved_hosts = str(hosts_path)
    elif in_shard and os.environ.get("LABMON_HOSTS"):
        resolved_hosts = str(os.environ["LABMON_HOSTS"])
    else:
        resolved_hosts = NO_HOSTS_PATH

    overrides = _make_isolated_env(
        os.environ, state_dir=state_path, hosts_path=resolved_hosts,
        disable_resources=disable_resources, overrides_only=True,
    )
    saved = {k: os.environ.get(k) for k in (*overrides, DISABLE_RESOURCES_ENV)}
    try:
        os.environ.update(overrides)
        yield state_path
    finally:
        store_mod = sys.modules.get("labmon.store")
        if store_mod is not None and hasattr(store_mod, "close_all"):
            try:
                store_mod.close_all()
            except Exception:
                pass
        if tmp_dir is not None:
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
    result: unittest.TestResult | None = None,
    ok: bool | None = None,
    subtest_failures: int | None = None,
    subtest_errors: int | None = None,
    parallel: dict[str, Any] | None = None,
    selected_ids: Sequence[str] | None = None,
    selected_total: int | None = None,
    discovered_total: int | None = None,
) -> dict[str, Any]:
    """根据运行记录与筛选前后发现用例汇总尺寸分布、状态统计与最慢用例报告（串/并行唯一实现）。"""
    sizes_summary: dict[str, dict[str, Any]] = {
        b: {"count": 0, "duration_s": 0.0} for b in ALL_SIZE_BUCKETS
    }
    passed = failed = errors = skipped = 0
    for rec in records:
        bucket = rec["size"] if rec.get("size") in sizes_summary else "unclassified"
        sizes_summary[bucket]["count"] += 1
        sizes_summary[bucket]["duration_s"] += float(rec.get("duration_s", 0.0))
        st = rec.get("status")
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
    ranked = sorted(records, key=lambda r: (-float(r.get("duration_s", 0.0)), str(r.get("id", ""))))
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
    resolved_ok = (
        bool(ok)
        if ok is not None
        else (result.wasSuccessful() if result is not None else (failed == 0 and errors == 0))
    )
    resolved_st_fail = (
        int(subtest_failures)
        if subtest_failures is not None
        else int(getattr(result, "subtest_failures", 0))
    )
    resolved_st_err = (
        int(subtest_errors)
        if subtest_errors is not None
        else int(getattr(result, "subtest_errors", 0))
    )
    report: dict[str, Any] = {
        "schema_version": 2,
        "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
        "commit": os.environ.get("GITHUB_SHA", ""),
        "run_attempt": int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
        "suite": size_spec, "shard_index": 0, "shard_count": 1,
        "plan_digest": _digest(sel_ids),
        "discovered_ids_digest": _digest(sorted(sel_ids)) if not filtered_out else None,
        "fixture_timings": getattr(result, "fixture_timings", []),
        "parallel": parallel,
        "size_spec": size_spec,
        "ok": resolved_ok,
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
        "subtest_failures": resolved_st_fail,
        "subtest_errors": resolved_st_err,
        "filtered_out": int(filtered_out),
        "duration_s": round(duration_s, 4),
        "sizes": sizes_summary,
        "slowest": slowest,
        "tests": list(records),
    }
    return report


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
    if report.get("parallel"):
        par = report["parallel"]
        cons = "PASS" if par.get("conservation_ok") else "FAIL"
        lines.insert(
            7,
            f"| 并行分片 | {par.get('workers', 1)} workers（完成 {par.get('shards_ok', 0)}/{par.get('shards_total', 0)}，守恒校验 {cons}） |",
        )
    return "\n".join(lines) + "\n"


def _shard_group_key(case: unittest.TestCase) -> str:
    """为用例生成稳定分片归组键（类级；含模块级 fixture 时归为模块级；loader error 独立）。"""
    if _is_loader_error(case):
        return f"__loader_error__:{_safe_test_id(case)}"
    cls = case.__class__
    mod_name = cls.__module__
    mod = sys.modules.get(mod_name)
    split = vars(cls).get("CI_SPLIT_BY_METHOD") is True
    if mod is not None and (
        callable(getattr(mod, "setUpModule", None))
        or callable(getattr(mod, "tearDownModule", None))
    ):
        if split:
            raise ValueError(f"{mod_name} 有模块夹具，不能按方法拆分")
        return f"mod:{mod_name}"
    if split:
        for base in cls.__mro__:
            if base not in (_SizedTest, unittest.TestCase) and {"setUpClass", "tearDownClass"} & vars(base).keys():
                raise ValueError(f"{cls.__name__} 有类夹具，不能按方法拆分")
        return f"method:{_safe_test_id(case)}"
    return f"cls:{mod_name}.{cls.__qualname__}"


def load_timings(path: str | Path | None) -> dict[str, float]:
    """从前次测试报告 JSON 或 id->seconds 映射文件加载历史耗时提示。"""
    if not path:
        return {}
    p = Path(path)
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    if p == DEFAULT_TIMINGS and (raw.get("schema_version") != 1 or not isinstance(raw.get("tests"), dict)):
        return {}
    items = raw.get("tests", raw)
    if isinstance(items, list):
        items = {r["id"]: r.get("duration_s") for r in items if isinstance(r, dict) and isinstance(r.get("id"), str)}
    if not isinstance(items, dict):
        return {}
    try:
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in items.values()):
            return {}
    except OverflowError:
        return {}
    return {k: float(v) for k, v in items.items()}


def _module_cost(module: str, count: int) -> float:
    """缺历史耗时时按文件大小估算，多个类分摊同一模块，避免重复计权。"""
    filename = getattr(sys.modules.get(module), "__file__", None)
    try:
        size = os.path.getsize(filename) if filename else 0
    except OSError:
        size = 0
    # 一般用例约 2 KiB，保留按条数的基础权重，兼顾夹具多和参数化的模块。
    return 0.025 * (1 + size / (2048 * count)) if size else 0.05


def partition_cases(
    cases: Sequence[unittest.TestCase],
    workers: int,
    *,
    timings: Mapping[str, float] | None = None,
    pinned: frozenset[str] = frozenset(),
    first_slots: int = 1,
) -> list[list[str]]:
    """按稳定测试 ID 与类/模块归组 + LPT 贪心均衡，将用例确定性切分为 <= workers 个分片。"""
    if not cases:
        return []
    n_workers = max(1, int(workers))
    groups: dict[str, list[str]] = {}
    modules: dict[str, str] = {}
    small: set[str] = set()
    counts_by_module: dict[str, int] = {}
    for case in cases:
        gk = _shard_group_key(case)
        module = case.__class__.__module__
        modules[gk] = module
        counts_by_module[module] = counts_by_module.get(module, 0) + 1
        tid = _safe_test_id(case)
        groups.setdefault(gk, []).append(tid)
        if test_size_of(case) == "small":
            small.add(tid)

    costs = {mod: _module_cost(mod, count) for mod, count in counts_by_module.items()}
    timing_map = timings or {}
    weighted: list[tuple[float, int, str, list[str]]] = []
    for gk in sorted(groups):
        ids = sorted(groups[gk])
        # SmallTest 禁止子进程、线程与网络，冷启动时按普通用例的一半估算。
        cost = costs[modules[gk]]
        weight = 0.0
        for tid in ids:
            fallback = timing_map.get(gk, cost / 2 if tid in small else cost)
            weight += max(0.01, float(timing_map.get(tid, fallback)))
        weighted.append((weight, len(ids), gk, ids))

    weighted.sort(key=lambda item: (item[2] not in pinned, -item[0], -item[1], item[2]))
    bucket_count = min(n_workers, len(weighted))
    loads = [0.0] * bucket_count
    counts = [0] * bucket_count
    shards: list[list[str]] = [[] for _ in range(bucket_count)]

    for weight, cnt, gk, ids in weighted:
        limit = min(first_slots, bucket_count) if gk in pinned else bucket_count
        target = min(range(limit), key=lambda i: (loads[i], counts[i], i))
        shards[target].extend(ids)
        loads[target] += weight
        counts[target] += cnt
    # 每个分片内部按稳定测试 ID 字典序排列，保持与串行 discover 相同的相对顺序子序列
    for sh in shards:
        sh.sort()
    return shards


DEFAULT_TIMINGS = TESTS_DIR / "ci_timings.json"
TYPE_CLASSES = {"test_type_gate.TypeGateLargeTest", "test_ui_assets.PageContractTest"}
PAGE_CLASS = "test_pages.PagesTest"


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def ci_plan(cases, version, timings, workers=4):
    """每个任务从同一全集独立计算所有槽。计划摘要覆盖资源归属、槽序和 ID。"""
    ids = sorted(_safe_test_id(c) for c in cases)
    if len(set(ids)) != len(ids) or any(_is_loader_error(c) for c in cases):
        raise ValueError("测试发现失败或存在重复 ID")
    counts = {"fast": 2, "large": 4, "pages": 1} if version == "3.11" else {"fast": 1, "large": 1}
    groups = {key: [] for key in counts}
    pinned = set()
    for case in cases:
        name = _unittest_util.strclass(type(case)).removeprefix("tests.")
        key = "fast" if test_size_of(case) in ("small", "medium") else "large"
        if name == PAGE_CLASS and "pages" in groups:
            key = "pages"
        if name in TYPE_CLASSES:
            pinned.add(_shard_group_key(case))
        groups[key].append(case)
    plan = {}
    for key, group in groups.items():
        slots = partition_cases(group, counts[key] * workers, timings=timings,
                                pinned=frozenset(pinned), first_slots=workers)
        plan[key] = [slots[i * workers:(i + 1) * workers] for i in range(counts[key])]
    assigned = [tid for runners in plan.values() for slots in runners for slot in slots for tid in slot]
    if Counter(assigned) != Counter(ids):
        raise ValueError("跨任务分片不守恒")
    return plan, {"plan_digest": _digest(plan), "discovered_ids_digest": _digest(ids)}


def _exclude_passed(suite, report_path):
    """定向加载的 tests.xxx 与全套 discover 的 xxx 只差包前缀。"""
    report = json.loads(Path(report_path).read_text(encoding="utf-8"))
    if report["ok"] is not True:
        raise ValueError("棘轮未通过")
    selected = {tid.removeprefix("tests.") for tid in report["selected_ids"]}
    passed = [r["id"].removeprefix("tests.") for r in report["tests"] if r["status"] in ("passed", "xfail")]
    done = set(passed)
    cases = list(_iter_cases(suite))
    if (len(selected) != report["selected_total"] or len(done) != len(passed) or not done <= selected
            or not selected.issubset(c.id().removeprefix("tests.") for c in cases)):
        raise ValueError("棘轮报告与当前发现全集不一致")
    return _TimedSuite(c for c in cases if c.id().removeprefix("tests.") not in done)


def _collect_scope_maps(cases: Sequence[unittest.TestCase]) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    """收集 strclass -> 用例 ID 列表与 module -> 用例 ID 列表，供类/模块级 skip/error 守恒核对。"""
    class_to_ids: dict[str, list[str]] = {}
    module_to_ids: dict[str, list[str]] = {}
    for case in cases:
        tid = _safe_test_id(case)
        if _is_loader_error(case):
            continue
        cls = case.__class__
        class_to_ids.setdefault(_unittest_util.strclass(cls), []).append(tid)
        module_to_ids.setdefault(cls.__module__, []).append(tid)
    return class_to_ids, module_to_ids


def verify_shard_conservation(
    expected_ids: Sequence[str],
    class_to_ids: Mapping[str, Sequence[str]],
    module_to_ids: Mapping[str, Sequence[str]],
    shard_results: Sequence[dict[str, Any]],
    *,
    failfast: bool = False,
) -> tuple[bool, list[str]]:
    """严格校验多进程分片的发现分配、执行覆盖与子进程退出状态 100% 无漏无重。"""
    errors: list[str] = []
    expected_list = list(expected_ids)
    expected_set = set(expected_list)
    if len(expected_set) != len(expected_list):
        errors.append(f"父进程发现集合内部存在重复测试 ID（总计 {len(expected_list)}，去重 {len(expected_set)}）")

    matched_seen: set[str] = set()
    matched_dups: set[str] = set()
    direct_seen: set[str] = set()
    direct_dups: set[str] = set()
    covered_ids: set[str] = set()
    any_shard_failed = False

    for sh in shard_results:
        idx = int(sh.get("index", -1))
        rc = sh.get("returncode")
        timed_out = bool(sh.get("timed_out"))
        cancelled = bool(sh.get("cancelled"))
        cleanup_error = sh.get("cleanup_error")
        spawn_error = sh.get("spawn_error")
        io_error = sh.get("io_error")
        rep = sh.get("report")
        allowed_set = set(sh.get("allowed_ids") or ())

        if cleanup_error:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 进程清理失败：{cleanup_error}")
        if io_error:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 产物读取失败：{io_error}")
        if spawn_error:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 启动或执行异常：{spawn_error}")
            continue
        if cancelled:
            if not failfast:
                any_shard_failed = True
                errors.append(f"分片 #{idx} 被意外取消")
            continue
        if timed_out:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 执行超时并被终止")
            continue
        if not isinstance(rep, dict):
            any_shard_failed = True
            errors.append(f"分片 #{idx} 缺少有效 JSON 报告（returncode={rc}）")
            continue
        if isinstance(rc, int) and rc < 0:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 被信号异常终止（signal={-rc}）")
        rep_ok = rep.get("ok") is True
        if rc != 0 and rep_ok:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 退出码非零（returncode={rc}）但报告声称 ok=True")
        if rc == 0 and not rep_ok:
            any_shard_failed = True
            errors.append(f"分片 #{idx} 退出码为 0 但报告 ok={rep.get('ok')!r}")
        if not rep_ok or rc != 0:
            any_shard_failed = True

        missing_in_shard = [str(x) for x in (rep.get("missing_ids") or ()) if x]
        if missing_in_shard:
            errors.append(
                f"分片 #{idx} 未发现 {len(missing_in_shard)} 项已分配用例（示例：{', '.join(missing_in_shard[:5])}）"
            )
        for tid in rep.get("matched_ids") or ():
            s_tid = str(tid)
            if s_tid in matched_seen:
                matched_dups.add(s_tid)
            matched_seen.add(s_tid)

        unexpected_in_shard: list[str] = []
        shard_direct_ids: set[str] = set()
        setup_candidates: list[tuple[str, str, str, str]] = []
        for rec in rep.get("tests") or ():
            if not isinstance(rec, dict):
                continue
            rtid = str(rec.get("id", ""))
            rst = str(rec.get("status", ""))
            if rtid in allowed_set:
                if rtid in direct_seen:
                    direct_dups.add(rtid)
                direct_seen.add(rtid)
                shard_direct_ids.add(rtid)
                covered_ids.add(rtid)
                continue
            m_sc = _SETUP_CLASS_RE.match(rtid)
            if m_sc:
                setup_candidates.append(("class", m_sc.group(1).strip(), rst, rtid))
                continue
            m_sm = _SETUP_MODULE_RE.match(rtid)
            if m_sm:
                setup_candidates.append(("module", m_sm.group(1).strip(), rst, rtid))
                continue
            m_td = _TEARDOWN_FIXTURE_RE.match(rtid)
            if m_td:
                target = m_td.group(1).strip()
                if any(x in allowed_set for x in class_to_ids.get(target, ())) or any(
                    x in allowed_set for x in module_to_ids.get(target, ())
                ):
                    # tearDown* 异常属于合法清理记录，但绝不顶替未执行的测试方法
                    continue
            unexpected_in_shard.append(rtid)

        for kind, target, rst, rtid in setup_candidates:
            src_map = class_to_ids if kind == "class" else module_to_ids
            scope_ids = [x for x in src_map.get(target, ()) if x in allowed_set]
            # 仅阻止测试体运行的 setup 异常（error/skipped/failed）且该类/模块内零方法已执行时允许补足覆盖
            if scope_ids and rst in ("error", "skipped", "failed") and not (shard_direct_ids.intersection(scope_ids)):
                covered_ids.update(scope_ids)
            else:
                unexpected_in_shard.append(rtid)

        if unexpected_in_shard:
            sample = ", ".join(unexpected_in_shard[:5])
            errors.append(f"分片 #{idx} 包含未预期或越界执行记录（共 {len(unexpected_in_shard)} 项，示例：{sample}）")

    if matched_dups:
        sample = ", ".join(sorted(matched_dups)[:5])
        errors.append(f"分片间存在重复匹配用例（共 {len(matched_dups)} 项，示例：{sample}）")
    if direct_dups:
        sample = ", ".join(sorted(direct_dups)[:5])
        errors.append(f"分片间存在重复执行用例（共 {len(direct_dups)} 项，示例：{sample}）")

    unmatched = sorted(expected_set - matched_seen)
    extra_matched = sorted(matched_seen - expected_set)
    enforce_full = (not failfast) or (not any_shard_failed)
    if enforce_full and unmatched:
        errors.append(f"分片发现集合漏掉 {len(unmatched)} 项用例（示例：{', '.join(unmatched[:5])}）")
    if extra_matched:
        errors.append(f"分片发现集合多出 {len(extra_matched)} 项未预期用例（示例：{', '.join(extra_matched[:5])}）")

    if enforce_full:
        uncovered = sorted(expected_set - covered_ids)
        if uncovered:
            errors.append(f"执行结果集合漏跑 {len(uncovered)} 项用例（示例：{', '.join(uncovered[:5])}）")

    return (len(errors) == 0), errors


def _parse_proc_stat_state_and_pgrp(stat_text: str) -> tuple[str, int] | None:
    """解析 Linux /proc/<pid>/stat（兼容含空格与括号的 comm），返回 (state, pgrp)。"""
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return None
    fields = stat_text[rparen + 1 :].strip().split()
    if len(fields) < 3:
        return None
    try:
        return fields[0], int(fields[2])
    except ValueError:
        return None


def _is_pid_running(pid: int) -> bool:
    """检查单个 PID 是否处于非僵尸运行态（复用 labmon.worker.osutil 跨平台唯一实现）。"""
    return bool(_osutil.is_pid_alive(pid, treat_zombie_dead=True))


def _pgid_state(pgid: int) -> str:
    """三态查询 POSIX 进程组状态：'gone'（已消失或仅剩 Z/X 终态）、'alive'（仍有活跃成员）、'unknown'（无法确认）。"""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "unknown"
    except OSError:
        return "unknown"

    if os.path.isdir("/proc"):
        unreadable = False
        try:
            entries = list(os.scandir("/proc"))
        except OSError:
            return "unknown"
        for entry in entries:
            if not entry.name.isdigit():
                continue
            try:
                raw = Path(entry.path, "stat").read_text(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue
            except OSError:
                unreadable = True
                continue
            parsed = _parse_proc_stat_state_and_pgrp(raw)
            if parsed is not None and parsed[1] == pgid and not _osutil.is_dead_proc_stat(parsed[0]):
                return "alive"
        return "unknown" if unreadable else "gone"

    try:
        r = subprocess.run(
            ["ps", "-o", "stat=", "-g", str(pgid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    out_lines = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    if out_lines:
        for st in out_lines:
            if not _osutil.is_dead_proc_stat(st):
                return "alive"
        return "gone"
    if r.returncode != 0:
        # macOS/BSD ps 对已无成员的进程组通常回 1 且无 stderr；若有 stderr 说明查询异常
        if (r.stderr or "").strip():
            return "unknown"
        try:
            os.killpg(pgid, 0)
            return "unknown"
        except ProcessLookupError:
            return "gone"
        except OSError:
            return "unknown"
    return "gone"


def _wait_pgid_gone(proc: subprocess.Popen[Any], pgid: int, timeout_s: float) -> str:
    """在截止时间内等待主进程回收且整个进程组清空，返回最终状态（'gone' / 'alive' / 'unknown'）。"""
    deadline = time.monotonic() + max(0.0, timeout_s)
    ev = threading.Event()
    state = "alive"
    while True:
        if proc.poll() is None:
            rem = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=min(0.05, rem))
            except subprocess.TimeoutExpired:
                pass
        state = _pgid_state(pgid)
        if proc.poll() is not None and state == "gone":
            return "gone"
        rem = deadline - time.monotonic()
        if rem <= 0:
            return state if proc.poll() is not None else "alive"
        ev.wait(min(0.02, rem))


class _WinJobGuard:
    """线程安全的 WinJob 一次性终止/关闭守卫，缓存首次终止错误并防双关误报。"""

    def __init__(self, job: Any) -> None:
        self._job = job
        self._lock = threading.Lock()
        self._closed = False
        self._terminated = False
        self._term_error: str | None = None

    def terminate(self, exit_code: int = 1) -> str | None:
        with self._lock:
            if self._terminated:
                return self._term_error
            if self._closed or self._job is None:
                return None
            self._terminated = True
            self._closed = True
            try:
                ok = bool(self._job.terminate(exit_code=exit_code))
            except Exception as exc:
                self._term_error = f"WinJob.terminate 异常：{exc}"
            else:
                if not ok:
                    self._term_error = "WinJob.terminate 返回 False"
            return self._term_error

    def close(self) -> None:
        with self._lock:
            if self._closed or self._job is None:
                return
            self._closed = True
            try:
                self._job.close()
            except Exception:
                pass


def _claim_sigterm(procs_lock: threading.Lock | None, entry: dict[str, Any]) -> bool:
    """原子认领单个分片的首次优雅 SIGTERM 发送权，确保全生命周期最多发送一次。"""
    if procs_lock is not None:
        with procs_lock:
            if entry["sigterm_sent"]:
                return False
            entry["sigterm_sent"] = True
            return True
    if entry["sigterm_sent"]:
        return False
    entry["sigterm_sent"] = True
    return True


def _terminate_process_group(
    proc: subprocess.Popen[Any],
    *,
    grace_s: float = 0.5,
    win_job: _WinJobGuard | None = None,
    graceful_main_first: bool = False,
    skip_initial_sigterm: bool = False,
) -> str | None:
    """彻底终止子进程及其进程组/Windows Job 树；清理彻底返回 None，残留或不可确认返回错误消息。"""
    if os.name == "posix":
        pgid = proc.pid
        if proc.poll() is not None and _pgid_state(pgid) == "gone":
            return None
        if not skip_initial_sigterm:
            if graceful_main_first and proc.poll() is None:
                try:
                    os.kill(proc.pid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    pass
            else:
                try:
                    os.killpg(pgid, signal.SIGTERM)
                except (ProcessLookupError, OSError):
                    pass
        if _wait_pgid_gone(proc, pgid, grace_s) == "gone":
            return None
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, OSError):
            pass
        final_state = _wait_pgid_gone(proc, pgid, 0.5)
        if final_state != "gone":
            return f"POSIX 进程组 {pgid} 在 SIGKILL 后仍未确认清空（state={final_state}）"
        return None

    # Windows / 非 POSIX：优先经线程安全守卫调 osutil.WinJob.terminate() 原子清理整棵子进程树
    job_err: str | None = None
    if win_job is not None:
        job_err = win_job.terminate(exit_code=1)
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except Exception:
                pass
    if job_err is not None:
        return job_err
    if proc.poll() is None:
        return f"子进程 {proc.pid} 清理后仍未退出"
    return None


def _build_shard_env(
    *,
    state_dir: Path,
    hosts_file: Path,
    tmp_dir: Path,
    disable_resources: Sequence[str],
) -> dict[str, str]:
    env = _make_isolated_env(
        os.environ, state_dir=state_dir, hosts_path=hosts_file, disable_resources=disable_resources,
    )
    env[SHARD_ISOLATED_ENV] = "1"
    env["TMPDIR"] = str(tmp_dir)
    env["TEMP"] = str(tmp_dir)
    env["TMP"] = str(tmp_dir)
    return env


class _ShardCancelled(Exception):
    """分片收到父进程 SIGTERM 时抛出的受控异常（继承 Exception 以确保 unittest 执行 tearDown/addCleanup）。"""


def _run_worker_manifest(manifest_path: Path, report_path: Path) -> int:
    """分片子进程入口：按父进程下发的 manifest 独立隔离运行指定用例并写出 JSON 报告。"""
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    shard_index = int(manifest["shard_index"])
    targets = list(manifest.get("targets") or ())
    size = str(manifest.get("size", "all"))
    include_unclassified = bool(manifest.get("include_unclassified", False))
    disable_resources = list(manifest.get("disable_resources") or ())
    allowed_ids = [str(x) for x in (manifest.get("allowed_ids") or ())]
    failfast = bool(manifest.get("failfast", False))
    verbosity = int(manifest.get("verbosity", 1))
    is_all, sizes = parse_size_spec(size)

    in_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = None
    active_result: list[TimedTestResult] = []
    cancelled_by_sigterm = [False]
    if in_main and hasattr(signal, "SIGTERM"):
        def _on_worker_sigterm(_signum: int, _frame: Any) -> None:
            # 首次触发后立刻忽略后续 SIGTERM，防止重入打断 unittest tearDown/addCleanup
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            cancelled_by_sigterm[0] = True
            if active_result:
                active_result[0].stop()
            raise _ShardCancelled("shard cancelled by SIGTERM")
        prev_sigterm = signal.signal(signal.SIGTERM, _on_worker_sigterm)

    try:
        with isolated_test_env(disable_resources=disable_resources, respect_shard_env=True):
            full_suite = discover_tests(targets)
            filtered, filtered_out = filter_suite(
                full_suite,
                is_all=is_all,
                sizes=sizes,
                include_unclassified=include_unclassified,
            )
            case_by_id: dict[str, unittest.TestCase] = {}
            for case in _iter_cases(filtered):
                tid = _safe_test_id(case)
                if tid not in case_by_id:
                    case_by_id[tid] = case

            shard_suite = _TimedSuite()
            matched_ids: list[str] = []
            missing_ids: list[str] = []
            for tid in allowed_ids:
                case = case_by_id.get(tid)
                if case is None:
                    missing_ids.append(tid)
                else:
                    shard_suite.addTest(case)
                    matched_ids.append(tid)

            discovered_total = len(case_by_id) + filtered_out
            # 只让执行套件持有用例，便于 unittest 逐例释放。
            del full_suite, filtered, case_by_id
            case = None
            class_sizes = _collect_class_sizes(shard_suite)
            t0 = time.monotonic()

            def _make_result(s: Any, d: bool, v: int) -> TimedTestResult:
                res = TimedTestResult(s, d, v, class_sizes=class_sizes)
                active_result.append(res)
                return res

            runner = unittest.TextTestRunner(
                stream=sys.stderr,
                verbosity=verbosity,
                failfast=failfast,
                buffer=manifest.get("buffer", True),
                resultclass=_make_result,
            )
            result = runner.run(shard_suite)
            elapsed = time.monotonic() - t0
    except _ShardCancelled:
        return 128 + signal.SIGTERM
    finally:
        if in_main and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
    if cancelled_by_sigterm[0]:
        return 128 + signal.SIGTERM

    assert isinstance(result, TimedTestResult)
    rep = build_report(
        result.records,
        duration_s=elapsed,
        slowest_n=0,
        size_spec=size,
        filtered_out=filtered_out,
        result=result,
        selected_ids=matched_ids,
        selected_total=len(matched_ids),
        discovered_total=discovered_total,
    )
    rep["shard_index"] = shard_index
    rep["expected_ids"] = allowed_ids
    rep["matched_ids"] = matched_ids
    rep["missing_ids"] = missing_ids
    if missing_ids:
        rep["ok"] = False
    _write_utf8_lf(report_path, json.dumps(rep, ensure_ascii=False, indent=2) + "\n")
    return 0 if rep["ok"] else 1


def _make_shard_result(
    shard_index: int,
    allowed_ids: Sequence[str],
    *,
    returncode: int | None = None,
    timed_out: bool = False,
    cancelled: bool = False,
    duration_s: float = 0.0,
    report: dict[str, Any] | None = None,
    output: str = "",
    cleanup_error: str | None = None,
    spawn_error: str | None = None,
    io_error: str | None = None,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "index": shard_index,
        "allowed_ids": list(allowed_ids),
        "returncode": returncode,
        "timed_out": timed_out,
        "cancelled": cancelled,
        "duration_s": round(duration_s, 4),
        "report": report,
        "output": output,
    }
    if cleanup_error:
        res["cleanup_error"] = cleanup_error
    if spawn_error:
        res["spawn_error"] = spawn_error
    if io_error:
        res["io_error"] = io_error
    return res


def _spawn_shard_process(
    cmd: list[str],
    log_fh: Any,
    popen_kwargs: dict[str, Any],
    *,
    stderr: Any = subprocess.STDOUT,
) -> tuple[subprocess.Popen[Any], _WinJobGuard | None]:
    """启动分片子进程并在 Windows 下强制绑定 WinJob（创建或绑定失败立即终止并报错）。"""
    raw_job = _osutil.WinJob() if _osutil.is_windows() else None
    try:
        proc = subprocess.Popen(cmd, stdout=log_fh, stderr=stderr, **popen_kwargs)
    except BaseException:
        if raw_job is not None:
            raw_job.close()
        raise
    if raw_job is not None:
        if not raw_job.assign(proc_handle=getattr(proc, "_handle", None), pid=proc.pid):
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
            raw_job.close()
            raise OSError(f"WinJob.assign 绑定分片子进程 {proc.pid} 失败")
        return proc, _WinJobGuard(raw_job)
    return proc, None


def run_captured_tree(
    cmd: list[str], *, timeout: float, input: str | None = None, **kwargs: Any,
) -> subprocess.CompletedProcess[str]:
    """捕获工具输出。启动器异常退出时，仍按原进程组或 Windows Job 回收后代。"""
    if os.name == "posix":
        kwargs["start_new_session"] = True
    if input is not None:
        kwargs["stdin"] = subprocess.PIPE
    proc, job = _spawn_shard_process(cmd, subprocess.PIPE, kwargs, stderr=subprocess.PIPE)
    with proc:
        try:
            stdout, stderr = proc.communicate(input=input, timeout=timeout)
        finally:
            # 取消、超时或启动器已先退出都要检查整组。Popen 上下文负责关管道并 wait。
            error = _terminate_process_group(proc, win_job=job, grace_s=0, skip_initial_sigterm=True)
            if error:
                raise subprocess.SubprocessError(error)
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _run_shard_subprocess(
    *,
    shard_index: int,
    shard_dir: Path,
    manifest: dict[str, Any],
    disable_resources: Sequence[str],
    worker_timeout: float,
    cancel_event: threading.Event | None = None,
    procs_lock: threading.Lock | None = None,
    active_procs: dict[int, dict[str, Any]] | None = None,
    cancelled_shards: set[int] | None = None,
) -> dict[str, Any]:
    """在独立临时目录与独立进程组/WinJob 中执行单个分片并回收结果（保留调用者 cwd）。"""
    allowed_ids = list(manifest["allowed_ids"])
    if cancel_event is not None and cancel_event.is_set():
        if procs_lock is not None and cancelled_shards is not None:
            with procs_lock:
                cancelled_shards.add(shard_index)
        return _make_shard_result(shard_index, allowed_ids, cancelled=True)

    t0 = time.monotonic()
    timed_out = False
    returncode: int | None = None
    cleanup_error: str | None = None
    report_path = shard_dir / "report.json"
    log_path = shard_dir / "output.log"
    win_job: _WinJobGuard | None = None
    try:
        state_dir, tmp_dir, hosts_file, manifest_path = (
            shard_dir / "state", shard_dir / "tmp", shard_dir / "hosts.toml", shard_dir / "manifest.json",
        )
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        hosts_file.write_text("", encoding="utf-8")
        _write_utf8_lf(manifest_path, json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")

        env = _build_shard_env(state_dir=state_dir, hosts_file=hosts_file, tmp_dir=tmp_dir, disable_resources=disable_resources)
        env["LABMON_TEST_BUNDLE_DIR"] = str(shard_dir.parent / "bundles")
        cmd = [sys.executable, str(Path(__file__).resolve()), "--_worker-manifest", str(manifest_path), "--_worker-report", str(report_path)]
        popen_kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True

        with acquire_cpu_slot(worker=True, cancel_event=cancel_event), open(log_path, "wb") as log_fh:
            popen_kwargs["env"] = child_slot_env(env)
            if procs_lock is not None and active_procs is not None:
                with procs_lock:
                    if cancel_event is not None and cancel_event.is_set():
                        if cancelled_shards is not None:
                            cancelled_shards.add(shard_index)
                        return _make_shard_result(shard_index, allowed_ids, cancelled=True)
                    proc, win_job = _spawn_shard_process(cmd, log_fh, popen_kwargs)
                    proc_entry: dict[str, Any] = {"proc": proc, "win_job": win_job, "sigterm_sent": False}
                    active_procs[shard_index] = proc_entry
            else:
                if cancel_event is not None and cancel_event.is_set():
                    return _make_shard_result(shard_index, allowed_ids, cancelled=True)
                proc, win_job = _spawn_shard_process(cmd, log_fh, popen_kwargs)
                proc_entry = {"proc": proc, "win_job": win_job, "sigterm_sent": False}

            try:
                returncode = proc.wait(timeout=worker_timeout if worker_timeout > 0 else None)
            except subprocess.TimeoutExpired:
                timed_out = True
                claimed = _claim_sigterm(procs_lock, proc_entry)
                cleanup_error = _terminate_process_group(
                    proc, win_job=win_job, graceful_main_first=True, skip_initial_sigterm=not claimed,
                )
                returncode = proc.poll()
            finally:
                if procs_lock is not None and active_procs is not None:
                    with procs_lock:
                        active_procs.pop(shard_index, None)
                        already_sigtermed = bool(proc_entry["sigterm_sent"])
                else:
                    already_sigtermed = bool(proc_entry["sigterm_sent"])
                err2 = _terminate_process_group(proc, win_job=win_job, skip_initial_sigterm=already_sigtermed)
                if cleanup_error is None and err2 is not None:
                    cleanup_error = err2
                if win_job is not None:
                    win_job.close()
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        if win_job is not None:
            win_job.close()
        return _make_shard_result(shard_index, allowed_ids, duration_s=time.monotonic() - t0, spawn_error=str(exc))
    elapsed = time.monotonic() - t0

    report: dict[str, Any] | None = None
    if report_path.is_file():
        try:
            loaded = json.loads(report_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                report = loaded
        except (OSError, ValueError):
            report = None
    log_text = ""
    io_error: str | None = None
    try:
        log_text = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        io_error = f"读取分片输出日志失败：{exc}"

    was_targeted = False
    if procs_lock is not None and cancelled_shards is not None:
        with procs_lock:
            was_targeted = shard_index in cancelled_shards
    was_cancelled = bool(
        was_targeted
        and not timed_out
        and (report is None or (isinstance(returncode, int) and returncode < 0))
    )
    return _make_shard_result(
        shard_index, allowed_ids, returncode=returncode, timed_out=timed_out, cancelled=was_cancelled,
        duration_s=elapsed, report=report, output=log_text, cleanup_error=cleanup_error, io_error=io_error,
    )


def _aggregate_parallel_report(
    *,
    shard_results: Sequence[dict[str, Any]],
    duration_s: float,
    slowest_n: int,
    size_spec: str,
    filtered_out: int,
    selected_ids: Sequence[str],
    discovered_total: int,
    workers: int,
    conservation_ok: bool,
    shard_errors: Sequence[str],
) -> dict[str, Any]:
    """汇总各分片记录并复用唯一 build_report() 生成最终报告，叠加 parallel 审计信息。"""
    all_records: list[dict[str, Any]] = []
    subtest_failures = subtest_errors = 0
    fixtures = []
    shards_meta: list[dict[str, Any]] = []
    shards_ok = 0

    for sh in shard_results:
        rep = sh.get("report")
        sh_ok = bool(
            not sh.get("timed_out")
            and not sh.get("cancelled")
            and not sh.get("cleanup_error")
            and not sh.get("spawn_error")
            and not sh.get("io_error")
            and sh.get("returncode") == 0
            and isinstance(rep, dict)
            and rep.get("ok") is True
        )
        if sh_ok:
            shards_ok += 1
        shards_meta.append({
            "index": int(sh["index"]),
            "ok": sh_ok,
            "returncode": sh.get("returncode"),
            "timed_out": bool(sh.get("timed_out")),
            "cancelled": bool(sh.get("cancelled")),
            "selected": len(sh.get("allowed_ids") or ()),
            "duration_s": float(sh.get("duration_s", 0.0)),
        })
        if isinstance(rep, dict):
            rows = rep.get("fixture_timings", [])
            fixtures.extend(dict(r, worker=sh["index"]) for r in rows)
            accounted = sum(r["duration_s"] for r in rows) + sum(r.get("duration_s", 0) for r in rep.get("tests", []))
            shards_meta[-1]["unattributed_s"] = round(max(0, shards_meta[-1]["duration_s"] - accounted), 4)
            subtest_failures += int(rep.get("subtest_failures", 0))
            subtest_errors += int(rep.get("subtest_errors", 0))
            all_records.extend(dict(rec, worker=sh["index"]) for rec in (rep.get("tests") or ()) if isinstance(rec, dict))

    parallel_meta: dict[str, Any] = {
        "workers": int(workers),
        "shards_total": len(shard_results),
        "shards_ok": shards_ok,
        "conservation_ok": bool(conservation_ok),
        "shard_errors": list(shard_errors),
        "shards": shards_meta,
    }
    report = build_report(
        all_records,
        duration_s=duration_s,
        slowest_n=slowest_n,
        size_spec=size_spec,
        filtered_out=filtered_out,
        ok=True,
        subtest_failures=subtest_failures,
        subtest_errors=subtest_errors,
        parallel=parallel_meta,
        selected_ids=selected_ids,
        selected_total=len(selected_ids),
        discovered_total=discovered_total,
    )
    report["fixture_timings"] = fixtures
    report["ok"] = bool(
        conservation_ok
        and shards_ok == len(shard_results)
        and report["failed"] == 0
        and report["errors"] == 0
        and not shard_errors
    )
    return report


def _cancel_active_shards(
    cancel_event: threading.Event,
    procs_lock: threading.Lock,
    active_procs: dict[int, dict[str, Any]],
    cancelled_shards: set[int],
) -> None:
    """父进程中断或 failfast 时阻止启动新分片，共享 sigterm_sent 状态仅发一次优雅 SIGTERM 后再升级强杀。"""
    cancel_event.set()
    with procs_lock:
        items = list(active_procs.items())
    signaled: list[tuple[int, subprocess.Popen[Any], _WinJobGuard | None]] = []
    if os.name == "posix":
        for idx, entry in items:
            p, wj = entry["proc"], entry["win_job"]
            if p.poll() is not None:
                continue
            if not _claim_sigterm(procs_lock, entry):
                continue
            try:
                os.kill(p.pid, signal.SIGTERM)
            except (ProcessLookupError, OSError):
                continue
            with procs_lock:
                cancelled_shards.add(idx)
            signaled.append((idx, p, wj))
        for _idx, p, wj in signaled:
            _terminate_process_group(p, grace_s=0.5, win_job=wj, skip_initial_sigterm=True)
        return
    for idx, entry in items:
        p, wj = entry["proc"], entry["win_job"]
        if p.poll() is not None:
            continue
        cancel_ok = False
        if wj is not None:
            cancel_ok = wj.terminate(exit_code=1) is None
        else:
            try:
                p.terminate()
                cancel_ok = True
            except OSError:
                cancel_ok = False
        if cancel_ok:
            with procs_lock:
                cancelled_shards.add(idx)
        _terminate_process_group(p, grace_s=0.5, win_job=wj)


def _is_shard_failed(sh: dict[str, Any]) -> bool:
    """判定单个分片是否出现失败、错误、超时、启动/清理/IO 异常或异常退出（被主动取消的不算首因失败）。"""
    if sh.get("cancelled"):
        return False
    rep = sh.get("report")
    return bool(
        sh.get("timed_out")
        or sh.get("spawn_error")
        or sh.get("cleanup_error")
        or sh.get("io_error")
        or sh.get("returncode") != 0
        or not isinstance(rep, dict)
        or rep.get("ok") is not True
    )


def _execute_parallel_shards(
    shards: Sequence[list[str]],
    *,
    manifest_targets: list[str],
    size: str,
    include_unclassified: bool,
    denied: Sequence[str],
    failfast: bool,
    buffer: bool = True,
    verbosity: int,
    worker_timeout: float,
) -> list[dict[str, Any]]:
    """在独立临时协调目录中并发运行全部分片，支持 failfast 立即取消与无锁 SIGINT/SIGTERM 清理。"""
    cancel_event = threading.Event()
    procs_lock = threading.Lock()
    active_procs: dict[int, dict[str, Any]] = {}
    cancelled_shards: set[int] = set()
    in_main = threading.current_thread() is threading.main_thread()
    prev_sigterm = None
    if in_main and hasattr(signal, "SIGTERM"):
        def _on_sigterm(_signum: int, _frame: Any) -> None:
            # 信号处理器严禁获取任何锁（包括 Event 内部锁），直接抛 SystemExit 交由外层清理路径处理
            raise SystemExit(128 + signal.SIGTERM)
        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        # macOS 的默认临时目录很深，分片再嵌套临时目录会超出 Unix 套接字路径上限。
        base = "/tmp" if sys.platform == "darwin" else None
        with tempfile.TemporaryDirectory(prefix="labmon-test-parallel-", dir=base) as coord_tmp:
            coord_root = Path(coord_tmp)
            pool = ThreadPoolExecutor(max_workers=len(shards))
            cancel_on_shutdown = False
            try:
                fut_to_meta: dict[Any, tuple[int, list[str]]] = {}
                for idx, allowed in enumerate(shards):
                    manifest = {
                        "shard_index": idx,
                        "targets": manifest_targets,
                        "size": size,
                        "include_unclassified": include_unclassified,
                        "disable_resources": list(denied),
                        "allowed_ids": allowed,
                        "failfast": failfast,
                        "buffer": buffer,
                        "verbosity": verbosity,
                    }
                    fut = pool.submit(
                        _run_shard_subprocess,
                        shard_index=idx,
                        shard_dir=coord_root / f"shard-{idx}",
                        manifest=manifest,
                        disable_resources=denied,
                        worker_timeout=worker_timeout,
                        cancel_event=cancel_event,
                        procs_lock=procs_lock,
                        active_procs=active_procs,
                        cancelled_shards=cancelled_shards,
                    )
                    fut_to_meta[fut] = (idx, allowed)

                collected: dict[int, dict[str, Any]] = {}
                for fut in as_completed(fut_to_meta):
                    idx, allowed = fut_to_meta[fut]
                    if fut.cancelled():
                        with procs_lock:
                            cancelled_shards.add(idx)
                        collected[idx] = _make_shard_result(idx, allowed, cancelled=True)
                        continue
                    try:
                        res = fut.result()
                    except Exception as exc:
                        res = _make_shard_result(idx, allowed, spawn_error=str(exc))
                    collected[idx] = res
                    if failfast and not cancel_event.is_set() and _is_shard_failed(res):
                        cancel_on_shutdown = True
                        _cancel_active_shards(cancel_event, procs_lock, active_procs, cancelled_shards)
                        for pending_fut in fut_to_meta:
                            if pending_fut is not fut:
                                pending_fut.cancel()
                return [collected[i] for i in sorted(collected)]
            except BaseException:
                cancel_on_shutdown = True
                if in_main and prev_sigterm is not None:
                    signal.signal(signal.SIGTERM, signal.SIG_IGN)
                _cancel_active_shards(cancel_event, procs_lock, active_procs, cancelled_shards)
                raise
            finally:
                pool.shutdown(wait=True, cancel_futures=cancel_on_shutdown)
    finally:
        if in_main and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)


def _compact_shard_output(output: str) -> str:
    """去掉进度和重复回显，超长时先舍弃捕获日志；分片崩溃时保留原始诊断首尾。"""
    header = re.search(r"(?m)^(?:FAIL|ERROR|UNEXPECTED SUCCESS): ", output)
    if header:
        output = output[header.start():]
        summary = re.search(r"(?m)^-{70}\nRan \d+ tests? in .*\n\s*FAILED.*$", output)
        if summary:
            output = output[:summary.end()]

    def fits(text: str) -> bool:
        return len(text) <= 16000 and text.count("\n") < 120

    if fits(output):
        return output

    if header:
        captures = re.compile(r"(?ms)^(?:Stdout|Stderr):\n.*?(?=^={70}\n|^-{70}\nRan )")
        output = captures.sub(lambda m: m[0] if len(m[0]) <= 1000 and m[0].count("\n") <= 10 else "", output)
        if not fits(output):
            output = captures.sub("", output)
    lines = output.splitlines()
    if len(lines) > 119:
        output = "\n".join([*lines[:59], "…", *lines[-59:]])
    if len(output) > 16000:
        output = output[:8000] + "…" + output[-8000:]
    return output.rstrip() + "\n（分片输出已截断，用 -j 1 --no-buffer 复跑查看完整输出）\n"


def _run_parallel_tests(
    targets: Sequence[str],
    *,
    size: str,
    is_all: bool,
    sizes: frozenset[str],
    include_unclassified: bool,
    slowest: int,
    denied: Sequence[str],
    verbosity: int,
    failfast: bool,
    buffer: bool,
    workers: int,
    timings_path: str | Path | None,
    worker_timeout: float,
    ci_suite, ci_shard_index, ci_shard_count, passed_ratchets,
    out: Any,
) -> tuple[int, dict[str, Any]]:
    """父进程多进程分片协调器：发现 -> 稳定分片 -> 并发独立隔离执行 -> 严格守恒校验。"""
    t0 = time.monotonic()
    manifest_targets = _normalize_targets_for_manifest(targets)
    with isolated_test_env(disable_resources=denied):
        full_suite = discover_tests(manifest_targets)
        all_cases = list(_iter_cases(full_suite))
        discovered_total = len(all_cases)
        timings = load_timings(DEFAULT_TIMINGS if timings_path is None else timings_path)
        if ci_suite:
            version = f"{sys.version_info.major}.{sys.version_info.minor}"
            plan, metadata = ci_plan(all_cases, version, timings, workers)
            if ci_shard_count != len(plan[ci_suite]) or not 0 <= ci_shard_index < ci_shard_count:
                raise ValueError("矩阵片号或分片数与计划不符")
            shards = plan[ci_suite][ci_shard_index]
            if not shards:
                raise ValueError("矩阵分片为空")
            metadata.update(suite=ci_suite, shard_index=ci_shard_index, shard_count=ci_shard_count)
            out.write(f"plan_digest={metadata['plan_digest']} discovered_ids_digest={metadata['discovered_ids_digest']}\n")
            own_ids = {tid for slot in shards for tid in slot}
            cases = [c for c in all_cases if c.id() in own_ids]
        else:
            if passed_ratchets:
                full_suite = _exclude_passed(full_suite, passed_ratchets)
            filtered, _ = filter_suite(full_suite, is_all=is_all, sizes=sizes, include_unclassified=include_unclassified)
            cases = list(_iter_cases(filtered))
            shards = partition_cases(cases, workers, timings=timings)
            metadata = dict(plan_digest=_digest(shards), discovered_ids_digest=_digest(sorted(c.id() for c in all_cases)))
        selected_ids = [_safe_test_id(case) for case in cases]
        filtered_out = discovered_total - len(selected_ids)
        class_to_ids, module_to_ids = _collect_scope_maps(cases)

    shard_results = (
        _execute_parallel_shards(
            shards,
            manifest_targets=manifest_targets,
            size=size,
            include_unclassified=include_unclassified,
            denied=denied,
            failfast=failfast,
            buffer=buffer,
            verbosity=verbosity,
            worker_timeout=worker_timeout,
        )
        if shards
        else []
    )

    elapsed = time.monotonic() - t0
    conservation_ok, shard_errors = verify_shard_conservation(
        selected_ids,
        class_to_ids,
        module_to_ids,
        shard_results,
        failfast=failfast,
    )
    report = _aggregate_parallel_report(
        shard_results=shard_results,
        duration_s=elapsed,
        slowest_n=max(0, slowest),
        size_spec=size,
        filtered_out=filtered_out,
        selected_ids=selected_ids,
        discovered_total=discovered_total,
        workers=workers,
        conservation_ok=conservation_ok,
        shard_errors=shard_errors,
    )

    report.update(metadata)
    for sh in shard_results:
        failed = _is_shard_failed(sh)
        if failed or verbosity >= 2 or not buffer:
            if sh.get("output"):
                out.write(f"\n--- shard #{sh['index']} (rc={sh['returncode']}, {sh['duration_s']:.2f}s) ---\n")
                output = _compact_shard_output(sh["output"]) if failed and buffer else sh["output"]
                out.write(output)
                if not output.endswith("\n"):
                    out.write("\n")
    if verbosity >= 1 or not report["ok"]:
        status_word = "OK" if report["ok"] else "FAILED"
        out.write(
            f"\n[parallel] {status_word}: {report['total']} records "
            f"(selected={report['selected_total']}, passed={report['passed']}, "
            f"skipped={report['skipped']}, failed={report['failed']}, errors={report['errors']}) "
            f"across {len(shard_results)} shards in {elapsed:.2f}s\n"
        )
    for err in shard_errors:
        out.write(f"[parallel-error] {err}\n")
    out.flush()
    return (0 if report["ok"] else 1), report


def _write_utf8_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def _worker_count(value: str) -> int:
    if value == "auto":
        override = os.environ.get("LABMON_TEST_WORKERS", "")
        if override.isdecimal() and int(override) > 0:
            return int(override)
        cpu = os.cpu_count() or 1
        return min(4, cpu) if os.environ.get("CI") else min(6, max(1, cpu - 2))
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("--workers 必须为正整数或 auto")
    return int(value)


def _add_output_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-buffer", dest="buffer", action="store_false", help="显示用例原始输出，分片结束后完整打印日志")
    parser.add_argument("--slowest", type=int, default=DEFAULT_SLOWEST, help="打印最慢的 N 项用例（默认 %(default)s，传 0 关闭）")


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
    _add_output_options(parser)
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
    parser.add_argument(
        "-j",
        "--workers",
        metavar="N|auto",
        type=_worker_count,
        help="分片进程数或 auto（本机最多 6，CI 最多 4，可用 LABMON_TEST_WORKERS 覆盖）。默认全套 auto、指定目标 1，串行复现用 -j 1",
    )
    parser.add_argument(
        "--timings",
        default="",
        help="可选：前次 --report JSON 或耗时映射路径，用于 LPT 负载均衡分片",
    )
    parser.add_argument(
        "--worker-timeout",
        type=float,
        default=0.0,
        help="可选：并行模式下单个分片的最大等待秒数（默认 0 不限制）",
    )
    parser.add_argument("--ci-suite", choices=("fast", "large", "pages"))
    parser.add_argument("--ci-shard-index", type=int, default=0)
    parser.add_argument("--ci-shard-count", type=int, default=1)
    parser.add_argument("--_passed-ratchets", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-manifest", default="", help=argparse.SUPPRESS)
    parser.add_argument("--_worker-report", default="", help=argparse.SUPPRESS)
    return parser


def run_tests(
    targets: Sequence[str] = (),
    *,
    size: str = "all",
    include_unclassified: bool = False,
    slowest: int = DEFAULT_SLOWEST,
    buffer: bool = True,
    report_path: str | Path | None = None,
    summary_md_path: str | Path | None = None,
    disable_resources: Sequence[str] = (),
    verbosity: int = 1,
    failfast: bool = False,
    workers: int = 1,
    timings_path: str | Path | None = None,
    worker_timeout: float = 0.0,
    ci_suite: str | None = None,
    ci_shard_index: int = 0,
    ci_shard_count: int = 1,
    passed_ratchets: str | None = None,
    stream: Any = None,
) -> tuple[int, dict[str, Any]]:
    """编程式运行测试并返回 (exit_code, report_dict)。"""
    if int(workers) <= 0:
        raise ValueError(f"--workers 必须为正整数：{workers!r}")
    is_all, sizes = parse_size_spec(size)
    out = sys.stderr if stream is None else stream
    denied: list[str] = []
    for item in disable_resources:
        denied.extend(tok.strip() for tok in str(item).split(",") if tok.strip())

    if ci_suite and (targets or passed_ratchets):
        raise ValueError("CI 必须从全集发现")
    if not ci_suite and (ci_shard_index or ci_shard_count != 1):
        raise ValueError("分片参数要求 --ci-suite")
    if int(workers) > 1 or ci_suite:
        rc, report = _run_parallel_tests(
            targets,
            size=size,
            is_all=is_all,
            sizes=sizes,
            include_unclassified=include_unclassified,
            slowest=slowest,
            denied=denied,
            verbosity=verbosity,
            failfast=failfast,
            buffer=buffer,
            workers=int(workers),
            timings_path=timings_path,
            worker_timeout=float(worker_timeout),
            ci_suite=ci_suite, ci_shard_index=ci_shard_index, ci_shard_count=ci_shard_count,
            passed_ratchets=passed_ratchets,
            out=out,
        )
    else:
        with isolated_test_env(disable_resources=denied):
            full_suite = discover_tests(targets)
            discovered_ids = sorted(c.id() for c in _iter_cases(full_suite))
            if passed_ratchets:
                full_suite = _exclude_passed(full_suite, passed_ratchets)
            filtered, _ = filter_suite(full_suite, is_all=is_all, sizes=sizes, include_unclassified=include_unclassified)
            del full_suite
            filtered_out = len(discovered_ids) - filtered.countTestCases()
            selected_ids = [_safe_test_id(case) for case in _iter_cases(filtered)]
            selected_total = len(selected_ids)
            discovered_total = selected_total + filtered_out
            class_sizes = _collect_class_sizes(filtered)
            t0 = time.monotonic()
            runner = unittest.TextTestRunner(
                stream=out,
                verbosity=verbosity,
                failfast=failfast,
                buffer=buffer,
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
        report["discovered_ids_digest"] = _digest(discovered_ids)
        rc = 0 if result.wasSuccessful() else 1

    if slowest > 0:
        text = format_slowest_text(report)
        if text:
            out.write(text)
            out.flush()
    if report_path:
        _write_utf8_lf(Path(report_path), json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if summary_md_path:
        _write_utf8_lf(Path(summary_md_path), format_summary_md(report))
    return rc, report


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


@dataclasses.dataclass(frozen=True)
class PrePrStep:
    """本地开 PR 前一键预检的单步门禁定义。"""

    key: str
    title: str
    commands: tuple[list[str], ...]
    missing_error: str | None = None


def discover_ratchet_targets(
    tests_dir: Path = TESTS_DIR,
    *,
    repo_root: Path = ROOT,
) -> list[str]:
    """动态发现全套全仓棘轮（另含架构、编码与交付产物检查），确保新增棘轮自动纳入。"""
    found: list[Path] = sorted(
        (p for p in tests_dir.glob("test_*ratchet*.py") if p.is_file()),
        key=lambda p: p.name,
    )
    for name in ("test_arch_gate.py", "test_utf8_encoding.py", "test_artifact_smoke.py"):
        guard = tests_dir / name
        if guard.is_file():
            found.append(guard)
    root_res = repo_root.resolve()
    targets: list[str] = []
    for path in found:
        try:
            targets.append(path.resolve().relative_to(root_res).as_posix())
        except ValueError:
            targets.append(str(path.resolve()))
    return targets


def _discover_local_tool_bin_dirs(base_path: str, *, home_dir: Path | None = None) -> list[str]:
    """补齐本机 ~/.local/bin 与 ~/.npm/_npx 缓存中的后备工具目录（追加至 PATH 末尾，不抢占显式命令）。"""
    home = Path.home() if home_dir is None else home_dir
    existing = {p for p in base_path.split(os.pathsep) if p}
    extras: list[str] = []

    local_bin = home / ".local" / "bin"
    if local_bin.is_dir() and str(local_bin) not in existing:
        extras.append(str(local_bin))
        existing.add(str(local_bin))

    probe_path = os.pathsep.join([base_path, *extras]) if base_path else os.pathsep.join(extras)
    missing_tools = [t for t in ("pyright", "tsc") if not shutil.which(t, path=probe_path)]
    npx_root = home / ".npm" / "_npx"
    if missing_tools and npx_root.is_dir():
        candidates: list[tuple[float, Path]] = []
        for entry in npx_root.iterdir():
            bin_dir = entry / "node_modules" / ".bin"
            if bin_dir.is_dir():
                try:
                    mtime = bin_dir.stat().st_mtime
                except OSError:
                    mtime = 0.0
                candidates.append((mtime, bin_dir))
        candidates.sort(key=lambda item: (-item[0], str(item[1])))
        for tool in list(missing_tools):
            for _mtime, bin_dir in candidates:
                exe = shutil.which(tool, path=str(bin_dir))
                if exe:
                    s_dir = str(bin_dir)
                    if s_dir not in existing:
                        extras.append(s_dir)
                        existing.add(s_dir)
                    break
    return extras


def build_pre_pr_env(
    base_env: Mapping[str, str] | None = None,
    *,
    state_dir: Path,
    hosts_path: Path,
    home_dir: Path | None = None,
) -> dict[str, str]:
    """构造 pre-pr 门禁统一离线安全隔离环境（含 LABMON_REQUIRE_TSC=1 与本机工具后备 PATH）。"""
    env = _make_isolated_env(
        os.environ if base_env is None else base_env, state_dir=state_dir, hosts_path=hosts_path,
    )
    env["LABMON_REQUIRE_TSC"] = "1"
    cur_path = env.get("PATH", "")
    extra_bins = _discover_local_tool_bin_dirs(cur_path, home_dir=home_dir)
    if extra_bins:
        env["PATH"] = os.pathsep.join([cur_path, *extra_bins] if cur_path else extra_bins)
    return env


def resolve_flake8_cmd(
    env: Mapping[str, str],
    *,
    home_dir: Path | None = None,
    python_exe: str | None = None,
    allow_py_module: bool = True,
) -> list[str] | None:
    """定位 flake8 命令（兼容 PATH 中 flake8、~/.local/bin/flake8 与 python -m flake8）。"""
    home = Path.home() if home_dir is None else home_dir
    found = shutil.which("flake8", path=env.get("PATH")) or shutil.which("flake8", path=str(home / ".local" / "bin"))
    if found:
        return [found]
    if allow_py_module and importlib.util.find_spec("flake8") is not None:
        return [python_exe or sys.executable, "-m", "flake8"]
    return None


def build_pre_pr_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tests/run.py pre-pr",
        description="本地开 PR / 推提交前一键预检门禁（对齐 CI 快检门禁并动态覆盖全套全仓棘轮，Issue #1313）",
    )
    parser.add_argument(
        "targets",
        nargs="*",
        help="可选：额外附加运行的定向测试文件、目录或点分模块/用例名（以 --size all 运行）",
    )
    _add_output_options(parser)
    parser.add_argument(
        "--ratchets-only",
        action="store_true",
        help="快速局部核验模式：跑完空白检查、全套棘轮、Ruff F、type_gate 与 py38_smoke 后跳过全量 small,medium 快测",
    )
    parser.add_argument(
        "-j",
        "--workers",
        metavar="N|auto",
        type=_worker_count,
        default="auto",
        help="快测分片进程数或 auto（默认本机最多 6，CI 最多 4，可用 LABMON_TEST_WORKERS 覆盖）",
    )
    return parser


def build_pre_pr_steps(
    *,
    env: Mapping[str, str],
    ratchets_only: bool = False,
    extra_targets: Sequence[str] = (),
    buffer: bool = True,
    slowest: int = DEFAULT_SLOWEST,
    workers: int = 1,
    python_exe: str | None = None,
    repo_root: Path = ROOT,
    tests_dir: Path | None = None,
    home_dir: Path | None = None,
    allow_py_flake8_module: bool = True,
) -> list[PrePrStep]:
    """按汇总展示顺序拼装开 PR 前的预检门禁。"""
    py = python_exe or sys.executable
    output_args = [] if buffer else ["--no-buffer"]
    t_dir = (repo_root / "tests") if tests_dir is None else tests_dir
    run_py = str((t_dir / "run.py").resolve())
    type_gate_py = str((repo_root / "tools" / "type_gate.py").resolve())
    py38_smoke_py = str((repo_root / "tools" / "py38_smoke.py").resolve())

    steps: list[PrePrStep] = [
        PrePrStep(
            key="git-diff-check",
            title="工作区与暂存区空白规范检查（git diff --check）",
            commands=(
                ["git", "diff", "--check"],
                ["git", "diff", "--cached", "--check"],
            ),
        ),
    ]

    ratchets = discover_ratchet_targets(t_dir, repo_root=repo_root)
    receipt = str(Path(env.get("LABMON_STATE", ".")) / "ratchets.json")
    if ratchets:
        steps.append(
            PrePrStep(
                key="ratchets",
                title=f"全套全仓棘轮与 UTF-8 编码守门（{len(ratchets)} 个模块）",
                commands=([py, run_py, "--size", "all", "--slowest", "0", "--report", receipt, *output_args, *ratchets],),
            )
        )
    else:
        steps.append(
            PrePrStep(
                key="ratchets",
                title="全套全仓棘轮与 UTF-8 编码守门",
                commands=(),
                missing_error=f"未在 {t_dir} 下发现任何棘轮或编码检查",
            )
        )

    flake8_prefix = resolve_flake8_cmd(
        env,
        home_dir=home_dir,
        python_exe=py,
        allow_py_module=allow_py_flake8_module,
    )
    ruff = shutil.which("ruff", path=env.get("PATH"))
    if ruff:
        steps.append(PrePrStep(key="ruff", title="Python 静态检查（Ruff F）",
                               commands=([ruff, "check", "--select", "F", "labmon", "tools"],)))
    elif flake8_prefix is not None:
        steps.append(
            PrePrStep(
                key="flake8",
                title="Python 静态检查（flake8 --select=F）",
                commands=([*flake8_prefix, "--select=F", "--max-line-length=200", "labmon", "tools"],),
            )
        )
    else:
        steps.append(
            PrePrStep(
                key="flake8",
                title="Python 静态检查（flake8 --select=F）",
                commands=(),
                missing_error="未找到 flake8 或 ruff，请安装 ruff",
            )
        )

    steps.append(
        PrePrStep(
            key="type-gate",
            title="类型门禁（pyright + checkJs）",
            commands=tuple([py, "-I", type_gate_py, mode] for mode in ("pyright", "checkjs")),
        )
    )

    py38_exe = shutil.which("python3.8", path=env.get("PATH"))
    if py38_exe:
        steps.append(
            PrePrStep(
                key="py38-smoke",
                title="Python 3.8 远端运行集真实冒烟（tools/py38_smoke.py）",
                commands=([py38_exe, "-IBS", py38_smoke_py],),
            )
        )
    else:
        steps.append(
            PrePrStep(
                key="py38-smoke",
                title="Python 3.8 远端运行集真实冒烟（tools/py38_smoke.py）",
                commands=(),
                missing_error="未找到 python3.8 可执行文件（CI worker-py38 必检，请确认 PATH 中包含 python3.8）",
            )
        )

    # Vite 会重建 web_dist，等只读门禁全部结束再串行执行。
    if (repo_root / "web" / "node_modules").is_dir():
        steps.append(PrePrStep(
            key="web-gates",
            title="前端类型、单测、构建与预构建产物一致性",
            commands=(
                ["npm", "--prefix", "web", "run", "typecheck"],
                ["npm", "--prefix", "web", "run", "test"],
                ["npm", "--prefix", "web", "run", "build"],
                ["git", "diff", "--exit-code", "--", "labmon/web_dist"],
            ),
        ))

    if not ratchets_only:
        fast_cmd = [py, run_py, "--size", "small,medium", "--slowest", str(slowest), *output_args, "--_passed-ratchets", receipt, "--workers", str(workers)]
        steps.append(
            PrePrStep(
                key="fast-tests",
                title="离线全量快测（tests/run.py --size small,medium）",
                commands=(fast_cmd,),
            )
        )

    if extra_targets:
        raw_extra = [str(x) for x in extra_targets if str(x).strip()]
        if raw_extra:
            norm_extra = _normalize_targets_for_manifest(raw_extra)
            steps.append(
                PrePrStep(
                    key="extra-targets",
                    title=f"附加定向测试模块（{', '.join(raw_extra)}）",
                    commands=([py, run_py, "--size", "all", "--slowest", str(slowest), *output_args, *norm_extra],),
                )
            )
    return steps


def _default_pre_pr_cmd_runner(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stream: Any,
) -> int:
    if stream is None:
        proc = subprocess.run(list(cmd), cwd=str(cwd), env=child_slot_env(env), check=False)
        return int(proc.returncode)
    proc = subprocess.run(
        list(cmd),
        cwd=str(cwd),
        env=child_slot_env(env),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.stdout:
        stream.write(proc.stdout)
    if proc.stderr:
        stream.write(proc.stderr)
    stream.flush()
    return int(proc.returncode)


def _write_pre_pr_summary(
    out: Any,
    *,
    ok: bool,
    total_steps: int,
    records: Sequence[tuple[int, str, bool, float, int]],
    total_elapsed: float,
) -> None:
    verdict = "PASS" if ok else "FAIL"
    headline = (
        f"全部 {total_steps} 项门禁通过"
        if ok
        else f"已执行 {len(records)}/{total_steps} 项，{sum(not row[2] for row in records)} 项失败"
    )
    out.write(f"\n[pre-pr] {verdict}: {headline}（总耗时 {total_elapsed:.2f}s）\n")
    for idx, title, passed, sec, rc in records:
        tag = "PASS" if passed else f"FAIL(rc={rc})"
        out.write(f"  [{tag}] {idx}/{total_steps} {title} — {sec:.2f}s\n")
    out.flush()


def _run_parallel_gates(
    steps: Sequence[PrePrStep], runner: Any, cwd: Path, env: Mapping[str, str], out: Any,
) -> list[tuple[int, str, bool, float, int]]:
    """只读门禁同时启动，按声明顺序输出，两个类型检查合为一个门禁。"""

    def execute(cmd: list[str]) -> tuple[int, float, str]:
        log = io.StringIO()
        start = time.monotonic()
        try:
            rc = int(runner(cmd, cwd=cwd, env=env, stream=log))
        except OSError as exc:
            log.write(f"无法执行 {cmd[0]}：{exc}\n")
            rc = 2
        return (rc if rc >= 0 else 1), time.monotonic() - start, log.getvalue()

    records = []
    with ThreadPoolExecutor(max_workers=sum(len(s.commands) for s in steps)) as pool:
        pending = [(step, [pool.submit(execute, cmd) for cmd in step.commands]) for step in steps]
        for idx, (step, futures) in enumerate(pending, 2):
            out.write(f"\n===> {step.title}\n")
            rc, elapsed = 0, 0.0
            if step.missing_error:
                out.write(f"[pre-pr] 错误：{step.missing_error}\n")
                rc = 2
            for cmd, future in zip(step.commands, futures):
                code, duration, log = future.result()
                if len(futures) > 1:
                    out.write(f"  {cmd[-1]}（rc={code}，{duration:.2f}s）\n")
                out.write(log)
                elapsed = max(elapsed, duration)
                rc = rc or code
            records.append((idx, step.title, not rc, elapsed, rc))
            out.flush()
    return records


def run_pre_pr_cli(
    argv: Sequence[str],
    *,
    stream: Any = None,
    base_env: Mapping[str, str] | None = None,
    repo_root: Path = ROOT,
    tests_dir: Path | None = None,
    home_dir: Path | None = None,
    python_exe: str | None = None,
    allow_py_flake8_module: bool = True,
    cmd_runner: Any = None,
) -> int:
    """执行 tests/run.py pre-pr [--ratchets-only] [targets ...] 子命令，空白检查或并行门禁失败后不启动后续测试。"""
    parser = build_pre_pr_arg_parser()
    args = parser.parse_args(list(argv))

    out = sys.stdout if stream is None else stream
    runner_fn = _default_pre_pr_cmd_runner if cmd_runner is None else cmd_runner
    t_start = time.monotonic()

    with tempfile.TemporaryDirectory(prefix="labmon-pre-pr-") as tmp:
        tmp_path = Path(tmp)
        state_dir = tmp_path / "state"
        state_dir.mkdir(parents=True, exist_ok=True)
        hosts_path = tmp_path / "hosts.toml"
        hosts_path.write_text("", encoding="utf-8")
        env = build_pre_pr_env(
            base_env,
            state_dir=state_dir,
            hosts_path=hosts_path,
            home_dir=home_dir,
        )
        steps = build_pre_pr_steps(
            env=env,
            ratchets_only=bool(args.ratchets_only),
            extra_targets=args.targets,
            buffer=args.buffer,
            slowest=args.slowest,
            workers=int(args.workers),
            python_exe=python_exe,
            repo_root=repo_root,
            tests_dir=tests_dir,
            home_dir=home_dir,
            allow_py_flake8_module=allow_py_flake8_module,
        )
        total = len(steps)
        records: list[tuple[int, str, bool, float, int]] = []

        # 第一道门禁包含两次有序的 git 检查。只读门禁全部结束后才启动快测与追加目标。
        gates = [s for s in steps if s.key in {"ratchets", "ruff", "flake8", "type-gate", "py38-smoke"}]
        for idx, step in enumerate(steps, 1):
            if step in gates:
                if step is not gates[0]:
                    continue
                out.write("\n===> 并行检查棘轮、F 类、pyright、checkJs、Python 3.8 冒烟\n")
                out.flush()
                records.extend(_run_parallel_gates(gates, runner_fn, repo_root, env, out))
                rc = next((row[4] for row in records if not row[2]), 0)
            else:
                out.write(f"\n===> [{idx}/{total}] {step.title}\n")
                out.flush()
                start = time.monotonic()
                rc = 0
                for cmd in step.commands:
                    rc = int(runner_fn(cmd, cwd=repo_root, env=env, stream=stream))
                    if rc:
                        rc = max(1, rc)
                        break
                records.append((idx, step.title, not rc, time.monotonic() - start, rc))
            if rc:
                break

    _write_pre_pr_summary(
        out,
        ok=not rc,
        total_steps=total,
        records=records,
        total_elapsed=time.monotonic() - t_start,
    )
    return rc


def main(argv: Sequence[str] | None = None, *, stream: Any = None) -> int:
    lower_priority()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "sim":
        return run_sim_cli(raw_argv[1:], stream=stream)
    if raw_argv and raw_argv[0] == "pre-pr":
        return run_pre_pr_cli(raw_argv[1:], stream=stream)
    parser = build_arg_parser()
    args = parser.parse_args(raw_argv)
    if args._worker_manifest:
        if not args._worker_report:
            parser.error("--_worker-manifest 必须同时提供 --_worker-report")
        return _run_worker_manifest(Path(args._worker_manifest), Path(args._worker_report))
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
        buffer=args.buffer,
        report_path=args.report or None,
        summary_md_path=args.summary_md or None,
        disable_resources=args.disable_resource,
        verbosity=verbosity,
        failfast=args.failfast,
        workers=args.workers or (1 if args.targets else _worker_count("auto")),
        ci_suite=args.ci_suite, ci_shard_index=args.ci_shard_index, ci_shard_count=args.ci_shard_count,
        passed_ratchets=args._passed_ratchets,
        timings_path=args.timings or None,
        worker_timeout=args.worker_timeout,
        stream=stream,
    )
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
