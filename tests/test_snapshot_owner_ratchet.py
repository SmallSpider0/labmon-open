"""静态守住工作台快照、撤销表和短期保护的写入边界。"""
import ast
import sys
from importlib.util import resolve_name
from pathlib import Path

from tests import _repo_scan as scan
from tests.sizes import LargeTest, SmallTest

ROOT = Path(__file__).resolve().parents[1]
OWNER = "labmon/snapshot_owner.py"
PROJECT = {"publish_snapshot", "ack_pending_no_work"}
FILES = ("snapshot.json", "removed_regs.json", "snapshot.owner.json")


class Writes(ast.NodeVisitor):
    """按函数作用域追踪常量、路径和写入函数别名，分支取可能值的并集。"""

    def __init__(self, rel):
        self.rel, self.function = rel, ""
        self.names, self.helpers, self.errors = {}, {}, []

    def reject(self, node, reason):
        self.errors.append(f"{self.rel}:{node.lineno} {reason}")

    def visit_Module(self, node):
        # 路径辅助可定义在调用点之后。
        for fn in node.body:
            if isinstance(fn, ast.FunctionDef):
                for stmt in fn.body:
                    if isinstance(stmt, ast.Return) and stmt.value:
                        self.helpers[fn.name] = {v for v in self.values(stmt.value) if v.endswith(FILES)}
        self.generic_visit(node)

    def visit_Import(self, node):
        for item in node.names:
            self.names[item.asname or item.name.split(".")[0]] = {item.name}

    visit_ImportFrom = visit_Import

    def visit_FunctionDef(self, node):
        saved = self.names, self.function
        self.names, self.function = self.names.copy(), node.name
        for arg in node.args.args:
            self.names[arg.arg] = {arg.arg}
        self.generic_visit(node)
        self.names, self.function = saved

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Return(self, node):
        if node.value:
            paths = self.values(node.value)
            self.helpers.setdefault(self.function, set()).update(p for p in paths if p.endswith(FILES))
        self.generic_visit(node)

    def values(self, node):
        if isinstance(node, ast.Name):
            return self.names.get(node.id, {node.id})
        if isinstance(node, ast.Attribute):
            return {node.attr}
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return {node.value}
        if isinstance(node, ast.IfExp):
            return self.values(node.body) | self.values(node.orelse)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Div, ast.Add)):
            sep = "/" if isinstance(node.op, ast.Div) else ""
            return {l + sep + r for l in self.values(node.left) for r in self.values(node.right)}
        if isinstance(node, ast.JoinedStr):
            parts = {""}
            for part in node.values:
                v = part.value if isinstance(part, ast.FormattedValue) else part
                parts = {l + r for l in parts for r in self.values(v)}
            return parts
        if isinstance(node, ast.Call):
            names = self.values(node.func)
            if "overview_snapshot_path" in names:
                return {"overview/snapshot.json"}
            if names & {"joinpath", "join", "Path", "state_file", "with_name", "str"}:
                parts = {""}
                if "joinpath" in names and isinstance(node.func, ast.Attribute):
                    parts = self.values(node.func.value)
                for arg in node.args:
                    parts = {l + "/" + r for l in parts for r in self.values(arg)}
                return parts
            return {p for n in names for p in self.helpers.get(n, ())} or {"?"}
        return {"?"}

    def visit_Assign(self, node):
        self.generic_visit(node)
        for target in node.targets:
            self.bind(target, node.value)

    def visit_AnnAssign(self, node):
        self.generic_visit(node)
        if node.value:
            self.bind(node.target, node.value)

    def bind(self, target, value):
        if isinstance(target, ast.Name):
            vals = self.values(value)
            self.names[target.id] = self.names.get(target.id, set()) | vals
        elif isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
            for k, v in zip(target.elts, value.elts):
                self.bind(k, v)

    def visit_Name(self, node):
        if node.id == "_RECENT_REGS":
            self.reject(node, "分散的登记保护表")

    def visit_Attribute(self, node):
        if node.attr == "_RECENT_REGS":
            self.reject(node, "分散的登记保护表")
        self.generic_visit(node)

    def visit_Call(self, node):
        self.generic_visit(node)
        names = self.values(node.func)
        obj = node.func.value if isinstance(node.func, ast.Attribute) else None
        kw = {k.arg: k.value for k in node.keywords}
        args = node.args
        target = None
        if names & {"save_json", "write_atomic", "write_text", "write_bytes", "unlink", "touch"}:
            if names & {"save_json", "write_atomic"} or isinstance(obj, ast.Name) and obj.id == "Path":
                target = args[0] if args else kw.get("path")
            else:
                target = obj
        elif names & {"replace", "rename", "move", "copyfile"}:
            target = args[-1] if args else kw.get("dst")
        elif "open" in names:
            builtin = obj is None or isinstance(obj, ast.Name) and obj.id in ("io", "os")
            i = int(builtin)
            mode = args[i] if len(args) > i else kw.get("mode")
            if mode and any(set(m) & set("wax+") for m in self.values(mode)):
                target = (args[0] if args else kw.get("file")) if builtin else obj
        if target is None:
            return
        for path in self.values(target):
            if not path.endswith(FILES):
                continue
            if self.rel == "labmon/waits.py" and self.function in PROJECT and path == "out/snapshot.json":
                continue
            if self.rel == OWNER and self.function in {"commit", "_finish", "_recover", "__init__"}:
                continue
            self.reject(node, "快照写入越界")


