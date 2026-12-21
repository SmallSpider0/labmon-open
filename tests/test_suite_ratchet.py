"""测试套件防膨胀棘轮（Part of #897 T1，沿用 tests/test_caps_ratchet.py 范式）。

使用 Python AST 精准扫描（不误命中注释、docstring 与字符串字面量），逐文件/逐方法登记当前基线
至 tests/suite_budget.json，所有指标一律只许降不许升：

1. time_sleep: tests/ 中 time.sleep(...) 调用次数（新文件须为 0）；
2. cached_write_text: tests/ 中对 status/sched/returned/deps_board/queues/*.json 的原地 write_text（新文件须为 0）；
3. time_patch: tests/ 中直接打时间补丁 mock.patch(...time...)（只降不升）；
4. manual_env_state: tests/ 中手动读写 os.environ 的 LABMON_STATE/LABMON_HOSTS（只降不升）；
5. long_test_methods: tests/ 中超过 60 行的 def test_* 方法（新方法硬上限 ≤ 60 行，存量只降不升）；
6. unclassified_test_files: 未声明 TEST_SIZE（未继承 SmallTest/MediumTest/LargeTest）的存量测试文件（新文件必声明）；
7. board_time_time: 看板侧 labmon/**/*.py（不含 worker 子包与独立客户端）直接调用 time.time() 次数（只降不升）。

刷新基线（仅在主动收紧/清理存量后执行，提交前核对 diff 确认只降不升）：
    python tests/test_suite_ratchet.py --update
或：
    LABMON_UPDATE_SUITE_BUDGET=1 python -m unittest tests.test_suite_ratchet
"""
from __future__ import annotations

import ast
import json
import os
import re
import sys
import unittest
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
BASELINE_PATH = TESTS_DIR / "suite_budget.json"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests import _repo_scan as SCAN  # noqa: E402
from tests.sizes import SmallTest, VALID_SIZES  # noqa: E402

MAX_TEST_METHOD_LINES = 60

# 仅豁免测试公共隔离基础设施自身读写 LABMON_STATE / LABMON_HOSTS
MANUAL_ENV_EXEMPT: frozenset[str] = frozenset({
    "tests/fixtures.py",
    "tests/run.py",
})

# 看板侧 time.time() 扫描排除独立单文件客户端与 worker 子包
BOARD_EXCLUDE_FILES: frozenset[str] = frozenset({
    "labmon/labmon_worker.py",
    "labmon/labmon_agent.py",
    "labmon/labmon_ephemeral.py",
    "labmon/probe.py",
})
BOARD_EXCLUDE_DIRS: tuple[str, ...] = (
    "labmon/worker/",
)

# 看板侧唯一取时刻接缝自身允许调用 time.time()（Part of #897 T2）
BOARD_TIME_EXEMPT: frozenset[str] = frozenset({
    "labmon/util.py",
})

SIZE_BASE_NAMES: frozenset[str] = frozenset({"SmallTest", "MediumTest", "LargeTest"})

_TIME_PATCH_TARGET_RE = re.compile(r"(?:^|\.)(?:time|monotonic|sleep|perf_counter)(?:\.|$)")
_TIME_PATCH_ATTRS: frozenset[str] = frozenset({"time", "monotonic", "sleep", "perf_counter"})
_ENV_STATE_KEYS: frozenset[str] = frozenset({"LABMON_STATE", "LABMON_HOSTS"})
_CACHED_FILE_RE = re.compile(
    r"(?:^|[/\\'\"_])(?:status|sched|returned|deps_board)\.json\b"
    r"|\b(?:status|sched|returned|deps_board)_path\b"
)


def _is_cached_path_expr(expr: str) -> bool:
    if _CACHED_FILE_RE.search(expr):
        return True
    return ("queues" in expr) and (".json" in expr)


@lru_cache(maxsize=1)
def _metric_nodes(tree: ast.AST) -> tuple[ast.AST, ...]:
    """同一文件的四项指标共用一次遍历，只保留当前文件的候选节点。"""
    kinds = (ast.Import, ast.ImportFrom, ast.Call, ast.Subscript)
    return tuple(node for node in ast.walk(tree) if isinstance(node, kinds))


