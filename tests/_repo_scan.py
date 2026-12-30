"""全仓源码静态扫描共用只读缓存（Issue #969）。

供 test_suite_ratchet / test_utf8_encoding / test_caps_ratchet / test_alert_keys
共享文件列表、UTF-8 源码文本与去注释代码行。AST 只在调用方持有期间复用，
逐文件扫描时随用随放，避免把全仓语法树留到进程退出。
缓存按规范化后的 root 路径隔离，临时目录单测互不干扰。
"""
from __future__ import annotations

import ast
import gc
import io
import re
import tokenize
from pathlib import Path
from weakref import WeakValueDictionary

_FILES_CACHE: dict[tuple[Path, str, tuple[str, ...]], tuple[tuple[Path, str], ...]] = {}
_TEXT_CACHE: dict[tuple[Path, str], str] = {}
_AST_CACHE: WeakValueDictionary[tuple[Path, str], ast.Module] = WeakValueDictionary()
_CODE_LINES_CACHE: dict[tuple[Path, str], tuple[str, ...]] = {}


def clear_cache() -> None:
    """清空进程内只读扫描缓存（供单测显式重置）。"""
    _FILES_CACHE.clear()
    _TEXT_CACHE.clear()
    _AST_CACHE.clear()
    _CODE_LINES_CACHE.clear()


def _norm_root(root: Path) -> Path:
    return root.resolve()


def iter_files(root: Path, subdir: str, suffixes: tuple[str, ...] = (".py",)) -> tuple[tuple[Path, str], ...]:
    """递归列出 root/subdir 下指定后缀文件，返回排序后的 (绝对路径, 相对 POSIX 路径) 元组。"""
    nroot = _norm_root(root)
    key = (nroot, subdir, suffixes)
    cached = _FILES_CACHE.get(key)
    if cached is not None:
        return cached
    base = nroot / subdir
    if not base.exists():
        result: tuple[tuple[Path, str], ...] = ()
    else:
        pattern = f"*{suffixes[0]}" if len(suffixes) == 1 else "*"
        items: list[tuple[Path, str]] = []
        for p in sorted(base.rglob(pattern)):
            if "__pycache__" in p.parts:
                continue
            if p.is_file() and p.suffix in suffixes:
                items.append((p, p.relative_to(nroot).as_posix()))
        result = tuple(items)
    _FILES_CACHE[key] = result
    return result


def read_text(root: Path, rel: str) -> str:
    """按 UTF-8 读取并缓存 root/rel 文本内容。"""
    nroot = _norm_root(root)
    key = (nroot, rel)
    cached = _TEXT_CACHE.get(key)
    if cached is not None:
        return cached
    text = (nroot / rel).read_text(encoding="utf-8")
    _TEXT_CACHE[key] = text
    return text


def parse_ast(root: Path, rel: str) -> ast.Module:
    """解析并缓存 root/rel 的 Python AST。"""
    nroot = _norm_root(root)
    key = (nroot, rel)
    cached = _AST_CACHE.get(key)
    if cached is not None:
        return cached
    src = read_text(nroot, rel)
    # 解析期间新建的 AST 无环，避免逐文件重解析时反复扫描尚在构建的树。
    enabled = gc.isenabled()
    if enabled:
        gc.disable()
    try:
        tree = ast.parse(src, filename=rel)
    finally:
        if enabled:
            gc.enable()
    _AST_CACHE[key] = tree
    return tree


def py_code_lines(src: str, *, tree: ast.AST | None = None) -> list[str]:
    """剥离 Python 注释与模块/类/函数 docstring，保留真实代码行（供棘轮统计）。"""
    doc_lines: set[int] = set()
    try:
        parsed = tree if tree is not None else ast.parse(src)
        for node in ast.walk(parsed):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr):
                    val = node.body[0].value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        end = getattr(node.body[0], "end_lineno", node.body[0].lineno)
                        doc_lines.update(range(node.body[0].lineno, end + 1))
    except SyntaxError:
        pass

    comment_col: dict[int, int] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                lineno, col = tok.start
                if lineno not in comment_col or col < comment_col[lineno]:
                    comment_col[lineno] = col
    except tokenize.TokenError:
        pass

    out: list[str] = []
    for idx, line in enumerate(src.splitlines(), start=1):
        if idx in doc_lines:
            continue
        if idx in comment_col:
            line = line[:comment_col[idx]]
        if line.strip():
            out.append(line)
    return out


_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_JS_TOKEN_RE = re.compile(
    # 仅在表达式起点保护单行正则，字符类里的引号和斜杠不参与字符串、注释识别。
    r"""(?P<regex>(?:^|(?<=[(\[=,;!?&|])|(?<==>)|(?<=\breturn))[ \t]*/(?![*/])"""
    r"""(?:\\[^\r\n]|\[(?:\\[^\r\n]|[^\]\\\r\n])*\]|[^/\\\[\r\n])+/[dgimsuvy]*(?![\w$/*]))"""
    r"""|(?P<str>'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*"|`(?:\\.|[^`\\])*`)"""
    r"""|(?P<line>//[^\n]*)"""
    r"""|(?P<block>/\*.*?\*/)""",
    re.S,
)


def strip_js_html_comments(src: str, *, is_html: bool = False) -> str:
    """剥离 JS/HTML 注释（保留字符串字面量与换行），避免注释里的示例文本误报。"""
    if is_html:
        src = _HTML_COMMENT_RE.sub(lambda m: "\n" * m.group(0).count("\n"), src)

    def _repl(m: re.Match[str]) -> str:
        if m.group("str") is not None or m.group("regex") is not None:
            return m.group(0)
        if m.group("block") is not None:
            return "\n" * m.group(0).count("\n")
        return ""

    return _JS_TOKEN_RE.sub(_repl, src)


def code_lines(root: Path, rel: str) -> tuple[str, ...]:
    """返回并缓存 root/rel 剥离注释（及 Python docstring）后的非空代码行。"""
    nroot = _norm_root(root)
    key = (nroot, rel)
    cached = _CODE_LINES_CACHE.get(key)
    if cached is not None:
        return cached
    src = read_text(nroot, rel)
    suffix = Path(rel).suffix
    if suffix == ".py":
        tree = parse_ast(nroot, rel)
        lines = tuple(py_code_lines(src, tree=tree))
    else:
        cleaned = strip_js_html_comments(src, is_html=(suffix == ".html"))
        lines = tuple(ln for ln in cleaned.splitlines() if ln.strip())
    _CODE_LINES_CACHE[key] = lines
    return lines
