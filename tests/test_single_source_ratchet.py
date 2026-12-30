"""核心实体唯一入口。只锁定能从源码辨认的字段读取与组合判定，例外逐函数核销。"""
from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from tests import _repo_scan as SCAN
from tests.sizes import SmallTest

ROOT = Path(__file__).resolve().parents[1]
JS = "labmon/overview_js/"
COLAB = JS + "colab.js"
COMMON = "labmon/common.js"
MODEL = "labmon/colab_pool/model.py"
OWNERSHIP = "labmon/colab_pool/ownership.py"
USERS = "labmon/users.py"
LEASE = "labmon/lease.py"
STORAGE = "labmon/storage.py"


@dataclass(frozen=True)
class Rule:
    id: str
    concept: str
    row: int
    file: str
    func: str
    consumers: tuple[tuple[str, str], ...] = ()
    companion: str = ""
    companion_file: str = ""
    implementations: tuple[str, ...] = ()

    @property
    def allowed(self):
        return {(self.file, name) for name in self.implementations or (self.func,)} | set(self.consumers)


RULES = (
    Rule("SUPPLY", "Colab 供给告警", 232, JS + "core.js", "colabSupplyMeta", (
        (COLAB, "colabGrabProgressOf"), (JS + "core.js", "colabNavAlerts"), (JS + "core.js", "colabPoolIsUsable"),
        (COLAB, "colabGrabProgressSec"), (COLAB, "colabMultiSwitcher"), (COLAB, "colabGrabDrawer"),
        (JS + "home.js", "homePoolStripModel"))),
    Rule("ENDED", "已结束实例徽标与原因", 227, JS + "core.js", "ephEndedMeta", (
        (COMMON, "hostState"), (JS + "core.js", "endedAlerts"),
        (JS + "storage.js", "ephEndedCard"), (JS + "home.js", "homeRecCardModel"))),
    Rule("LOAD", "算力池负载灯", 53, JS + "core.js", "poolLoadSignal"),
    Rule("MAINT", "主机维护状态", 240, COMMON, "hostMaintState", (
        (JS + "fleet.js", "hostMaintNeed"), (JS + "fleet.js", "hostMaintPopBtns"),
        (JS + "fleet.js", "hostMaintAct"), (JS + "home.js", "homeSvcCardModel"))),
    Rule("DRIVE_SETUP", "Drive 接入状态", 233, COLAB, "colabDriveSetupMeta", ((JS + "core.js", "colabPoolIsUsable"),)),
    Rule("DRIVE_SHARE", "Drive 共享摘要", 233, COLAB, "colabDriveShareMeta"),
    Rule("GPU", "GPU 型号汇总", 219, COMMON, "gpuModelSummary"),
    Rule("LEASE", "主备租约门控", 20, LEASE, "primary", (
        (LEASE, "recent_primary"), (LEASE, "flag"), (LEASE, "text"), (USERS, "view")), "need"),
    Rule("OPS", "平台操作权限", 146, USERS, "can_ops", ((USERS, "listing"),)),
    Rule("TARGET", "Colab 目标档位与规格", 228, MODEL, "normalize_colab_targets", (
        (OWNERSHIP, "COLAB_ACCEL_SPECS"), (MODEL, "colab_tier_key"),
        ("labmon/colab_host.py", "build_colab_new_argv")), "COLAB_ACCEL_SPECS", OWNERSHIP),
    Rule("ENDED_VIEW", "已结束实例可见范围", 180, USERS, "_ended_view", (
        ("labmon/colab_pool/drive_plan.py", "attach_history"),)),
    Rule("FENCE", "个人目录围栏", 193, STORAGE, "project_dirs", companion="project_fence", implementations=("_expand_user_prefix", "project_dirs.prefix", "_inside")),
)


# 保留字符偏移。模板静态段与表达式交替扫描，表达式内的对象和嵌套模板各自配平。
_JS_TOKEN = re.compile(
    r"""(?<=[\w$)\].])\[\s*["'](?P<key>\w+)["']\s*\]|"""
    r'''//[^\n]*|/\*.*?\*/|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"'''
    r"""|(?<=[=(,:!])\s*/(?![/*])(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n\[])+/[a-z]*|[`{}]""",
    re.S,
)
_TEMPLATE = re.compile(r"\\.|`|\$\{", re.S)