def count_time_sleep(tree: ast.AST) -> int:
    """统计 AST 中真实 time.sleep(...)（含模块别名与 *.time.sleep）及 from time import sleep 调用次数。"""
    mod_aliases: set[str] = set()
    sleep_aliases: set[str] = set()
    calls: list[ast.Call] = []
    for node in _metric_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "time":
                    mod_aliases.add(alias.asname or "time")
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            for alias in node.names:
                if alias.name == "sleep":
                    sleep_aliases.add(alias.asname or alias.name)
        elif isinstance(node, ast.Call):
            calls.append(node)
    count = 0
    for node in calls:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "sleep":
            owner = func.value
            if isinstance(owner, ast.Name) and owner.id in mod_aliases:
                count += 1
            elif isinstance(owner, ast.Attribute) and owner.attr == "time":
                count += 1
        elif isinstance(func, ast.Name) and func.id in sleep_aliases:
            count += 1
    return count


def _resolve_node_exprs(node: ast.AST, bindings: dict[str, tuple[ast.AST, ...]], depth: int = 0) -> list[str]:
    """按需展开路径表达式（支持分支多值保守合并，最多展开 3 层防环）。"""
    if depth < 3:
        key: str | None = None
        if isinstance(node, ast.Name):
            key = node.id
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "self":
            key = f"self.{node.attr}"
        if key and key in bindings:
            out: list[str] = []
            for rhs in bindings[key]:
                out.extend(_resolve_node_exprs(rhs, bindings, depth + 1))
            return out
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            lefts = _resolve_node_exprs(node.left, bindings, depth + 1)
            rights = _resolve_node_exprs(node.right, bindings, depth + 1)
            return [f"{l_expr} / {r_expr}" for l_expr in lefts for r_expr in rights]
    return [ast.unparse(node)]


def _target_key(target: ast.AST | None) -> str | None:
    if isinstance(target, ast.Name):
        return target.id
    if isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name) and target.value.id == "self":
        return f"self.{target.attr}"
    return None


def _bind_target(env: dict[str, tuple[ast.AST, ...]], target: ast.AST | None, value: ast.AST | None) -> None:
    if target is None or value is None:
        return
    key = _target_key(target)
    if key is not None:
        env[key] = (value,)
        return
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
        for t_el, v_el in zip(target.elts, value.elts):
            _bind_target(env, t_el, v_el)


def _merge_envs(envs: list[dict[str, tuple[ast.AST, ...]]]) -> dict[str, tuple[ast.AST, ...]]:
    """保守合并多分支（if/else、try/except、match）的变量绑定，任一分支指向缓存路径均保留。"""
    merged: dict[str, tuple[ast.AST, ...]] = {}
    keys: set[str] = set()
    for e in envs:
        keys.update(e.keys())
    for k in keys:
        vals: list[ast.AST] = []
        seen_ids: set[int] = set()
        for e in envs:
            for node in e.get(k, ()):
                nid = id(node)
                if nid not in seen_ids:
                    seen_ids.add(nid)
                    vals.append(node)
        if vals:
            merged[k] = tuple(vals)
    return merged