def violations(tree, rel="labmon/example.py"):
    visitor = Writes(rel)
    visitor.visit(tree)
    return visitor.errors


class ExamplesTest(SmallTest):
    def test_writers(self):
        for code in (
            'save_json(state_dir() / "snapshot.json", {})',
            'def writer(): save_json(target(), data)\ndef target(): return state_dir() / "snapshot.json"',
            'from labmon.state import overview_snapshot_path as path\nstore = ST.save_json\nstore(path(), data)',
            'import os as fs\nfs.replace(tmp, F.state_file("../snapshot.json"))',
            'from labmon.state import save_json as put\np = root.joinpath("overview", "snapshot.json")\nput(p, {})',
            'from labmon import state as S\na = S.overview_snapshot_path()\nb = a\nS.write_atomic(b, data)',
            'dst = f"{base}/overview/snapshot.json"\nos.replace(tmp, dst)',
            'open(F.state_file("../snapshot.json"), mode="wb")',
            'def target():\n return state_root() / "overview" / ("snapshot" + ".json")\ntarget().write_bytes(b"")',
            'p = good if ok else Path("snapshot.json")\np.write_text("")',
            'if cond:\n p = state_dir() / "snapshot.json"\nelse:\n p = other\np.open("a")',
            'save_json(state_dir() / "removed_regs.json", {})',
            '_RECENT_REGS: dict = {}', 'Q._RECENT_REGS[key] = {}',
        ):
            with self.subTest(code=code):
                self.assertTrue(violations(ast.parse(code)))

    def test_only_project_pair(self):
        for name in PROJECT:
            prefix = f"def {name}(out):\n "
            for root in ("out", "state_dir()"):
                tree = ast.parse(prefix + f'save_json({root} / "snapshot.json", data)')
                self.assertEqual(bool(violations(tree, "labmon/waits.py")), root != "out")
                self.assertTrue(violations(tree))
        self.assertFalse(violations(ast.parse('p = state_dir() / "snapshot.json"\nopen(p, "rb")\nload_json(p, {})')))


class OwnershipTest(LargeTest):
    def test_single_writer(self):
        errors = []
        for _, rel in scan.iter_files(ROOT, "labmon"):
            source = scan.read_text(ROOT, rel)
            if ".json" in source or "snapshot" in source or "_RECENT_REGS" in source:
                errors.extend(violations(scan.parse_ast(ROOT, rel), rel))
        self.assertEqual(errors, [])

    def test_import_boundary(self):
        allowed = {"labmon.state", "labmon.worker.osutil", "labmon.worker.pure"}
        for node in ast.walk(scan.parse_ast(ROOT, OWNER)):
            if isinstance(node, ast.ImportFrom):
                base = resolve_name("." * node.level + (node.module or ""), "labmon")
                names = [base + "." + a.name for a in node.names] if base in ("labmon", "labmon.worker") else [base]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            else:
                continue
            for name in names:
                self.assertTrue(name in allowed or name.split(".")[0] in sys.stdlib_module_names, name)
