"""labmon 函数增量复杂度门禁。用 --base 指定本地基准，缺失时只做自检与摘要。"""
from __future__ import annotations

import argparse
import ast
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import NamedTuple

ROOT = Path(__file__).resolve().parents[1]
if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))

from tools.gate_base import changed_sources, resolve_base
from tools.import_graph import scan_context


class Metrics(NamedTuple):
    cc: int
    cog: int
    depth: int
    lloc: int

    def complex(self) -> bool:
        return self.cc > 10 or self.cog > 15 or self.depth > 3

    def advisory(self) -> bool:
        return self.complex() or self.lloc > 80

    def over_limit(self) -> bool:
        return self.cc > 15 or self.cog > 25 or self.depth > 5 or (self.lloc > 150 and self.complex())


@dataclass(frozen=True)
class Exemption:
    rule: str  # new 或 growth
    file: str
    qualname: str
    maximum: Metrics
    reason: str
    owner: str
    expires: date


EXEMPTIONS: tuple[Exemption, ...] = ()


@dataclass(frozen=True)
class Function:
    line: int
    metrics: Metrics
    statements: tuple[str, ...]


_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
_BRANCHES = (ast.If, ast.IfExp, ast.For, ast.AsyncFor, ast.While, ast.ExceptHandler)
_COMPREHENSIONS = (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)


def _declaration(node: ast.AST) -> bool:
    """平铺常量表、纯类型声明及生成的字面量赋值不计行。调用与条件表达式仍计。"""
    if isinstance(node, ast.Expr):
        return isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    if not isinstance(node, (ast.Assign, ast.AnnAssign)):
        return False
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    if any(not isinstance(t, ast.Name) for t in targets):
        return False
    if node.value is None:
        return True
    return all(isinstance(n, (ast.Constant, ast.Tuple, ast.List, ast.Dict, ast.Set, ast.Load,
                              ast.UnaryOp, ast.UAdd, ast.USub)) for n in ast.walk(node.value))


def _statement(node: ast.AST) -> str:
    # 复合语句只取头，避免子句变更导致外层重复计入新增行。忽略排版及源码位置。
    parts = [type(node).__name__]
    for field, value in ast.iter_fields(node):
        if field in {"body", "orelse", "finalbody", "handlers", "cases"}:
            continue
        for item in value if isinstance(value, list) else [value]:
            parts.append(ast.dump(item) if isinstance(item, ast.AST) else repr(item))
    return "|".join(parts)


class _Meter:
    """仓库认知复杂度 v1，独立于 Sonar。决策加 1 和外层深度，短路每组加 1。
    CC 从 1 起，每个决策和短路点加 1。提前返回只计一条语句，elif 与 if 同层。
    """

    def __init__(self):
        self.cc = 1
        self.cog = self.depth = 0
        self.statements = []

    def branch(self, depth: int) -> int:
        self.cc += 1
        self.cog += depth + 1
        self.depth = max(self.depth, depth + 1)
        return depth + 1

    def walk(self, node: ast.AST, depth: int = 0) -> None:
        if isinstance(node, _SCOPES) or _declaration(node):
            return
        if isinstance(node, (ast.stmt, ast.ExceptHandler, ast.match_case)):
            self.statements.append(_statement(node))
        if isinstance(node, ast.BoolOp):
            self.cc += len(node.values) - 1
            self.cog += 1
        elif isinstance(node, ast.match_case):
            # 无守卫的通配或捕获等同于 else，不增加决策点。
            if node.guard or not (isinstance(node.pattern, ast.MatchAs) and node.pattern.pattern is None):
                depth = self.branch(depth)
        elif isinstance(node, _COMPREHENSIONS):
            self.comprehension(node, depth)
            return
        elif isinstance(node, _BRANCHES):
            depth = self.branch(depth)
        for child in ast.iter_child_nodes(node):
            same_level = (isinstance(node, ast.If) and isinstance(child, ast.If)
                          and child in node.orelse and child.col_offset == node.col_offset)
            self.walk(child, depth - int(same_level))

    def comprehension(self, node, depth: int) -> None:
        for gen in node.generators:
            self.walk(gen.iter, depth)
            depth = self.branch(depth)
            for condition in gen.ifs:
                self.walk(condition, depth)
                depth = self.branch(depth)
        if isinstance(node, ast.DictComp):
            self.walk(node.key, depth)
            self.walk(node.value, depth)
        else:
            self.walk(node.elt, depth)


def measure(source: str, filename: str = "<源码>") -> dict[str, Function]:
    """LLOC 按有效逻辑语句计，每个限定函数独立度量，同名定义按出现次序区分。"""
    result = {}

    def visit(node: ast.AST, prefix: str) -> None:
        if isinstance(node, _SCOPES):
            name = prefix + node.name
            qualname = name
            index = 1
            while qualname in result:
                index += 1
                qualname = f"{name}#{index}"
            prefix = qualname + "."
            if not isinstance(node, ast.ClassDef):
                meter = _Meter()
                for stmt in node.body:
                    meter.walk(stmt)
                metrics = Metrics(meter.cc, meter.cog, meter.depth, len(meter.statements))
                result[qualname] = Function(node.lineno, metrics, tuple(meter.statements))
        for child in ast.iter_child_nodes(node):
            if not isinstance(child, ast.expr):
                visit(child, prefix)

    visit(ast.parse(source, filename=filename), "")
    return result