def count_cached_write_text(tree: ast.AST) -> int:
    """按执行顺序递归遍历所有复合语句，统计对被缓存读 JSON 文件执行原地 .write_text(...) 的次数。"""
    has_wt = any(
        isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr == "write_text"
        for n in _metric_nodes(tree)
    )
    if not has_wt:
        return 0

    hits: set[tuple[int, int]] = set()
    try_types: tuple[type[ast.AST], ...] = (ast.Try, ast.TryStar) if hasattr(ast, "TryStar") else (ast.Try,)
    match_type: type[ast.AST] | None = getattr(ast, "Match", None)

    def _check_expr(expr: ast.AST | None, env: dict[str, tuple[ast.AST, ...]]) -> None:
        if expr is None:
            return
        for sub in ast.walk(expr):
            if isinstance(sub, ast.NamedExpr):
                _bind_target(env, sub.target, sub.value)
            if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Attribute) and sub.func.attr == "write_text":
                recv = ast.unparse(sub.func.value)
                if _is_cached_path_expr(recv) or any(
                    _is_cached_path_expr(cand) for cand in _resolve_node_exprs(sub.func.value, env)
                ):
                    hits.add((sub.lineno, sub.col_offset))

    def _scan_stmts(
        stmts: list[ast.stmt],
        inherited: dict[str, tuple[ast.AST, ...]],
    ) -> dict[str, tuple[ast.AST, ...]]:
        env = dict(inherited)
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                cls_env = dict(env)
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in ("__init__", "setUp"):
                        cls_env = _scan_stmts(item.body, cls_env)
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name in ("__init__", "setUp"):
                        continue
                    _scan_stmts([item], cls_env)
                continue
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in stmt.decorator_list:
                    _check_expr(dec, env)
                _scan_stmts(stmt.body, env)
                continue
            if isinstance(stmt, (ast.With, ast.AsyncWith)):
                inner_env = dict(env)
                for item in stmt.items:
                    _check_expr(item.context_expr, inner_env)
                    _bind_target(inner_env, item.optional_vars, item.context_expr)
                env = _scan_stmts(stmt.body, inner_env)
                continue
            if isinstance(stmt, ast.If):
                _check_expr(stmt.test, env)
                b_env = _scan_stmts(stmt.body, env)
                e_env = _scan_stmts(stmt.orelse, env) if stmt.orelse else dict(env)
                env = _merge_envs([b_env, e_env])
                continue
            if isinstance(stmt, (ast.For, ast.AsyncFor)):
                _check_expr(stmt.iter, env)
                loop_env = dict(env)
                if isinstance(stmt.iter, (ast.Tuple, ast.List, ast.Set)) and stmt.iter.elts:
                    key = _target_key(stmt.target)
                    if key is not None:
                        loop_env[key] = tuple(stmt.iter.elts)
                b_env = _scan_stmts(stmt.body, loop_env)
                e_env = _scan_stmts(stmt.orelse, b_env) if stmt.orelse else b_env
                env = _merge_envs([env, b_env, e_env])
                continue
            if isinstance(stmt, ast.While):
                _check_expr(stmt.test, env)
                b_env = _scan_stmts(stmt.body, env)
                e_env = _scan_stmts(stmt.orelse, b_env) if stmt.orelse else b_env
                env = _merge_envs([env, b_env, e_env])
                continue
            if isinstance(stmt, try_types):
                body_env = _scan_stmts(stmt.body, env)
                branch_envs = [body_env]
                for handler in stmt.handlers:
                    branch_envs.append(_scan_stmts(handler.body, _merge_envs([env, body_env])))
                if stmt.orelse:
                    branch_envs.append(_scan_stmts(stmt.orelse, body_env))
                env = _merge_envs(branch_envs)
                if stmt.finalbody:
                    env = _scan_stmts(stmt.finalbody, env)
                continue
            if match_type is not None and isinstance(stmt, match_type):
                _check_expr(stmt.subject, env)
                case_envs: list[dict[str, tuple[ast.AST, ...]]] = [dict(env)]
                for case in stmt.cases:
                    c_env = dict(env)
                    _check_expr(case.guard, c_env)
                    case_envs.append(_scan_stmts(case.body, c_env))
                env = _merge_envs(case_envs)
                continue
            if isinstance(stmt, ast.Assign):
                _check_expr(stmt.value, env)
                for tgt in stmt.targets:
                    _check_expr(tgt, env)
                    _bind_target(env, tgt, stmt.value)
                continue
            if isinstance(stmt, ast.AnnAssign):
                _check_expr(stmt.value, env)
                _bind_target(env, stmt.target, stmt.value)
                continue
            _check_expr(stmt, env)
        return env

    if isinstance(tree, ast.Module):
        _scan_stmts(tree.body, {})
    return len(hits)


