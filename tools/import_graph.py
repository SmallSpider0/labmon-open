"""labmon 顶层与延迟导入图。主仓一次运行共享只读快照，临时目录每次独立。"""
from __future__ import annotations

import ast
from collections import defaultdict, deque
from functools import cached_property
from pathlib import Path
from typing import AbstractSet, FrozenSet, Tuple

ROOT = Path(__file__).resolve().parents[1]
Edge = Tuple[str, str]
Graphs = Tuple[FrozenSet[Edge], FrozenSet[Edge]]


# config → records → store 仍共用记录和存储入口。worker 子模块会初始化门面，
# 此处仅检查显式顶层边，实际包初始化由独立进程验证。
CLIENT_ROOTS = frozenset({
    "labmon", "labmon.__main__", "labmon.client", "labmon.dist", "labmon.projsync",
    "labmon.cli_contract", "labmon.cli_format", "labmon.cli_notice", "labmon.project_contract", "labmon.reply_contract",
})
SERVER_ONLY = frozenset("labmon." + name for name in (
    "serve", "http_contract", "http_views", "http_project_views", "api", "collect", "web_assets", "overview", "backup", "deploy", "service", "users", "projects",
    "workerctl", "queuectl", "waits", "fleet", "fleetops", "fleetview", "fleetboot", "pool", "agent",
    "platform", "lease", "lan", "probe", "maintenance", "maint", "hostmaint", "announcements",
    "colabpool", "colab_pool", "link", "diag", "escalate", "hostcheck", "labmon_agent",
))


def is_server_only(mod: str) -> bool:
    return ".".join(mod.split(".", 2)[:2]) in SERVER_ONLY


def client_import_errors(top_edges: AbstractSet[Edge]) -> list[str]:
    """多源广度优先遍历，每个越界模块只报一条最短路径。"""
    graph: dict[str, list[str]] = defaultdict(list)
    for src, dst in sorted(top_edges):
        graph[src].append(dst)
    paths = {root: [root] for root in sorted(CLIENT_ROOTS)}
    queue = deque(paths)
    errors = []
    while queue:
        src = queue.popleft()
        for dst in graph[src]:
            if dst in paths:
                continue
            paths[dst] = [*paths[src], dst]
            if is_server_only(dst):
                errors.append("客户端顶层导入服务端：" + " → ".join(paths[dst]))
            queue.append(dst)
    return errors


def module_name(rel: str) -> str:
    parts = list(Path(rel).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_import_node(
    node: ast.AST,
    *,
    pkg_parts: list[str],
    known_mods: set[str],
    mod: str,
) -> set[str]:
    targets: set[str] = set()
    if isinstance(node, ast.Import):
        for alias in node.names:
            parts = alias.name.split(".")
            while parts:
                cand = ".".join(parts)
                if cand in known_mods:
                    if cand != mod:
                        targets.add(cand)
                    break
                parts.pop()
    elif isinstance(node, ast.ImportFrom):
        if node.level > 0:
            up = node.level - 1
            if up > len(pkg_parts):
                return targets
            base = pkg_parts[: len(pkg_parts) - up]
            if node.module:
                base = base + node.module.split(".")
            base_mod = ".".join(base)
        else:
            base_mod = node.module or ""
        if not base_mod.startswith("labmon"):
            return targets
        for alias in node.names:
            if alias.name == "*":
                if base_mod in known_mods and base_mod != mod:
                    targets.add(base_mod)
                continue
            cand = f"{base_mod}.{alias.name}" if base_mod else alias.name
            if cand in known_mods:
                if cand != mod:
                    targets.add(cand)
            elif base_mod in known_mods and base_mod != mod:
                targets.add(base_mod)
    return targets


class ImportScan:
    """单次扫描仅保留相对路径和不可变边集，逐文件释放语法树。"""

    def __init__(self, root: Path):
        self.root = root

    @cached_property
    def files(self) -> tuple[str, ...]:
        return tuple(sorted(p.relative_to(self.root).as_posix() for p in (self.root / "labmon").rglob("*.py")
                            if "__pycache__" not in p.parts and p.is_file()))

    def parse(self, rel: str) -> ast.Module:
        return ast.parse((self.root / rel).read_text(encoding="utf-8"), filename=rel)

    @cached_property
    def graphs(self) -> Graphs:
        return _build_graphs(self)


_REPO = ImportScan(ROOT)


def scan_context(root: Path = ROOT) -> ImportScan:
    return _REPO if root.resolve() == ROOT else ImportScan(root)


def scan_import_graphs(root: Path = ROOT) -> Graphs:
    return scan_context(root).graphs


def _build_graphs(scan: ImportScan) -> Graphs:
    mod_by_rel = {rel: module_name(rel) for rel in scan.files}
    known_mods = set(mod_by_rel.values())
    top_edges: set[Edge] = set()
    func_edges: set[Edge] = set()

    for rel, mod in sorted(mod_by_rel.items()):
        is_pkg = rel.endswith("/__init__.py")
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
        tree = scan.parse(rel)
        mod_top: set[str] = set()
        mod_func: set[str] = set()

        def _walk(node: ast.AST, in_func: bool) -> None:
            # import 是语句，表达式子树内不会再出现导入语句。
            if isinstance(node, ast.expr):
                return
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                hits = _resolve_import_node(node, pkg_parts=pkg_parts, known_mods=known_mods, mod=mod)
                (mod_func if in_func else mod_top).update(hits)
                return
            next_in_func = in_func or isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            for child in ast.iter_child_nodes(node):
                _walk(child, next_in_func)

        _walk(tree, False)
        for dst in mod_top:
            top_edges.add((mod, dst))
        for dst in mod_func - mod_top:
            func_edges.add((mod, dst))

    return frozenset(top_edges), frozenset(func_edges)
