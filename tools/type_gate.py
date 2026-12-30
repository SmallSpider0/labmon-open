"""Python pyright 零新增类型报错棘轮与前端 checkJs 零报错硬门禁（Issue #1114，纯标准库）。

职责：
1. `pyright`：执行 `pyright -p pyrightconfig.json --outputjson`，将每条 error 诊断归约为
   行号无关、防跨函数/跨文件换位的指纹 `(file, scope, rule, message)` 多重集，
   与 `tests/pyright_budget.json` 基线逐项比对（只降不升，任何新增或换位错误即阻断）；
   支持 `--update` 仅在清理存量后刷新基线。
2. `checkjs`：执行 `tsc -p jsconfig.json --noEmit --pretty false`，0 报错硬阻断。
3. `all`：依次执行 `pyright` 与 `checkjs`，供本地一条命令复现 CI 类型门禁。
"""
from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests import run as runner  # noqa: E402
from tools.gate_base import base_text, resolve_base
from tools.local_slot_pool import acquire_cpu_slot, acquire_heavy_node_lock, lower_priority, node_env_with_heap_limit  # noqa: E402

DEFAULT_PYRIGHT_CONFIG = REPO_ROOT / "pyrightconfig.json"
DEFAULT_PYRIGHT_BUDGET = REPO_ROOT / "tests" / "pyright_budget.json"
DEFAULT_JSCONFIG = REPO_ROOT / "jsconfig.json"

# CI 锁定的工具版本，避免小版本静默升级造成诊断文案漂移误报
PINNED_PYRIGHT_VERSION = "1.1.414"
PINNED_TYPESCRIPT_VERSION = "7.0.2"

Fingerprint = tuple[str, str, str, str]  # (rel_path, scope, rule, message)


def _write_utf8_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