def _str_const(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _is_time_obj_expr(node: ast.AST, time_aliases: set[str]) -> bool:
    if isinstance(node, ast.Name):
        return node.id in time_aliases
    if isinstance(node, ast.Attribute):
        return node.attr == "time"
    return False


def count_time_patch(tree: ast.AST) -> int:
    """统计 AST 中使用 mock.patch / patch.object / patch.multiple 直接打时间补丁的次数。"""
    patch_aliases: set[str] = {"patch"}
    time_aliases: set[str] = {"time"}
    calls: list[ast.Call] = []
    for node in _metric_nodes(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "time":
                    time_aliases.add(alias.asname or "time")
        elif isinstance(node, ast.ImportFrom):
            if node.module == "unittest.mock":
                for alias in node.names:
                    if alias.name == "patch":
                        patch_aliases.add(alias.asname or "patch")
        elif isinstance(node, ast.Call):
            calls.append(node)
    count = 0
    for node in calls:
        func = node.func
        # 1) patch(target, ...) / mock.patch(target, ...)
        is_patch = (
            (isinstance(func, ast.Name) and func.id in patch_aliases)
            or (isinstance(func, ast.Attribute) and func.attr == "patch")
        )
        if is_patch:
            target_node = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "target"), None)
            target = _str_const(target_node)
            if target is not None and _TIME_PATCH_TARGET_RE.search(target):
                count += 1
            continue
        # 2) patch.object(obj, attr, ...) / patch.multiple(obj, ...)
        if isinstance(func, ast.Attribute) and func.attr in ("object", "multiple"):
            owner = func.value
            owner_is_patch = (
                (isinstance(owner, ast.Name) and owner.id in patch_aliases)
                or (isinstance(owner, ast.Attribute) and owner.attr == "patch")
            )
            if not owner_is_patch:
                continue
            target_obj = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg == "target"), None)
            if func.attr == "multiple":
                if target_obj is not None and _is_time_obj_expr(target_obj, time_aliases):
                    count += 1
                continue
            attr_node = node.args[1] if len(node.args) >= 2 else next((k.value for k in node.keywords if k.arg == "attribute"), None)
            attr_name = _str_const(attr_node)
            if (target_obj is not None and _is_time_obj_expr(target_obj, time_aliases)) or (attr_name in _TIME_PATCH_ATTRS):
                count += 1
    return count


def _is_os_environ(node: ast.AST, env_aliases: set[str]) -> bool:
    if isinstance(node, ast.Name) and node.id in env_aliases:
        return True
    if isinstance(node, ast.Attribute) and node.attr == "environ" and isinstance(node.value, ast.Name):
        return node.value.id == "os"
    return False


def count_manual_env_state(tree: ast.AST) -> int:
    """统计 AST 中在 os.environ 上手动读写/保存/恢复 LABMON_STATE 或 LABMON_HOSTS 的次数。"""
    env_aliases: set[str] = set()
    candidates: list[ast.AST] = []
    for node in _metric_nodes(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name == "environ":
                    env_aliases.add(alias.asname or "environ")
        elif isinstance(node, (ast.Subscript, ast.Call)):
            candidates.append(node)
    count = 0
    for node in candidates:
        if isinstance(node, ast.Subscript) and _is_os_environ(node.value, env_aliases):
            if _str_const(node.slice) in _ENV_STATE_KEYS:
                count += 1
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if not _is_os_environ(node.func.value, env_aliases):
                continue
            if node.func.attr in ("get", "pop", "setdefault"):
                if node.args and _str_const(node.args[0]) in _ENV_STATE_KEYS:
                    count += 1
            elif node.func.attr == "update":
                for kw in node.keywords:
                    if kw.arg in _ENV_STATE_KEYS:
                        count += 1
                if node.args and isinstance(node.args[0], ast.Dict):
                    for k in node.args[0].keys:
                        if _str_const(k) in _ENV_STATE_KEYS:
                            count += 1
    return count


def find_long_test_methods(
    tree: ast.AST,
    rel: str,
    *,
    max_lines: int = MAX_TEST_METHOD_LINES,
) -> dict[str, int]:
    """查找超过 max_lines 行的 def test_* 方法，返回 {rel::Qual.method: lines}。"""
    found: dict[str, int] = {}

    def _visit(stmts: list[ast.stmt], prefix: str) -> None:
        for stmt in stmts:
            if isinstance(stmt, ast.ClassDef):
                nxt = f"{prefix}.{stmt.name}" if prefix else stmt.name
                _visit(stmt.body, nxt)
            elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)) and stmt.name.startswith("test_"):
                end = getattr(stmt, "end_lineno", stmt.lineno)
                lines = int(end) - int(stmt.lineno) + 1
                if lines > max_lines:
                    qual = f"{prefix}.{stmt.name}" if prefix else stmt.name
                    found[f"{rel}::{qual}"] = lines

    if isinstance(tree, ast.Module):
        _visit(tree.body, "")
    return found