def classify(current: Function, old: Function | None) -> tuple[str, str]:
    """返回阻断规则及提示。仅超过硬阈值的存量函数按增量判定，中间区间只提醒。"""
    m = current.metrics
    if not m.advisory():
        return "", ""
    if old is None:
        return ("new" if m.over_limit() else ""), "新函数"
    prev = old.metrics
    dc, dg = m.cc - prev.cc, m.cog - prev.cog
    added = (Counter(current.statements) - Counter(old.statements)).total()
    if not added and dc <= 0 and dg <= 0 and m.depth <= prev.depth and m.lloc <= prev.lloc:
        return "", ""
    delta = f"ΔCC={dc:+d} ΔCog={dg:+d} 嵌套变化={m.depth - prev.depth:+d} 新增有效行={added}"
    if m.over_limit() and (m.depth > prev.depth or dc >= 3 or dg >= 5):
        return "growth", delta
    if added <= 20 and m.depth <= prev.depth and dc <= 1 and dg <= 2:
        return "", "小修 " + delta
    return "", delta


def _index(sources):
    return {(rel, name): func for rel, src in sources.items() if src is not None
            for name, func in measure(src, rel).items()}


def _pairs(before, after):
    # 只转移已删除函数的一份历史，复制出来的第二份仍按新增检查。
    removed = defaultdict(list)
    for key in sorted(before.keys() - after.keys()):
        old = before[key]
        removed[old.metrics, old.statements].append(old)
    for key, func in sorted(after.items()):
        old = before.get(key)
        if old is None and (matches := removed.get((func.metrics, func.statements))):
            old = matches.pop()
        yield key, func, old


def _validate(exemptions, today):
    allowed = {}
    errors = []
    for ex in exemptions:
        key = ex.rule, ex.file, ex.qualname
        label = f"{ex.file}:{ex.qualname} [{ex.rule}]"
        if (ex.rule not in {"new", "growth"} or not ex.reason.strip() or not ex.owner.strip()
                or not ex.file.strip() or not ex.qualname.strip() or type(ex.expires) is not date
                or key in allowed or not isinstance(ex.maximum, Metrics)
                or any(type(n) is not int or n < 0 for n in ex.maximum)):
            errors.append(f"{label} 豁免字段无效或重复")
        elif ex.expires < today:
            errors.append(f"{label} 豁免已过期，请移除或拆分函数")
        else:
            allowed[key] = ex.maximum
    return allowed, errors


def _read_sources(root, paths):
    return {rel: (root / rel).read_text(encoding="utf-8") for rel in paths if (root / rel).is_file()}


def _exemption_error(label, func, maximum):
    if func is None:
        return f"{label} 目标文件或函数不存在，请清理失效豁免"
    if not func.metrics.over_limit():
        return f"{label} 已降至硬阈值内，请清理失效豁免"
    for field, value, cap in zip(Metrics._fields, func.metrics, maximum):
        if value > cap:
            return f"{label} {field}={value} 超出豁免上限 {cap}"
    return None


def compare(previous: dict[str, str | None] | None, sources: dict[str, str],
            exemptions: tuple[Exemption, ...] = (), *, today: date | None = None,
            root: Path | None = None) -> list[str]:
    allowed, errors = _validate(exemptions, today or date.today())
    if previous is None:
        count = warnings = 0
        current = {}
        targets = {(rel, name) for _, rel, name in allowed}
        for rel, src in sources.items():
            for name, func in measure(src, rel).items():
                count += 1
                warnings += int(func.metrics.advisory())
                if (rel, name) in targets:
                    current[rel, name] = func
        print(f"提示：无可用基准，仅自检 {count} 个函数，其中 {warnings} 个超过提示线")
    else:
        current = _index(sources)
        for (rel, name), func, old in _pairs(_index(previous), current):
            rule, reason = classify(func, old)
            if not reason:
                continue
            m = func.metrics
            label = f"{rel}:{func.line}:{name} CC={m.cc} Cog={m.cog} 嵌套={m.depth} LLOC={m.lloc}，{reason}"
            maximum = allowed.pop((rule, rel, name), None)
            if rule and maximum is None:
                errors.append(f"[{rule}] {label}。请提取独立分支或用提前返回降低嵌套")
            elif maximum and (error := _exemption_error(f"[{rule}] {label}", func, maximum)):
                errors.append(error)
            else:
                print(("限期豁免：" if rule else "提示：") + label)
        # 增量配对完成后再补读未变文件，避免把存量函数当作新增。
        if root is not None and allowed:
            missing = {rel for _, rel, _ in allowed} - previous.keys() - sources.keys()
            current.update(_index(_read_sources(root, missing)))
    for (rule, rel, name), maximum in allowed.items():
        if error := _exemption_error(f"{rel}:{name} [{rule}]", current.get((rel, name)), maximum):
            errors.append(error)
    return errors


def check(root: Path = ROOT, base_ref: str | None = None) -> list[str]:
    base = resolve_base(root, base_ref)
    previous = changed_sources(root, base) if base else None
    paths = previous if previous is not None else scan_context(root).files
    return compare(previous, _read_sources(root, paths), EXEMPTIONS, root=root)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", "--base-ref", help="本地可用的基准分支或提交")
    errors = check(base_ref=parser.parse_args().base)
    for error in errors:
        print(error, file=sys.stderr)
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