def _js_code(src):
    out, depth, pos = [], [], 0
    while pos < len(src):
        static = bool(depth) and depth[-1] == 0
        m = (_TEMPLATE if static else _JS_TOKEN).search(src, pos)
        end = m.start() if m else len(src)
        out.append(" " * (end - pos) if static else src[pos:end])
        if not m:
            break
        tok = m[0]
        pos = m.end()
        if not static and m["key"]:
            out.append(("." + m["key"]).ljust(len(tok)))
            continue
        if tok == "`":
            if static:
                depth.pop()
            else:
                depth.append(0)
        elif tok == "${":
            depth[-1] = 1
        elif tok in ("{", "}"):
            if depth:
                depth[-1] += 1 if tok == "{" else -1
            if not depth or depth[-1]:
                out.append(tok)
                continue
        out.append(" " * len(tok))
    return "".join(out)


# 只将具名声明和赋值给变量的箭头函数作为独立作用域，匿名回调归所属函数。
_JS_SCOPE = re.compile(
    r"\bfunction\s+([$\w]+)\s*\([^;]*?\)\s*\{"
    r"|\b(?:const|let|var)\s+([$\w]+)\s*=\s*(?:async\s+)?(?:\([^;()]*\)|[$\w]+)\s*=>\s*\{?"
    r"|[{};]"
)


def _js_scopes(code):
    """按真实结束括号切分，内层具名函数不继承外层豁免。"""
    stack = [("<顶层>", 0, "", 0, [])]
    depth = 0
    for m in _JS_SCOPE.finditer(code):
        name = m[1] or m[2]
        if name:
            close = "}" if m[0].endswith("{") else ";"
            if len(stack) > 1:
                name = stack[-1][0] + "." + name
            stack[-1][-1].append((m.start(), m.end()))
            stack.append((name, m.end(), close, depth, []))
            depth += close == "}"
            continue
        depth += (m[0] == "{") - (m[0] == "}")
        func, start, close, level, children = stack[-1]
        if m[0] == close and depth == level:
            stack.pop()
            yield func, start, m.start(), children
            stack[-1][-1].append((start, m.end()))
    for func, start, _, _, children in stack:
        yield func, start, len(code), children


def _js_hits(body):
    # 单独展示余卡、按卡缩写型号、读取其他业务的 reason 均不构成重复投影。
    patterns = {
        "SUPPLY": r"\.\s*(?:supply_alert|grab_attention)\b",
        "ENDED": r"\.\s*(?:release_reason\b|releas(?:ing|ed)\s*\?(?![.?]))",
        "MAINT": r"\.\s*(?:maintenance|reboot_risk)\b",
        "DRIVE_SETUP": r"\.\s*drive_(?:share_protocol|scope_level|setup_code|share_ready|sync_ready)\b",
        "DRIVE_SHARE": r"\b(?:grant_failed|revoke_failed|needs_email)\s*:|\.drive_share\??\.state\b",
    }
    if ".ephemeral_ended" in body or (".outcome" in body and ".reason" in body):
        patterns["ENDED"] += r"|\.\s*(?:outcome|reason)\b"
    if re.search(r"\.\s*(?:error_code|folder_id|webViewLink)\b", body):
        patterns["DRIVE_SHARE"] += r"|\.\s*can_retry\b"
    if re.search(r"\bpoolSchedFreeGpus\s*\(|\.\s*(?:sched_free_gpus|free_gpus|next_free_ts|backlog)\b", body):
        patterns["LOAD"] = r"\.\s*shareable_cards\b"
    if ".next_free_ts" in body and (".drain_ts" in body or ".sched_free_gpus" in body):
        patterns["LOAD"] = r"\.next_free_ts\b"
    if re.search(r"\.\s*set\s*\(|\]\s*(?:\+\+|\+=)|\[gpuShortName\(|\.map\(gpuShortName\)\.join\(", body):
        patterns["GPU"] = r"\bgpuShortName\b"
    for key, pattern in patterns.items():
        if m := re.search(pattern, body):
            yield key, m.start()