def _base_tail_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _class_explicit_size(cls_node: ast.ClassDef) -> str | None:
    for stmt in cls_node.body:
        if isinstance(stmt, ast.Assign):
            for tgt in stmt.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "TEST_SIZE":
                    val = _str_const(stmt.value)
                    if val and val.strip().lower() in VALID_SIZES:
                        return val.strip().lower()
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "TEST_SIZE":
            val = _str_const(stmt.value)
            if val and val.strip().lower() in VALID_SIZES:
                return val.strip().lower()
    return None


def find_unclassified_classes(tree: ast.AST) -> list[str]:
    """返回模块内所有包含 test_* 方法但未声明尺寸（未继承 Small/Medium/LargeTest 或赋值 TEST_SIZE）的类名。"""
    if not isinstance(tree, ast.Module):
        return []
    cls_map: dict[str, ast.ClassDef] = {
        stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.ClassDef)
    }

    def _has_size(cls_node: ast.ClassDef, seen: set[str]) -> bool:
        if _class_explicit_size(cls_node) is not None:
            return True
        for base in cls_node.bases:
            tail = _base_tail_name(base)
            if tail in SIZE_BASE_NAMES:
                return True
            if tail and tail in cls_map and tail not in seen:
                if _has_size(cls_map[tail], seen | {tail}):
                    return True
        return False

    unclassified: list[str] = []
    for cls_node in cls_map.values():
        has_test_method = any(
            isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)) and item.name.startswith("test_")
            for item in cls_node.body
        )
        if has_test_method and not _has_size(cls_node, {cls_node.name}):
            unclassified.append(cls_node.name)
    return sorted(unclassified)


def count_board_time_time(tree: ast.AST) -> int:
    """统计看板侧单个 .py 模块中直接调用 time.time() 的次数。"""
    mod_aliases: set[str] = set()
    fn_aliases: set[str] = set()
    calls: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "time":
                    mod_aliases.add(alias.asname or "time")
        elif isinstance(node, ast.ImportFrom) and node.module == "time":
            for alias in node.names:
                if alias.name == "time":
                    fn_aliases.add(alias.asname or "time")
        elif isinstance(node, ast.Call):
            calls.append(node)
    count = 0
    for node in calls:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr == "time" and isinstance(func.value, ast.Name):
            if func.value.id in mod_aliases:
                count += 1
        elif isinstance(func, ast.Name) and func.id in fn_aliases:
            count += 1
    return count


def scan_suite_metrics(root: Path = ROOT) -> dict[str, Any]:
    """扫描全仓 7 项测试套件防膨胀指标，返回与 suite_budget.json['metrics'] 同构的字典。"""
    time_sleep: dict[str, int] = {}
    cached_write_text: dict[str, int] = {}
    time_patch: dict[str, int] = {}
    manual_env_state: dict[str, int] = {}
    long_test_methods: dict[str, int] = {}
    unclassified_test_files: list[str] = []
    board_time_time: dict[str, int] = {}

    for p, rel in SCAN.iter_files(root, "tests", (".py",)):
        src = SCAN.read_text(root, rel)
        # 测试源码只在这里扫描一次，逐文件释放，避免长期持有整套测试的 AST。
        tree = ast.parse(src, filename=rel)

        if "sleep" in src:
            c_sleep = count_time_sleep(tree)
            if c_sleep:
                time_sleep[rel] = c_sleep

        if "write_text" in src:
            c_wt = count_cached_write_text(tree)
            if c_wt:
                cached_write_text[rel] = c_wt

        if "patch" in src:
            c_tp = count_time_patch(tree)
            if c_tp:
                time_patch[rel] = c_tp

        if rel not in MANUAL_ENV_EXEMPT and ("LABMON_STATE" in src or "LABMON_HOSTS" in src):
            c_env = count_manual_env_state(tree)
            if c_env:
                manual_env_state[rel] = c_env

        long_test_methods.update(find_long_test_methods(tree, rel))

        if p.name.startswith("test_") and find_unclassified_classes(tree):
            unclassified_test_files.append(rel)

    for _p, rel in SCAN.iter_files(root, "labmon", (".py",)):
        if rel in BOARD_EXCLUDE_FILES or rel in BOARD_TIME_EXEMPT or rel.startswith(BOARD_EXCLUDE_DIRS):
            continue
        src = SCAN.read_text(root, rel)
        if "time" not in src:
            continue
        tree = SCAN.parse_ast(root, rel)
        c_bt = count_board_time_time(tree)
        if c_bt:
            board_time_time[rel] = c_bt

    return {
        "time_sleep": dict(sorted(time_sleep.items())),
        "cached_write_text": dict(sorted(cached_write_text.items())),
        "time_patch": dict(sorted(time_patch.items())),
        "manual_env_state": dict(sorted(manual_env_state.items())),
        "long_test_methods": dict(sorted(long_test_methods.items())),
        "unclassified_test_files": sorted(unclassified_test_files),
        "board_time_time": dict(sorted(board_time_time.items())),
    }


