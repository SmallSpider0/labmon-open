"""AST 模块分层守卫、违规边精确集合棘轮与打包清单一致性单测（Issue #971）。

设计要点（落实 #964 决策 2A 与 Astra Base-2 / P1-06）：
- 复用 tests/_repo_scan.py 共享只读扫描与 AST 缓存，零第三方依赖；
- 严格区分模块顶层导入图（top_level）与函数体内延迟导入图（in_function），绝不混图；
- 相对导入 `from . import child` 解析到真实子模块，不将 worker 门面初始化边误报为子模块环；
- 按具体 `(src_mod, dst_mod)` 违规边集合校验 tests/arch_budget.json，杜绝“删旧边换新边”。
"""
from __future__ import annotations

import ast
from collections import defaultdict, deque
import json
import tempfile
import tomllib
import unittest
from pathlib import Path

from tests import _repo_scan as SCAN
from tests.sizes import SmallTest

ROOT = Path(__file__).resolve().parent.parent
BUDGET_PATH = Path(__file__).resolve().parent / "arch_budget.json"
PYPROJECT_PATH = ROOT / "pyproject.toml"
PYRIGHT_CFG_PATH = ROOT / "pyrightconfig.json"

REMOTE_EXACT_MODS: frozenset[str] = frozenset({
    "labmon.worker",
    "labmon.labmon_worker",
    "labmon.labmon_ephemeral",
    "labmon.labmon_agent",
    "labmon.probe",
    "labmon.state",
})
ENTRY_MODS: frozenset[str] = frozenset({"labmon.serve", "labmon.__main__"})
OVERVIEW_ALLOWED_CALLERS: frozenset[str] = frozenset({
    "labmon.serve",
    "labmon.__main__",
})
INFRA_MODS: frozenset[str] = frozenset({
    "labmon.util",
    "labmon.state",
    "labmon.i18n",
    "labmon.store",
    "labmon.lease",
    "labmon.config",
    "labmon.storage",
    "labmon.link",
    "labmon.reply_contract",
    "labmon.caps",
})

Edge = tuple[str, str]
RuleViolations = dict[str, dict[str, set[Edge]]]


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


def client_import_errors(top_edges: set[Edge]) -> list[str]:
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


def _is_remote_mod(mod: str) -> bool:
    return mod in REMOTE_EXACT_MODS or mod.startswith("labmon.worker.")


def _rel_to_mod(rel: str) -> str:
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


def scan_import_graphs(root: Path = ROOT) -> tuple[set[Edge], set[Edge]]:
    """扫描 root/labmon 下全部 .py 文件，返回 (top_level_edges, in_function_only_edges)。"""
    files = SCAN.iter_files(root, "labmon", (".py",))
    mod_by_rel = {rel: _rel_to_mod(rel) for _p, rel in files}
    known_mods = set(mod_by_rel.values())
    top_edges: set[Edge] = set()
    func_edges: set[Edge] = set()

    for rel, mod in sorted(mod_by_rel.items()):
        is_pkg = rel.endswith("/__init__.py")
        pkg_parts = mod.split(".") if is_pkg else mod.split(".")[:-1]
        tree = SCAN.parse_ast(root, rel)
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

    return top_edges, func_edges


def collect_layer_violations(top_edges: set[Edge], func_edges: set[Edge]) -> RuleViolations:
    """按五条分层规则分别提取 top_level 与 in_function 违规边集合。"""
    rules: RuleViolations = {
        name: {"top_level": set(), "in_function": set()}
        for name in (
            "remote_to_board",
            "worker_sub_to_facade",
            "non_entry_to_entry",
            "domain_to_overview",
            "infra_to_upper",
        )
    }
    for scope, edges in (("top_level", top_edges), ("in_function", func_edges)):
        for src, dst in edges:
            if _is_remote_mod(src) and not _is_remote_mod(dst):
                rules["remote_to_board"][scope].add((src, dst))
            if src.startswith("labmon.worker.") and dst == "labmon.worker":
                rules["worker_sub_to_facade"][scope].add((src, dst))
            if src not in ENTRY_MODS and dst in ENTRY_MODS:
                rules["non_entry_to_entry"][scope].add((src, dst))
            if src not in OVERVIEW_ALLOWED_CALLERS and dst == "labmon.overview":
                rules["domain_to_overview"][scope].add((src, dst))
            if src in INFRA_MODS and dst not in INFRA_MODS and not _is_remote_mod(dst):
                rules["infra_to_upper"][scope].add((src, dst))
    return rules