def _scan_js(src):
    code = _js_code(src)
    definitions, hits = [], []
    for func, start, end, children in _js_scopes(code):
        body = code[start:end]
        if children:
            parts, pos = [], start
            for a, b in children:
                parts.extend((code[pos:a], " " * (b - a)))
                pos = b
            body = "".join(parts) + code[pos:end]
        if func != "<顶层>":
            definitions.append(func)
        for key, offset in _js_hits(body):
            hits.append((key, func, src.count("\n", 0, start + offset) + 1))
    return definitions, hits


def _literal(node):
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _field(node):
    """只取读取，排除字典组装、赋值、导入与注释。"""
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        return _literal(node.slice)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and node.args:
        return _literal(node.args[0])
    if isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
        return node.attr
    return None


def _name(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _py_hit(node, accels, in_func):
    field = _field(node)
    if field == "ephemeral_ended":
        return "ENDED_VIEW"
    if field == "public_ops":
        return "OPS"
    if isinstance(node, ast.Compare):
        operands = (node.left, *node.comparators)
        if any(_field(x) == "role" for x in operands) and any(_literal(x) in ("primary", "standby") for x in operands):
            return "LEASE"
        # 模块顶层也会从规格派生档位键，函数里的单规格分支才是目标判定。
        if in_func and any(_name(x) == "SINGLE_SHAPE_ACCELS" for x in node.comparators):
            return "TARGET"
    if isinstance(node, ast.Dict) and len(accels.intersection(map(_literal, node.keys))) >= 2:
        return "TARGET"
    if isinstance(node, ast.Call):
        fn = _name(node.func)
        if fn in ("startswith", "path_under") and any(_field(n) == "user_root_prefix" for n in ast.walk(node)):
            return "FENCE"
        if fn in ("_expand_user_prefix", "_tilde_prefix_ok"):
            return "FENCE"
        if fn == "replace" and node.args and _literal(node.args[0]) in ("{user}", "{user_lower}"):
            return "FENCE"
    if isinstance(node, (ast.For, ast.ListComp)):
        source = node.iter if isinstance(node, ast.For) else node.generators[0].iter
        if any(isinstance(n, ast.Name) and n.id in ("targets", "raw_targets") for n in ast.walk(source)):
            # 同时解析机型、内存档并规范机型名。纯展示、按档筛选仍可读取字段。
            if {"accel", "high_mem"} <= {_field(n) for n in ast.walk(node)} and any(
                isinstance(n, ast.Call) and _name(n.func) in ("upper", "lower", "casefold") for n in ast.walk(node)
            ):
                return "TARGET"
    if isinstance(node, ast.JoinedStr):
        path = "".join(_literal(v) or "{}" for v in node.values)
        if "users/{}/projects" in path:
            return "FENCE"
    return None


def _assigned(node):
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        return node.targets[0].id if isinstance(node.targets[0], ast.Name) else None
    if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
        return _name(node.target)
    return None


@cache
def _accelerators():
    if not (ROOT / OWNERSHIP).is_file():
        return frozenset()
    for node in SCAN.parse_ast(ROOT, OWNERSHIP).body:
        if _assigned(node) == "COLAB_ACCEL_SPECS" and isinstance(node.value, ast.Dict):
            return frozenset(filter(None, map(_literal, node.value.keys)))
    return frozenset()


def _candidate_lines(src):
    """按特征词跳过无关文件和顶层语句，具体语义只由 AST 判定。"""
    patterns = {
        "public_ops": r"""(?:\.\s*|["'])public_ops\b""",
        "ephemeral_ended": r"""(?:\.\s*|["'])ephemeral_ended\b""",
        "SINGLE_SHAPE_ACCELS": "SINGLE_SHAPE_ACCELS",
        "_expand_user_prefix": "_expand_user_prefix",
        "_tilde_prefix_ok": "_tilde_prefix_ok",
        "{user": r"""replace\s*\(\s*["']\{user(?:_lower)?\}""",
        "users/{": r"users/\{[^}]*\}/projects",
        "user_root_prefix": r"(?:startswith|path_under)\s*\([^)]*user_root_prefix",
        "role": r"""(?:["']role["']|\.role)[^;\n]*\s*[!=]=\s*["'](?:primary|standby)["']|["'](?:primary|standby)["']\s*[!=]=""",
    }
    if "high_mem" in src and "accel" in src:
        patterns["targets"] = r"\bfor\s+[\w, ()]+\s+in\s+(?:enumerate\s*\(\s*)?(?:raw_)?targets\b"
    # 规格名由真实表派生，只有出现至少两种键才可能是另一份表。
    keys = [q + name + q for name in _accelerators() for q in ("'", '"') if q + name + q in src]
    if len(keys) >= 2:
        spec_keys = {key: re.escape(key) + r"\s*:" for key in keys}
        if sum(bool(re.search(rx, src)) for rx in spec_keys.values()) >= 2:
            patterns.update(spec_keys)
    return {src.count("\n", 0, m.start()) + 1 for word, pattern in patterns.items() if word in src
            for m in re.finditer(pattern, src)}


def _scan_py(tree, lines):
    definitions, hits = [], []
    accels = _accelerators()

    def walk(node, scope, in_func=False):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            scope = f"{scope}.{node.name}" if scope else node.name
            if not isinstance(node, ast.ClassDef):
                in_func = True
                definitions.append(scope)
        if key := _py_hit(node, accels, in_func):
            hits.append((key, scope or "<顶层>", node.lineno))
        for child in ast.iter_child_nodes(node):
            walk(child, scope, in_func)

    for node in tree.body:
        name = _assigned(node)
        if name == "COLAB_ACCEL_SPECS" and isinstance(node.value, ast.Dict):
            definitions.append(name)
        else:
            name = ""
        if any(node.lineno <= line <= node.end_lineno for line in lines):
            walk(node, name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            definitions.append(node.name)
    return definitions, hits


def _scan(rel, src, *, repo=False):
    if rel.endswith(".js"):
        return _scan_js(src)
    lines = _candidate_lines(src)
    if not lines:
        return [], []
    return _scan_py(SCAN.parse_ast(ROOT, rel) if repo else ast.parse(src), lines)


@cache
def _repository():
    definitions, hits = {}, []
    for _, rel in SCAN.iter_files(ROOT, "labmon", (".py", ".js")):
        if rel.endswith(".js") and rel != COMMON and not rel.startswith(JS):
            continue
        defs, found = _scan(rel, SCAN.read_text(ROOT, rel), repo=True)
        definitions[rel] = defs
        hits.extend((key, rel, func, line) for key, func, line in found)
    return definitions, hits


def _violations(hits):
    rules = {r.id: r for r in RULES}
    errors = []
    for key, rel, func, line in hits:
        rule = rules[key]
        if (rel, func) not in rule.allowed:
            entry = rule.func + (f" / {rule.companion}" if rule.companion else "")
            errors.append(f"[{key}] {rule.concept} / {rel}:{line} {func} / "
                          f"应复用 {entry}（{rule.file}，docs/concepts.md 第 {rule.row} 条）")
    return errors


class SingleSourceContractTest(SmallTest):
    def test_unique_rules_and_real_definitions(self):
        self.assertEqual(len(RULES), len({r.id for r in RULES}))
        definitions, _ = _repository()
        rows = SCAN.read_text(ROOT, "docs/concepts.md").splitlines()
        for rule in RULES:
            with self.subTest(rule=rule.id):
                self.assertIn(rule.file, definitions)
                row = next((s for s in rows if s.startswith(f"| {rule.row} |")), "")
                for rel, name in ((rule.file, rule.func), (rule.companion_file or rule.file, rule.companion)):
                    if name:
                        self.assertEqual(definitions[rel].count(name), 1, f"{rel} 缺少或重复定义 {name}")
                        self.assertIn(name, row)
        # need 只调用公开入口，不给它任何底层字段豁免。核实写门自身仍有拒绝分支。
        need = next(n for n in SCAN.parse_ast(ROOT, LEASE).body if isinstance(n, ast.FunctionDef) and n.name == "need")
        self.assertTrue(any(isinstance(n, ast.If) and any(isinstance(s, ast.Raise) for s in n.body)
                            and any(isinstance(c, ast.Call) and _name(c.func) == "primary" for c in ast.walk(n.test))
                            for n in need.body))

    def test_concepts_index_and_domain_docs_in_sync(self):
        main_path = ROOT / "docs" / "concepts.md"
        main_lines = main_path.read_text(encoding="utf-8").splitlines()
        idx_nums: list[int] = []
        idx_links: dict[int, tuple[str, str]] = {}
        for ln in main_lines:
            m = re.match(r"^\| (\d+) \|.*\| \[[^]]+\]\((concepts/[^)#]+\.md)#(c\d+)\) \|$", ln)
            if m:
                n = int(m.group(1))
                idx_nums.append(n)
                idx_links[n] = (m.group(2), m.group(3))
        self.assertEqual(len(idx_nums), len(set(idx_nums)), "docs/concepts.md 存在重复编号")
        dom_nums: list[int] = []
        dom_anchors: dict[str, set[str]] = {}
        for p in sorted((ROOT / "docs" / "concepts").glob("*.md")):
            rel = f"concepts/{p.name}"
            ids = re.findall(r'<a id="(c(\d+))"></a>', p.read_text(encoding="utf-8"))
            dom_anchors[rel] = {aid for aid, _ in ids}
            dom_nums.extend(int(num) for _, num in ids)
        self.assertEqual(len(dom_nums), len(set(dom_nums)), "docs/concepts/*.md 存在重复口径编号")
        self.assertEqual(set(idx_nums), set(dom_nums), "主索引编号与分域口径编号不一致")
        for n, (rel, aid) in idx_links.items():
            self.assertIn(aid, dom_anchors.get(rel, set()), f"第 {n} 条详情链接失效：{rel}#{aid}")

    def test_every_exception_still_matches(self):
        definitions, hits = _repository()
        seen = {(key, rel, func) for key, rel, func, _ in hits}
        for rule in RULES:
            for rel, func in sorted(rule.allowed):
                with self.subTest(rule=rule.id, file=rel, func=func):
                    self.assertEqual(definitions.get(rel, []).count(func), 1, "缺少或重复定义")
                    self.assertTrue((rule.id, rel, func) in seen, f"[{rule.id}] 无实际命中，请核对入口或移除例外 {rel} {func}")


# 反例均为表达式，可原样放进注释、静态文本与模板插值。
CASES = {
    "SUPPLY": ("p?.supply_alert || p.grab_attention?.paused_only", "colabSupplyMeta(p).level"),
    "ENDED": ("e.releasing ? e.error : e.release_reason", "ephEndedMeta(e).note"),
    "LOAD": ("poolSchedFreeGpus(p) || p.shareable_cards ? 1 : 0", "poolLoadSignal(p, now).level"),
    "MAINT": ("h.maintenance?.state || h.reboot_risk", "hostMaintState(h, now)?.label"),
    "DRIVE_SETUP": ("p.drive_share_ready && p.drive_scope_level", "colabDriveSetupMeta(p).ready"),
    "DRIVE_SHARE": ("d.can_retry && d.error_code", "colabDriveShareMeta(d).canRetry"),
    "GPU": ("counts.set(gpuShortName(g.name), n + 1)", "gpuModelSummary(gs)"),
    "LEASE": ('s.get("role") == "primary"', "lease.primary()"),
    "OPS": ('who.role == "admin" and u.get("public_ops")', "users.can_ops(who, entry)"),
    "TARGET": ('acc.upper() in SINGLE_SHAPE_ACCELS', "normalize_colab_targets(raw)"),
    "ENDED_VIEW": ('[x for x in snap["ephemeral_ended"] if x.get("project") in projects]', "_ended_view(snap, projects)"),
    "FENCE": ('cfg["user_root_prefix"].replace("{user}", who.name)', "queuectl.user_root_prefix_for(who)"),
}


class SingleSourceScannerTest(SmallTest):
    def test_duplicates_even_in_entry_file(self):
        self.assertEqual(set(CASES), {r.id for r in RULES})
        for rule in RULES:
            with self.subTest(rule=rule.id):
                bad, _ = CASES[rule.id]
                if rule.file.endswith(".js"):
                    src = f"function {rule.func}() {{}}\nfunction copy() {{ return {bad}; }}"
                else:
                    src = f"def {rule.func}(): pass\ndef copy(): return {bad}"
                _, hits = _scan(rule.file, src)
                self.assertEqual(hits, [(rule.id, "copy", 2)])
                for rel in (rule.file, "other" + Path(rule.file).suffix):
                    errors = _violations([(key, rel, name, line) for key, name, line in hits])
                    self.assertEqual(len(errors), 1)
                    for text in (f"[{rule.id}]", f"{rel}:2 copy", rule.func, rule.file):
                        self.assertIn(text, errors[0])

    def test_calls_and_non_code(self):
        for rule in RULES:
            with self.subTest(rule=rule.id):
                bad, good = CASES[rule.id]
                if rule.file.endswith(".js"):
                    src = f"""// function {rule.func}() {{ return {bad}; }}
/* {bad} */ const msg = '{bad}' + "{bad}" + `{bad}`;
function consumer() {{ return {good}; }}"""
                else:
                    src = f'# def {rule.func}(): return {bad}\nmsg = {bad!r}\ndef consumer(): return {good}'
                defs, hits = _scan(rule.file, src)
                self.assertNotIn(rule.func, defs)
                self.assertEqual(hits, [])

    def test_nested_template_and_scope_boundaries(self):
        src = """
function colabSupplyMeta() {
  const nested = p => `static p.supply_alert ${`inner ${({x: p?.grab_attention}).x}`}`;
}
const after = () => p.supply_alert;
"""
        _, hits = _scan_js(src)
        self.assertEqual(hits, [("SUPPLY", "colabSupplyMeta.nested", 3), ("SUPPLY", "after", 5)])

    def test_python_variants_and_nested_scope(self):
        for expr, key in (
            ('(s["role"]\n            != "standby")', "LEASE"),
            ('root.startswith(cfg.get("user_root_prefix"))', "FENCE"),
            ('[(t["accel"].upper(), bool(t["high_mem"])) for t in targets]', "TARGET"),
            ('{"T4": {}, "L4": {}}', "TARGET"),
        ):
            with self.subTest(expr=expr):
                self.assertEqual(_scan(MODEL, f"def copy():\n    return {expr}")[1], [(key, "copy", 2)])
        src = 'def can_ops():\n    def copy(): return u["public_ops"]'
        self.assertEqual(_scan(USERS, src)[1], [("OPS", "can_ops.copy", 2)])
        self.assertEqual(_scan(USERS, 'out["ephemeral_ended"] = _ended_view(snap, projects)')[1], [])
        self.assertEqual(_scan(MODEL, 'from .model import COLAB_ACCEL_SPECS')[0], [])

    def test_other_projection_shapes(self):
        for src, key in (
            ("D.ephemeral_ended.map(e => e.outcome || e.reason)", "ENDED"),
            ("p.next_free_ts && p.shareable_cards", "LOAD"),
            ("p.grab_attention?.paused_only", "SUPPLY"),
            ("p['supply_alert']", "SUPPLY"),
            ("member.drive_share?.state", "DRIVE_SHARE"),
        ):
            self.assertEqual(_scan_js(f"function copy() {{ return {src}; }}")[1], [(key, "copy", 1)])
        self.assertEqual(_scan_js("function ok() { return gpuShortName(g.name) || job.reason; }")[1], [])
        self.assertEqual(_scan_js("function ok() { xs[i] = gpuShortName(g.name); }")[1], [])


class SingleSourceRatchetTest(SmallTest):
    def test_no_duplicate_projections(self):
        errors = _violations(_repository()[1])
        self.assertFalse(errors, "\n".join(errors))