def _check_count_map(
    actual: dict[str, int],
    baseline: dict[str, int],
    *,
    label: str,
    hint: str,
    default_limit: int = 0,
) -> list[str]:
    errors: list[str] = []
    for key in sorted(set(actual) | set(baseline)):
        a = int(actual.get(key, 0))
        b = int(baseline.get(key, default_limit))
        if a > b:
            errors.append(f"[{label}] {key}: 实际 {a} > 基线 {b}（{hint}）")
    return errors


def check_suite_ratchet(actual: dict[str, Any], baseline: dict[str, Any]) -> list[str]:
    """比对 7 项实际指标与基线，返回所有超限回归的中文错误说明。"""
    errors: list[str] = []
    errors.extend(_check_count_map(
        actual["time_sleep"], baseline["time_sleep"],
        label="time_sleep", hint="新文件须为 0，存量只降不升，请改用冻结时钟或事件同步",
    ))
    errors.extend(_check_count_map(
        actual["cached_write_text"], baseline["cached_write_text"],
        label="cached_write_text", hint="改写被缓存读的 JSON 文件请统一用 state.write_atomic",
    ))
    errors.extend(_check_count_map(
        actual["time_patch"], baseline["time_patch"],
        label="time_patch", hint="禁止新增 mock.patch(...time...)，请改用冻结时钟",
    ))
    errors.extend(_check_count_map(
        actual["manual_env_state"], baseline["manual_env_state"],
        label="manual_env_state", hint="禁止新增手动保存/恢复 LABMON_STATE/LABMON_HOSTS，请复用公共隔离夹具",
    ))
    errors.extend(_check_count_map(
        actual["long_test_methods"], baseline["long_test_methods"],
        label="long_test_methods",
        hint=f"新测试方法硬上限 <= {MAX_TEST_METHOD_LINES} 行，存量长方法只降不升（请拆分或改表驱动）",
        default_limit=MAX_TEST_METHOD_LINES,
    ))
    base_uncls = set(baseline["unclassified_test_files"])
    for rel in sorted(actual["unclassified_test_files"]):
        if rel not in base_uncls:
            errors.append(
                f"[unclassified_test_files] {rel}: 新测试文件必须继承 SmallTest / MediumTest / LargeTest 或声明 TEST_SIZE"
            )
    errors.extend(_check_count_map(
        actual["board_time_time"], baseline["board_time_time"],
        label="board_time_time", hint="看板侧 labmon/**/*.py 直接 time.time() 只降不升",
    ))
    return errors


def build_baseline_payload(metrics: dict[str, Any]) -> dict[str, Any]:
    """组装写入 tests/suite_budget.json 的规范 JSON 结构。"""
    return {
        "_comment": (
            "测试套件防膨胀棘轮基线（Part of #897 T1）：7 项指标逐文件/逐方法只许降不许升；"
            "清理存量后可执行 python tests/test_suite_ratchet.py --update 刷新并核对 diff。"
        ),
        "max_test_method_lines": MAX_TEST_METHOD_LINES,
        "exempt": {
            "manual_env_state": sorted(MANUAL_ENV_EXEMPT),
            "board_time_time_excluded": sorted(BOARD_EXCLUDE_FILES),
            "board_time_time_excluded_dirs": sorted(BOARD_EXCLUDE_DIRS),
            "board_time_time_exempt": sorted(BOARD_TIME_EXEMPT),
        },
        "metrics": metrics,
    }