def resolve_scope_spans(path: Path) -> list[tuple[int, int, int, str]]:
    """解析 Python 源码，返回按区间跨度升序排列的 `(span, start_line, end_line, qualname)` 列表。"""
    try:
        src = path.read_text(encoding="utf-8")
        tree = ast.parse(src, filename=str(path))
    except (OSError, SyntaxError, ValueError):
        return []
    spans: list[tuple[int, int, int, str]] = []

    def _walk(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                qual = f"{prefix}.{child.name}" if prefix else child.name
                start = int(getattr(child, "lineno", 1))
                end = int(getattr(child, "end_lineno", start))
                spans.append((max(0, end - start), start, end, qual))
                _walk(child, qual)
            else:
                _walk(child, prefix)

    _walk(tree, "")
    spans.sort(key=lambda item: (item[0], item[1], item[3]))
    return spans


def lookup_scope(spans: Sequence[tuple[int, int, int, str]], lineno: int) -> str:
    """将 1-based 行号映射到最小外层作用域限定名，未落入任何类/函数则返回 `<module>`。"""
    for _span, start, end, qual in spans:
        if start <= lineno <= end:
            return qual
    return "<module>"


def normalize_rel_path(raw_file: str, repo_root: Path) -> str:
    """将 pyright 输出的文件路径规范化为相对仓库根的 POSIX 路径。"""
    root_res = repo_root.resolve()
    cand = Path(raw_file)
    if not cand.is_absolute():
        cand = root_res / cand
    try:
        return cand.resolve().relative_to(root_res).as_posix()
    except ValueError:
        return raw_file.replace("\\", "/")


def normalize_message(raw_message: str, repo_root: Path) -> str:
    """提取诊断首行摘要并脱敏替换仓库绝对路径，保证跨平台与公开仓零路径泄露。"""
    first = (raw_message or "").splitlines()[0].strip() if raw_message else ""
    if not first:
        return "<empty>"
    roots = {
        str(repo_root),
        str(repo_root.resolve()),
        repo_root.as_posix(),
        repo_root.resolve().as_posix(),
    }
    for prefix in sorted(roots, key=len, reverse=True):
        if prefix and prefix in first:
            first = first.replace(prefix, "<repo>")
    return first


def collect_pyright_fingerprints(
    payload: dict[str, Any],
    repo_root: Path = REPO_ROOT,
) -> tuple[Counter[Fingerprint], list[dict[str, Any]]]:
    """从 pyright `--outputjson` 载荷提取 error 级诊断的多重集指纹与带行号明细。"""
    diags = payload.get("generalDiagnostics")
    if not isinstance(diags, list):
        raise ValueError("pyright JSON 缺少有效的 generalDiagnostics 列表")
    span_cache: dict[str, list[tuple[int, int, int, str]]] = {}
    counts: Counter[Fingerprint] = Counter()
    details: list[dict[str, Any]] = []

    for item in diags:
        if not isinstance(item, dict):
            continue
        if str(item.get("severity", "")).lower() != "error":
            continue
        raw_file = str(item.get("file", ""))
        rel = normalize_rel_path(raw_file, repo_root)
        if rel not in span_cache:
            span_cache[rel] = resolve_scope_spans(repo_root / rel)
        rng = item.get("range")
        start_line = 0
        if isinstance(rng, dict) and isinstance(rng.get("start"), dict):
            try:
                start_line = int(rng["start"].get("line", 0))
            except (TypeError, ValueError):
                start_line = 0
        lineno = max(1, start_line + 1)
        scope = lookup_scope(span_cache[rel], lineno)
        rule = str(item.get("rule") or "<none>").strip() or "<none>"
        msg = normalize_message(str(item.get("message", "")), repo_root)
        fp: Fingerprint = (rel, scope, rule, msg)
        counts[fp] += 1
        details.append({
            "file": rel,
            "line": lineno,
            "scope": scope,
            "rule": rule,
            "message": msg,
        })
    return counts, details


def fingerprints_to_files_dict(counts: Counter[Fingerprint]) -> dict[str, list[dict[str, Any]]]:
    """将指纹多重集序列化为按文件与 `(scope, rule, message)` 稳定排序的字典。"""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (rel, scope, rule, msg), cnt in sorted(counts.items()):
        if cnt > 0:
            grouped[rel].append({
                "scope": scope,
                "rule": rule,
                "message": msg,
                "count": int(cnt),
            })
    return dict(sorted(grouped.items()))


def load_pyright_budget(path: Path = DEFAULT_PYRIGHT_BUDGET) -> tuple[Counter[Fingerprint], dict[str, Any]]:
    """读取并校验 pyright 存量基线文件，返回 `(指纹多重集, 原始顶层字典)`。"""
    return _parse_budget(path.read_text(encoding="utf-8"), path.name)


def _parse_budget(text: str, path: str) -> tuple[Counter[Fingerprint], dict[str, Any]]:
    raw = json.loads(text)
    if not isinstance(raw, dict) or not isinstance(raw.get("files"), dict):
        raise ValueError(f"pyright 基线格式错误：{path}")
    counts: Counter[Fingerprint] = Counter()
    for rel, entries in raw["files"].items():
        if not isinstance(rel, str) or not isinstance(entries, list):
            raise ValueError(f"pyright 基线文件项格式错误：{rel!r}")
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError(f"pyright 基线指纹条目格式错误：{rel}")
            scope = str(entry["scope"])
            rule = str(entry["rule"])
            msg = str(entry["message"])
            cnt = entry["count"]
            if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt <= 0:
                raise ValueError(f"pyright 基线计数非法：{rel} {scope} {cnt!r}")
            fp: Fingerprint = (rel, scope, rule, msg)
            if fp in counts:
                raise ValueError(f"pyright 基线存在重复指纹：{fp}")
            counts[fp] = cnt
    return counts, raw


def build_pyright_budget_payload(
    counts: Counter[Fingerprint],
    *,
    pyright_version: str = PINNED_PYRIGHT_VERSION,
    config_rel: str = "pyrightconfig.json",
) -> dict[str, Any]:
    """组装写入 `tests/pyright_budget.json` 的规范 JSON 结构。"""
    files = fingerprints_to_files_dict(counts)
    return {
        "_comment": (
            "pyright 零新增类型报错棘轮基线（Issue #1114）：按 (file, scope, rule, message) 多重集锁死存量，"
            "只降不升，禁止新增或跨作用域/换错误绕过；清理存量后可执行 "
            "python3.11 -I tools/type_gate.py pyright --update 刷新并核对 diff。"
        ),
        "pyright_version": pyright_version,
        "config": config_rel,
        "total_errors": int(sum(counts.values())),
        "unique_fingerprints": len(counts),
        "files": files,
    }


def _format_budget_json(payload: dict[str, Any]) -> str:
    """将基线序列化为标准 JSON，每条指纹单行呈现以保持文件紧凑、diff 清晰。"""
    lines = [
        "{",
        f'  "_comment": {json.dumps(payload["_comment"], ensure_ascii=False)},',
        f'  "pyright_version": {json.dumps(payload["pyright_version"], ensure_ascii=False)},',
        f'  "config": {json.dumps(payload["config"], ensure_ascii=False)},',
        f'  "total_errors": {int(payload["total_errors"])},',
        f'  "unique_fingerprints": {int(payload["unique_fingerprints"])},',
        '  "files": {',
    ]
    file_items = list(payload["files"].items())
    for f_idx, (rel, entries) in enumerate(file_items):
        lines.append(f"    {json.dumps(rel, ensure_ascii=False)}: [")
        for e_idx, entry in enumerate(entries):
            e_comma = "," if e_idx + 1 < len(entries) else ""
            lines.append(f"      {json.dumps(entry, ensure_ascii=False)}{e_comma}")
        f_comma = "," if f_idx + 1 < len(file_items) else ""
        lines.append(f"    ]{f_comma}")
    lines.extend(["  }", "}"])
    return "\n".join(lines) + "\n"


def write_pyright_budget(
    counts: Counter[Fingerprint],
    *,
    budget_path: Path = DEFAULT_PYRIGHT_BUDGET,
    pyright_version: str = PINNED_PYRIGHT_VERSION,
    config_rel: str = "pyrightconfig.json",
) -> dict[str, Any]:
    """写出规范化的 pyright 基线 JSON（UTF-8 LF）。"""
    payload = build_pyright_budget_payload(
        counts,
        pyright_version=pyright_version,
        config_rel=config_rel,
    )
    _write_utf8_lf(budget_path, _format_budget_json(payload))
    return payload


def compare_pyright_budget(
    actual: Counter[Fingerprint],
    budget: Counter[Fingerprint],
) -> dict[str, Any]:
    """比对实际 pyright 指纹多重集与基线，拦截任何新增、计数上升或换位置/换规则的错误。"""
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    for fp in sorted(set(actual) | set(budget)):
        a = int(actual.get(fp, 0))
        b = int(budget.get(fp, 0))
        rel, scope, rule, msg = fp
        if a > b:
            regressions.append({
                "file": rel,
                "scope": scope,
                "rule": rule,
                "message": msg,
                "actual": a,
                "budget": b,
                "added": a - b,
            })
        elif a < b:
            improvements.append({
                "file": rel,
                "scope": scope,
                "rule": rule,
                "message": msg,
                "actual": a,
                "budget": b,
                "reduced": b - a,
            })
    return {
        "ok": len(regressions) == 0,
        "total_actual": int(sum(actual.values())),
        "total_budget": int(sum(budget.values())),
        "regressions": regressions,
        "improvements": improvements,
    }


def resolve_pyright_command(pyright_bin: str | None = None) -> list[str] | None:
    """定位 `pyright` 可执行命令（优先显式路径或 PATH，其次当前 Python `-m pyright`）。"""
    if pyright_bin:
        return [pyright_bin]
    found = shutil.which("pyright")
    if found:
        return [found]
    if importlib.util.find_spec("pyright") is not None:
        return [sys.executable, "-m", "pyright"]
    return None


def _native_tsc(exe: str) -> bool:
    """锁定的 TypeScript 7 包只用 Node 启动原生编译器。未知安装仍走重型 Node 锁。"""
    try:
        package = Path(exe).resolve().parent.parent / "package.json"
        meta = json.loads(package.read_text(encoding="utf-8"))
        return isinstance(meta, dict) and meta.get("name") == "typescript" and meta.get("version") == PINNED_TYPESCRIPT_VERSION
    except (OSError, ValueError):
        return False


def _run_type_command(cmd: list[str], repo_root: Path, timeout_s: int) -> subprocess.CompletedProcess[str]:
    lower_priority()
    lock = acquire_cpu_slot if "--noEmit" in cmd and _native_tsc(cmd[0]) else acquire_heavy_node_lock
    start = time.monotonic()
    with lock():
        acquired = time.monotonic()
        proc = runner.run_captured_tree(
            cmd, cwd=str(repo_root), env=node_env_with_heap_limit(os.environ),
            text=True, encoding="utf-8", errors="replace", timeout=timeout_s,
        )
        if acquired - start >= 0.1:
            print(f"类型检查排队 {acquired-start:.2f}s，执行 {time.monotonic()-acquired:.2f}s", file=sys.stderr)
        return proc


def run_pyright_json(
    config_path: Path = DEFAULT_PYRIGHT_CONFIG,
    *,
    repo_root: Path = REPO_ROOT,
    pyright_bin: str | None = None,
    timeout_s: int = 180,
) -> tuple[int, dict[str, Any] | None, str]:
    """执行 `pyright -p <config> --outputjson` 并解析 JSON 载荷。

    返回 `(status_code, payload_or_none, error_msg)`：
    - status_code == 0 表示成功获取 JSON（不代表 0 报错，具体报错数见 payload）；
    - status_code == 2 表示缺少 pyright 可执行文件；
    - status_code == 1 表示执行失败、超时或返回异常退出码/非法 JSON。
    """
    cmd_prefix = resolve_pyright_command(pyright_bin)
    if not cmd_prefix:
        return 2, None, (
            f"未找到 pyright 可执行文件（推荐安装：python -m pip install pyright=={PINNED_PYRIGHT_VERSION}）"
        )
    cmd = [*cmd_prefix, "-p", str(config_path), "--outputjson"]
    try:
        proc = _run_type_command(cmd, repo_root, timeout_s)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, None, f"执行 pyright 失败：{exc}"

    # pyright 约定：0=无错误，1=有类型错误，其他返回码（如 2/3/4）代表配置或运行时致命错误
    if proc.returncode not in (0, 1):
        detail = (proc.stderr or proc.stdout or "").strip()
        return 1, None, f"pyright 异常退出（exit={proc.returncode}）：{detail}"
    try:
        payload = json.loads(proc.stdout)
    except ValueError as exc:
        detail = (proc.stderr or proc.stdout or "").strip()[:400]
        return 1, None, f"解析 pyright --outputjson 输出失败：{exc}（输出片段：{detail}）"
    if not isinstance(payload, dict):
        return 1, None, "pyright JSON 顶层必须是对象"
    return 0, payload, ""


def format_pyright_report(
    result: dict[str, Any],
    *,
    details: Sequence[dict[str, Any]] = (),
    pyright_version: str = "",
) -> str:
    """生成清晰的中文终端报告。"""
    ver_tag = f"（pyright {pyright_version}）" if pyright_version else ""
    lines_by_fp: dict[Fingerprint, list[int]] = defaultdict(list)
    for item in details:
        fp: Fingerprint = (item["file"], item["scope"], item["rule"], item["message"])
        lines_by_fp[fp].append(int(item["line"]))

    if result["ok"]:
        reduced = sum(int(x["reduced"]) for x in result["improvements"])
        msg = (
            f"[pyright 门禁通过]{ver_tag} 实际错误 {result['total_actual']} <= "
            f"基线 {result['total_budget']}（新增 0 条）"
        )
        if reduced > 0:
            msg += (
                f"；已清理 {reduced} 条存量错误，可执行 "
                "`python3.11 -I tools/type_gate.py pyright --update` 收紧基线。"
            )
        return msg + "\n"

    added_total = sum(int(x["added"]) for x in result["regressions"])
    out = [
        f"[pyright 门禁拦截]{ver_tag} 检测到 {added_total} 条新增/换位类型错误"
        f"（实际 {result['total_actual']}，基线 {result['total_budget']}）："
    ]
    for reg in result["regressions"]:
        fp = (reg["file"], reg["scope"], reg["rule"], reg["message"])
        lns = sorted(lines_by_fp.get(fp, []))
        loc = f":{','.join(str(x) for x in lns[:5])}" if lns else ""
        out.append(
            f"  - {reg['file']}{loc} [{reg['scope']}] ({reg['rule']}) "
            f"实际 {reg['actual']} > 基线 {reg['budget']}: {reg['message']}"
        )
    return "\n".join(out) + "\n"


def run_checkjs_gate(
    config_path: Path = DEFAULT_JSCONFIG,
    *,
    repo_root: Path = REPO_ROOT,
    tsc_bin: str | None = None,
    timeout_s: int = 120,
) -> tuple[int, str]:
    """执行前端 `tsc -p jsconfig.json --noEmit --pretty false` 零报错硬门禁。"""
    exe = tsc_bin or shutil.which("tsc")
    if not exe:
        return 2, (
            f"[checkJs 门禁失败] 未找到 tsc 可执行文件"
            f"（推荐安装：npm install -g typescript@{PINNED_TYPESCRIPT_VERSION}）\n"
        )
    if not config_path.is_file():
        return 1, f"[checkJs 门禁失败] 缺少配置文件：{config_path}\n"
    cmd = [exe, "-p", str(config_path), "--noEmit", "--pretty", "false"]
    try:
        proc = _run_type_command(cmd, repo_root, timeout_s)
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, f"[checkJs 门禁失败] 执行 tsc 异常：{exc}\n"

    combined = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode == 0:
        return 0, f"[checkJs 门禁通过] {config_path.name} 零类型报错。\n"
    return 1, f"[checkJs 门禁拦截] {config_path.name} 检测到类型报错（exit={proc.returncode}）：\n{combined}\n"


def _functions(source: str) -> dict[str, str]:
    """限定名与函数语法树。文件拆包时只搬运完整、唯一匹配的旧指纹。"""
    scopes = {}

    def visit(node, prefix):
        for child in ast.iter_child_nodes(node):
            path = prefix
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                path += child.name + "."
                if not isinstance(child, ast.ClassDef):
                    scopes[path[:-1]] = ast.dump(child)
            visit(child, path)

    visit(ast.parse(source), "")
    return scopes


def _package_moves(root, base, old, new, previous):
    """原模块确已删除、同名子包全覆盖且旧函数一个不少，才按拆包处理。"""
    removed = old - new
    for rel in sorted(old - new):
        path = root / rel
        directory = path.with_suffix("")
        if path.exists() or not (directory / "__init__.py").is_file():
            continue
        files = {p.relative_to(root).as_posix() for p in directory.rglob("*.py")}
        if not files <= new - old:
            continue
        group = {p for p in removed if p == rel or p.startswith(str(Path(rel).with_suffix("")) + "_")}
        if any((root / p).exists() for p in group):
            continue
        before = {(p, s): body for p in group for s, body in _functions(base_text(root, base, p)).items()}
        after = {(p, s): body for p in files for s, body in _functions((root / p).read_text()).items()}
        def names(items):
            return Counter(s.split(".")[-1] for _, s in items)
        if not before or names(before) - names(after):
            continue
        removed -= group
        unique = Counter(before.values())
        destinations = {body: key for key, body in after.items()}
        counts = Counter(after.values())
        for fp, n in list(previous.items()):
            p, scope, rule, message = fp
            body = before.get((p, scope))
            if body and unique[body] == counts[body] == 1:
                target, dest = destinations[body]
                # 提取基类会改变 pyright 诊断中的所属类名。
                if "." in scope and "." in dest:
                    message = message.replace('"' + scope.split(".")[0] + '*"', '"' + dest.split(".")[0] + '*"')
                previous[target, dest, rule, message] += n
                del previous[fp]
    return removed


def baseline_errors(repo_root: Path, budget: Counter[Fingerprint], config_path: Path,
                    base_ref: str | None = None) -> list[str]:
    """与基准提交比较，防止提交代码时一并扩大预算或让已有模块退出检查。"""
    if not (repo_root / ".git").exists() and not base_ref:
        return []
    base = resolve_base(repo_root, base_ref)
    if not base:
        return []
    rel = "tests/pyright_budget.json"
    previous, _ = _parse_budget(base_text(repo_root, base, rel), rel)
    config = json.loads(config_path.read_text(encoding="utf-8"))
    old = json.loads(base_text(repo_root, base, "pyrightconfig.json"))
    errors = []
    removed = _package_moves(repo_root, base, set(old["include"]), set(config["include"]), previous)
    for item in compare_pyright_budget(budget, previous)["regressions"]:
        errors.append(f"预算扩大：{item['file']} [{item['scope']}] {item['rule']} +{item['added']}")
    for path in sorted(removed):
        errors.append(f"覆盖缩减：include 移除 {path}")
    for key in ("exclude", "ignore"):
        for pattern in sorted(set(config.get(key, [])) - set(old.get(key, []))):
            # 只检查已登记路径和祖先目录，不按配置中的通配符递归扫盘。
            patterns = {pattern, pattern.replace("**/", "")}
            if any(candidate.match(glob) for path in set(old["include"]) | set(config["include"])
                   for candidate in (Path(path), *Path(path).parents) for glob in patterns if glob):
                errors.append(f"覆盖缩减：{key} 新增 {pattern}")
    return errors


def check_pyright_gate(
    *,
    config_path: Path = DEFAULT_PYRIGHT_CONFIG,
    budget_path: Path = DEFAULT_PYRIGHT_BUDGET,
    repo_root: Path = REPO_ROOT,
    pyright_bin: str | None = None,
    from_json: Path | None = None,
    update: bool = False,
    base_ref: str | None = None,
) -> tuple[int, str]:
    """执行 pyright 零新增类型报错棘轮检查或刷新基线。"""
    if from_json is not None:
        try:
            payload = json.loads(from_json.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return 1, f"[pyright 门禁失败] 读取 JSON 失败（{from_json}）：{exc}\n"
        if not isinstance(payload, dict):
            return 1, f"[pyright 门禁失败] JSON 顶层必须为对象：{from_json}\n"
    else:
        rc, payload, err = run_pyright_json(config_path, repo_root=repo_root, pyright_bin=pyright_bin)
        if rc != 0 or payload is None:
            return rc, f"[pyright 门禁失败] {err}\n"

    try:
        actual, details = collect_pyright_fingerprints(payload, repo_root=repo_root)
    except ValueError as exc:
        return 1, f"[pyright 门禁失败] {exc}\n"

    ver = str(payload.get("version") or PINNED_PYRIGHT_VERSION)
    try:
        budget = actual if update else load_pyright_budget(budget_path)[0]
        errors = baseline_errors(repo_root, budget, config_path, base_ref)
    except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        return 1, f"[pyright 门禁失败] 读取基线失败：{exc}\n"
    if errors:
        return 1, "[pyright 门禁拦截] " + "\n".join(errors) + "\n"
    if update:
        try:
            cfg_rel = config_path.resolve().relative_to(repo_root.resolve()).as_posix()
        except ValueError:
            cfg_rel = config_path.name
        written = write_pyright_budget(
            actual,
            budget_path=budget_path,
            pyright_version=ver,
            config_rel=cfg_rel,
        )
        return 0, (
            f"已刷新 {budget_path.name}：pyright {ver}，"
            f"总计 {written['total_errors']} 条错误 / {written['unique_fingerprints']} 条唯一指纹"
            f"（涉及 {len(written['files'])} 个文件）。\n"
        )

    result = compare_pyright_budget(actual, budget)
    text = format_pyright_report(result, details=details, pyright_version=ver)
    return (0 if result["ok"] else 1), text


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tools/type_gate.py",
        description="labmon 类型门禁：pyright 零新增报错棘轮与前端 checkJs 零报错阻断",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_py = sub.add_parser("pyright", help="执行 pyright 零新增类型报错棘轮检查")
    p_py.add_argument("--config", default=str(DEFAULT_PYRIGHT_CONFIG), help="pyrightconfig.json 路径")
    p_py.add_argument("--budget", default=str(DEFAULT_PYRIGHT_BUDGET), help="基线 JSON 路径")
    p_py.add_argument("--from-json", default="", help="可选：直接从已有 pyright --outputjson 文件读取（测试/离线分析用）")
    p_py.add_argument("--update", action="store_true", help="刷新基线文件（清理存量后使用，提交前核对 diff 只降不升）")

    p_js = sub.add_parser("checkjs", help="执行前端 jsconfig.json checkJs 零报错阻断检查")
    p_js.add_argument("--config", default=str(DEFAULT_JSCONFIG), help="jsconfig.json 路径")

    p_all = sub.add_parser("all", help="依次执行 pyright 棘轮与前端 checkJs 零报错检查")
    p_all.add_argument("--pyright-config", default=str(DEFAULT_PYRIGHT_CONFIG), help="pyrightconfig.json 路径")
    p_all.add_argument("--pyright-budget", default=str(DEFAULT_PYRIGHT_BUDGET), help="pyright 基线路径")
    p_all.add_argument("--jsconfig", default=str(DEFAULT_JSCONFIG), help="jsconfig.json 路径")
    for cmd in (p_py, p_all):
        cmd.add_argument("--base", "--base-ref", help="本地可用的基准分支或提交")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    if args.cmd == "pyright":
        rc, text = check_pyright_gate(
            config_path=Path(args.config),
            budget_path=Path(args.budget),
            from_json=Path(args.from_json) if args.from_json else None,
            update=bool(args.update),
            base_ref=args.base,
        )
        stream = sys.stdout if rc == 0 else sys.stderr
        print(text, end="", file=stream)
        return rc

    if args.cmd == "checkjs":
        rc, text = run_checkjs_gate(config_path=Path(args.config))
        stream = sys.stdout if rc == 0 else sys.stderr
        print(text, end="", file=stream)
        return rc

    rc_py, text_py = check_pyright_gate(
        config_path=Path(args.pyright_config),
        budget_path=Path(args.pyright_budget),
        base_ref=args.base,
    )
    print(text_py, end="", file=(sys.stdout if rc_py == 0 else sys.stderr))
    rc_js, text_js = run_checkjs_gate(config_path=Path(args.jsconfig))
    print(text_js, end="", file=(sys.stdout if rc_js == 0 else sys.stderr))
    if rc_py != 0:
        return rc_py
    return rc_js


if __name__ == "__main__":
    raise SystemExit(main())