def load_budget(path: Path = BUDGET_PATH) -> RuleViolations:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: RuleViolations = {}
    for rule, scopes in raw["rules"].items():
        out[rule] = {
            "top_level": {(pair[0], pair[1]) for pair in scopes.get("top_level", [])},
            "in_function": {(pair[0], pair[1]) for pair in scopes.get("in_function", [])},
        }
    return out


def check_arch_budget(actual: RuleViolations, budget: RuleViolations) -> list[str]:
    """校验实际违规边集合必须是基线集合的子集，拦截任何未登记的新违规边。"""
    errors: list[str] = []
    for rule in sorted(set(actual) | set(budget)):
        for scope in ("top_level", "in_function"):
            act_set = actual.get(rule, {}).get(scope, set())
            bud_set = budget.get(rule, {}).get(scope, set())
            added = sorted(act_set - bud_set)
            if added:
                desc = ", ".join(f"{s} -> {d}" for s, d in added)
                errors.append(f"规则 {rule}[{scope}] 新增未登记违规边（共 {len(added)} 条）：{desc}")
    return errors


class ArchRatchetTest(SmallTest):
    """AST 模块分层守卫、防换边棘轮与打包配置一致性测试。"""

    # 首次运行需冷解析全仓 60+ 个 labmon/*.py AST，适当放宽单测截止时间以兼容慢机 CI
    TEST_DEADLINE_S = 15.0

    def test_repo_arch_ratchet(self) -> None:
        top_edges, func_edges = scan_import_graphs(ROOT)
        self.assertEqual(client_import_errors(top_edges), [])
        actual = collect_layer_violations(top_edges, func_edges)
        budget = load_budget(BUDGET_PATH)
        errors = check_arch_budget(actual, budget)
        self.assertEqual(errors, [], "\n".join(errors))
        # 硬零容忍确认：远端运行集零看板依赖、worker 子模块零反引门面
        self.assertEqual(actual["remote_to_board"]["top_level"], set())
        self.assertEqual(actual["remote_to_board"]["in_function"], set())
        self.assertEqual(actual["worker_sub_to_facade"]["top_level"], set())
        self.assertEqual(actual["worker_sub_to_facade"]["in_function"], set())

    def test_budget_blocks_edge_swap(self) -> None:
        """删除一条旧违规边同时新增一条新违规边（总边数不变）必须被精确拦截。"""
        budget = load_budget(BUDGET_PATH)
        simulated: RuleViolations = {
            r: {"top_level": set(s["top_level"]), "in_function": set(s["in_function"])}
            for r, s in budget.items()
        }
        simulated["domain_to_overview"]["in_function"].remove(("labmon.api", "labmon.overview"))
        simulated["domain_to_overview"]["in_function"].add(("labmon.health", "labmon.overview"))
        errors = check_arch_budget(simulated, budget)
        self.assertEqual(len(errors), 1)
        self.assertIn("labmon.health -> labmon.overview", errors[0])

    def test_top_level_and_in_function_graphs_stay_separate(self) -> None:
        """合成仓库验证：相对导入解析到子模块、两图不混用、门面导入不构成子模块环。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "labmon"
            wdir = pkg / "worker"
            wdir.mkdir(parents=True)
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "serve.py").write_text("import labmon.overview\n", encoding="utf-8")
            (pkg / "overview.py").write_text("import labmon.caps\n", encoding="utf-8")
            (pkg / "caps.py").write_text("def f():\n    import labmon.overview\n", encoding="utf-8")
            (wdir / "__init__.py").write_text("from . import pure, sched\n", encoding="utf-8")
            (wdir / "pure.py").write_text("X = 1\n", encoding="utf-8")
            (wdir / "sched.py").write_text("from . import pure\n", encoding="utf-8")

            top_e, func_e = scan_import_graphs(root)
            self.assertIn(("labmon.worker", "labmon.worker.pure"), top_e)
            self.assertIn(("labmon.worker.sched", "labmon.worker.pure"), top_e)
            self.assertNotIn(("labmon.worker.sched", "labmon.worker"), top_e)
            self.assertNotIn(("labmon.caps", "labmon.overview"), top_e)
            self.assertIn(("labmon.caps", "labmon.overview"), func_e)

            viol = collect_layer_violations(top_e, func_e)
            self.assertEqual(viol["worker_sub_to_facade"]["top_level"], set())
            self.assertEqual(viol["infra_to_upper"]["top_level"], set())
            self.assertEqual(viol["infra_to_upper"]["in_function"], {("labmon.caps", "labmon.overview")})

    def test_mixed_import_retains_package_facade_dependency(self) -> None:
        """混合导入（子模块 + 包门面符号）与星号导入须逐项保留包门面依赖并触发 worker_sub_to_facade。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "labmon"
            wdir = pkg / "worker"
            wdir.mkdir(parents=True)
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (wdir / "__init__.py").write_text("PAR_MAX = 4\nSYM = 1\n", encoding="utf-8")
            (wdir / "pure.py").write_text("X = 1\n", encoding="utf-8")
            (wdir / "rel_mix.py").write_text("from . import pure, PAR_MAX\n", encoding="utf-8")
            (wdir / "abs_mix.py").write_text("from labmon.worker import pure, SYM\n", encoding="utf-8")
            (wdir / "star_imp.py").write_text("from . import *\n", encoding="utf-8")

            top_e, _func_e = scan_import_graphs(root)
            for mod_name in ("labmon.worker.rel_mix", "labmon.worker.abs_mix"):
                self.assertIn((mod_name, "labmon.worker.pure"), top_e)
                self.assertIn((mod_name, "labmon.worker"), top_e)
            self.assertIn(("labmon.worker.star_imp", "labmon.worker"), top_e)

            viol = collect_layer_violations(top_e, set())
            self.assertEqual(
                viol["worker_sub_to_facade"]["top_level"],
                {
                    ("labmon.worker.rel_mix", "labmon.worker"),
                    ("labmon.worker.abs_mix", "labmon.worker"),
                    ("labmon.worker.star_imp", "labmon.worker"),
                },
            )

    def test_pyproject_packages_and_pyright_config_consistent(self) -> None:
        """验证 pyproject.toml 子包清单、package-data 与 pyrightconfig.json 三边界文件全部真实存在。"""
        pyproj = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
        declared_pkgs = set(pyproj["tool"]["setuptools"]["packages"])
        actual_pkgs = {
            _rel_to_mod(rel)
            for _p, rel in SCAN.iter_files(ROOT, "labmon", (".py",))
            if rel.endswith("/__init__.py")
        }
        missing_pkgs = sorted(actual_pkgs - declared_pkgs)
        self.assertEqual(missing_pkgs, [], f"pyproject.toml 漏声明子包：{missing_pkgs}")

        pkg_data = pyproj["tool"]["setuptools"]["package-data"]["labmon"]
        labmon_dir = ROOT / "labmon"
        for pattern in pkg_data:
            matched = list(labmon_dir.glob(pattern))
            self.assertTrue(matched, f"pyproject.toml package-data 未匹配到文件：{pattern}")

        pyright_cfg = json.loads(PYRIGHT_CFG_PATH.read_text(encoding="utf-8"))
        self.assertTrue(pyright_cfg.get("include"), "pyrightconfig.json include 不能为空")
        for rel in pyright_cfg["include"]:
            self.assertTrue((ROOT / rel).is_file(), f"pyrightconfig.json 指向不存在文件：{rel}")


if __name__ == "__main__":
    unittest.main()