def write_baseline(path: Path = BASELINE_PATH, root: Path = ROOT) -> dict[str, Any]:
    payload = build_baseline_payload(scan_suite_metrics(root))
    text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    return payload


class SuiteRatchetTest(SmallTest):
    """校验套件防膨胀棘轮基线合法性与全仓零回退（自身继承 SmallTest，以身作则）。"""

    # 全仓解析 140+ 个 Python 文件 AST，适当放宽单测截止时间以兼容慢机 CI
    TEST_DEADLINE_S = 30.0

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if os.environ.get("LABMON_UPDATE_SUITE_BUDGET") == "1":
            write_baseline(BASELINE_PATH, ROOT)

    def test_baseline_schema_valid(self) -> None:
        raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(raw.get("max_test_method_lines"), MAX_TEST_METHOD_LINES)
        metrics = raw.get("metrics")
        self.assertIsInstance(metrics, dict)
        expected_keys = {
            "time_sleep", "cached_write_text", "time_patch",
            "manual_env_state", "long_test_methods",
            "unclassified_test_files", "board_time_time",
        }
        self.assertEqual(set(metrics.keys()), expected_keys)
        for key in ("time_sleep", "cached_write_text", "time_patch", "manual_env_state", "board_time_time"):
            mapping = metrics[key]
            self.assertIsInstance(mapping, dict)
            for rel, cnt in mapping.items():
                self.assertTrue((ROOT / rel).is_file(), f"{key} 引用的文件不存在：{rel}")
                self.assertIsInstance(cnt, int)
                self.assertGreater(cnt, 0)
        for target, lines in metrics["long_test_methods"].items():
            rel = target.split("::", 1)[0]
            self.assertTrue((ROOT / rel).is_file(), f"long_test_methods 引用的文件不存在：{rel}")
            self.assertIsInstance(lines, int)
            self.assertGreater(lines, MAX_TEST_METHOD_LINES)
        for rel in metrics["unclassified_test_files"]:
            self.assertTrue((ROOT / rel).is_file(), f"unclassified_test_files 引用的文件不存在：{rel}")

    def test_suite_ratchet_no_regressions(self) -> None:
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["metrics"]
        actual = scan_suite_metrics(ROOT)
        errors = check_suite_ratchet(actual, baseline)
        self.assertEqual(
            errors,
            [],
            "检测到测试套件防膨胀棘轮回退（#897 T1）：\n  - " + "\n  - ".join(errors),
        )

    def test_scan_suite_metrics_scans_labmon_subpackages_recursively(self) -> None:
        """#969：看板侧 board_time_time 必须递归扫描 labmon/**/*.py 子包，仅排除 worker 子包与独立客户端。"""
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "tests").mkdir()
            (root / "labmon" / "projection").mkdir(parents=True)
            (root / "labmon" / "worker").mkdir(parents=True)
            (root / "labmon" / "projection" / "views.py").write_text(
                "import time\ndef now():\n    return time.time()\n",
                encoding="utf-8",
            )
            (root / "labmon" / "worker" / "pure.py").write_text(
                "import time\ndef now():\n    return time.time()\n",
                encoding="utf-8",
            )
            (root / "labmon" / "util.py").write_text(
                "import time\ndef now():\n    return time.time()\n",
                encoding="utf-8",
            )
            metrics = scan_suite_metrics(root)
            self.assertEqual(metrics["board_time_time"], {"labmon/projection/views.py": 1})


if __name__ == "__main__":
    if "--update" in sys.argv[1:]:
        payload = write_baseline(BASELINE_PATH, ROOT)
        m = payload["metrics"]
        print(
            f"已刷新基线 {BASELINE_PATH.name}："
            f"sleep={sum(m['time_sleep'].values())}, "
            f"cached_wt={sum(m['cached_write_text'].values())}, "
            f"time_patch={sum(m['time_patch'].values())}, "
            f"manual_env={sum(m['manual_env_state'].values())}, "
            f"long_methods={len(m['long_test_methods'])}, "
            f"unclassified_files={len(m['unclassified_test_files'])}, "
            f"board_time={sum(m['board_time_time'].values())}"
        )
        raise SystemExit(0)
    unittest.main()
