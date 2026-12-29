"""全量静态导入循环、四层目录和 Python 文件行数棘轮。

python3.11 -I tools/arch_gate.py check
python3.11 -I tools/arch_gate.py --update  # 收紧基线后核对差异
"""
from __future__ import annotations

import argparse
import ast
import gc
import json
import sys
from importlib.util import resolve_name
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tests import _repo_scan as scan
from tests.test_arch_ratchet import Edge, client_import_errors, scan_import_graphs

LAYERS = ("domain", "infra", "app", "api")
# 过渡期只准应用层调用这些旧模块，迁移后逐项移除。
APP_LEGACY = {"labmon.collect", "labmon.probe", "labmon.fleetops"}
LIMIT = 600
MARGIN = 80


def components(edges: set[Edge]) -> list[list[str]]:
    """Tarjan 算法只保留至少两个模块的强连通分量。"""
    graph: dict[str, set[str]] = {}
    for src, dst in edges:
        graph.setdefault(src, set()).add(dst)
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    active: set[str] = set()
    groups = []

    def visit(src: str) -> None:
        indices[src] = low[src] = len(indices)
        stack.append(src)
        active.add(src)
        for dst in graph.get(src, ()):
            if dst not in indices:
                visit(dst)
                low[src] = min(low[src], low[dst])
            elif dst in active:
                low[src] = min(low[src], indices[dst])
        if low[src] == indices[src]:
            group = []
            while src in active:
                node = stack.pop()
                active.remove(node)
                group.append(node)
            if len(group) >= 2:
                groups.append(sorted(group))

    for src in graph:
        if src not in indices:
            visit(src)
    return sorted(groups)


def cycle_errors(groups: list[list[str]], previous: list[list[str]]) -> list[str]:
    # 每个组只能在原组内拆分或缩小，比只比较最大值与总数更严格。
    owners = {mod: i for i, group in enumerate(previous) for mod in group}
    errors = []
    for group in groups:
        added = sorted(set(group) - owners.keys())
        if added:
            errors.append("新增循环模块：" + ", ".join(added))
        if len({owners[m] for m in group if m in owners}) > 1:
            errors.append("合并了原有循环组：" + ", ".join(group))
    return errors


def layer_errors(root: Path, rel: str) -> list[str]:
    """额外检查原始导入声明，覆盖图中没有的第三方库和未落盘模块。"""
    parts = Path(rel).parts
    if len(parts) < 3 or parts[1] not in LAYERS:
        return []
    layer = parts[1]
    allowed = LAYERS[:LAYERS.index(layer) + 1]
    package = ".".join(parts[:-1])
    errors = []
    for node in ast.walk(scan.parse_ast(root, rel)):
        if isinstance(node, ast.Import):
            targets = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = resolve_name("." * node.level + (node.module or ""), package)
            targets = [f"labmon.{a.name}" for a in node.names] if base == "labmon" else [base]
        else:
            continue
        for target in targets:
            top, _, rest = target.partition(".")
            if top in sys.stdlib_module_names:
                continue
            if top == "labmon" and rest.split(".")[0] in allowed:
                continue
            if layer == "app" and target in APP_LEGACY:
                continue
            errors.append(f"{rel}:{node.lineno} {layer} 禁止依赖 {target}")
    return errors


def check(root: Path = ROOT, *, update: bool = False) -> list[str]:
    """同一进程内复用全仓只读缓存，临时仓库改写后须刷新。"""
    if root != ROOT:
        scan.clear_cache()
    path = root / "tools/arch_baseline.json"
    baseline = json.loads(path.read_text(encoding="utf-8"))
    # 扫描期间 AST 全部由共享缓存持有，反复做分代回收只会重扫存活节点。
    enabled = gc.isenabled()
    gc.disable()
    try:
        top, delayed = scan_import_graphs(root)
    finally:
        if enabled:
            gc.enable()
    groups = components(top | delayed)
    errors = cycle_errors(groups, baseline["cycles"])
    errors.extend(client_import_errors(top))
    limits = {}
    for _, rel in scan.iter_files(root, "labmon"):
        errors.extend(layer_errors(root, rel))
        lines = len(scan.read_text(root, rel).splitlines())
        cap = baseline["line_limits"].get(rel, LIMIT)
        if lines > cap:
            errors.append(f"{rel} 共 {lines} 行，上限 {cap} 行")
        if lines > LIMIT:
            limits[rel] = min(cap, lines + MARGIN)
    if update and not errors:
        data = {"cycles": groups, "line_limits": limits}
        path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["check"], nargs="?", default="check")
    parser.add_argument("--update", action="store_true", help="只收紧现有基线")
    args = parser.parse_args()
    errors = check(update=args.update)
    for error in errors:
        print(error, file=sys.stderr)
    if not errors:
        print("架构基线已更新" if args.update else "架构门禁通过")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
