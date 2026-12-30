"""部署（#164）：看板服务那份只放 main 的 checkout 收一个 git bundle、快进、按改动重启；本机部署脚本 tools/deploy.py 与服务端共用这里的判断。

- 哪些改动不用重启（is_doc）、服务日志里一次启动以来的异常（log_text、tracebacks、crash_errors）：脚本的本机模式读本机日志，
  远端模式经 GET /api/admin/deploy 读服务端算好的，同一份判断。
- POST /api/admin/deploy {"bundle": base64}（serve.Handler 调 apply）：管理员的 deploy 作用域、只在内网入口（serve.ROUTES）。
  checkout 要在 main、没有未提交的改动；平台操作在做、另一次部署在做时拒绝；bundle 校验后 git fetch，不是快进的拒绝，再 merge --ff-only。
  要重启的起一个线程：等平台操作做完（最多 IDLE_MAX_S）再 service.restart_later，交给服务管理重启。
- 在跑的代码是哪个提交（RUNNING：服务启动时 mark_start 记一次），GET /api/me 与 GET /api/admin/deploy 都报它。
"""
from __future__ import annotations

import base64
import binascii
import contextlib
import ctypes
import gc
import heapq
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from pathlib import Path
from types import FrameType
from typing import Callable, Iterator, Sequence, cast

from . import lease as LS
from . import service as S
from . import util

ROOT = Path(__file__).resolve().parent.parent      # 看板服务跑的那份 checkout
BRANCH = "main"
DOCS = ("docs/", "skills/", ".github/", "tests/", "tools/")    # 加上 *.md：看板服务与 worker 都不 import 它们，改了不用重启
WORKER = "labmon/labmon_worker.py"
WORKER_DIR = "labmon/worker/"
CLI_FILES = (
    "labmon/__main__.py",
    "labmon/client.py",
    "labmon/projsync.py",
    "labmon/dist.py",
    "labmon/labmon_ephemeral.py",
    "labmon/colab_launch.py",
    "labmon/colab_relay.py",
    "labmon/labmon_agent.py",
)
TELL_COMMITS_MAX = 5
IDLE_MAX_S = 1800        # 部署后等平台操作做完再重启，最多等这么久
IDLE_POLL_S = 5
RUNNING: dict = {"commit": None, "started": None}
RESTART: dict = {"at": None}     # 部署后安排了重启的时刻（_claim 记）：这之后平台操作不再开始（restarting）
RESTART_HOLD_S = 90              # 服务管理未执行时自动放开，不跨进程继承
_LOCK = threading.Lock()
_WORKER_OPS_LOCK = threading.Lock()
_WORKER_OPS: dict[tuple[str, str], int] = {}


class Refused(Exception):
    """不部署（回 409）：原因一句话。"""


def is_doc(f: str) -> bool:
    return f.endswith(".md") or f.startswith(DOCS)


def is_worker(f: str) -> bool:
    return f == WORKER or f.startswith(WORKER_DIR)


def is_page(f: str) -> bool:
    return (f.startswith("labmon/") and f.endswith((".html", ".js", ".css"))
            or f.startswith("labmon/locales/") and f.endswith(".json"))


def has_worker(files: list[str]) -> bool:
    return any(is_worker(f) for f in files)


def is_skill(f: str) -> bool:
    return f.startswith("skills/")


def is_cli(f: str) -> bool:
    return f in CLI_FILES


def has_skill(files: list[str]) -> bool:
    return any(is_skill(f) for f in files)


def has_cli(files: list[str]) -> bool:
    return any(is_cli(f) for f in files)


def should_notify(files: list[str]) -> bool:
    """本次部署是否包含值得通知实验会话的代码或 skill/CLI 改动（纯文档、测试、工具不骚扰）。"""
    return any(f.startswith("labmon/") or f.startswith("skills/") for f in files)


def tell_text(commit: str, commits: list[str], files: list[str], *,
              restart: bool | None = None, worker: bool | None = None) -> str:
    """拼出部署验收通过后经 records.tell 发给实验会话的中文提示。"""
    from . import dist as DI

    short = commit.strip()[:7]
    restarted = any(not is_doc(f) for f in files) if restart is None else bool(restart)
    wk = has_worker(files) if worker is None else bool(worker)
    parts = []
    if restarted:
        parts.append("已重启看板")
    if wk:
        parts.append("已更新 worker")
    if has_skill(files):
        parts.append("已更新 skill")
    if has_cli(files):
        parts.append("已更新 CLI（按需运行 labmon update）")
    scope = f"（{'、'.join(parts)}）" if parts else ""
    clean = [" ".join(c.split())[:100] for c in commits if isinstance(c, str) and c.strip()]
    summary = "；".join(clean[:TELL_COMMITS_MAX])
    if len(clean) > TELL_COMMITS_MAX:
        summary += f" 等共 {len(clean)} 条"
    base = f"看板已部署到 {short}{scope}：{summary}" if summary else f"看板已部署到 {short}{scope}"
    if (sf := DI.skill_files(files)):
        return f"{base}；skill 已更新（改了 {DI.skill_changes_text(sf)}），请重读对应文件"
    return base


def tell_sessions(commit: str, commits: Sequence[str] = (), files: Sequence[str] = (), *,
                  restart: bool | None = None, worker: bool | None = None,
                  projects: list[str] | None = None) -> dict:
    """部署验收通过后经 records.tell 通知未归档的活跃实验会话（#275）：仅主服务可写，可选 projects 定向过滤。"""
    from . import projects as PJ
    from . import records as RC

    LS.need("通知实验会话部署更新")
    active = PJ.project_ids()
    if projects is None:
        targets, skipped = list(active), []
    else:
        req = list(dict.fromkeys(p.strip() for p in projects if isinstance(p, str) and p.strip()))
        active_set = set(active)
        targets = [p for p in req if p in active_set]
        skipped = [p for p in req if p not in active_set]
    file_list = list(files)
    text = tell_text(commit, list(commits), file_list, restart=restart, worker=worker)
    quiet = not has_skill(file_list)
    for pid in targets:
        RC.tell(pid, "deploy", text, src="部署", quiet=quiet)
    msg = f"已通知 {len(targets)} 个活跃项目" + (f"（跳过 {len(skipped)} 个非活跃项目）" if skipped else "")
    return {"notified": targets, "skipped": skipped, "text": text, "msg": msg}


def git(*args: str, timeout: float = 120) -> str:
    r = subprocess.run(["git", "-C", str(ROOT), *args], capture_output=True, text=True, timeout=timeout)
    if r.returncode:
        last = (r.stderr or r.stdout).strip().splitlines()
        raise Refused(f"git {args[0]} 失败：{last[-1] if last else r.returncode}")
    return r.stdout.strip()


def head() -> str | None:
    try:
        return git("rev-parse", "HEAD")
    except (Refused, OSError):
        return None


def mark_start() -> None:
    """服务启动时记下在跑的代码（之后 checkout 再快进也不变，直到重启）。"""
    RUNNING.update(commit=head(), started=round(time.time()))


# ---------- 服务日志 ----------
_LOG_PREFIX = re.compile(r"^\[labmon\] (?:\d\d-\d\d \d\d:\d\d:\d\d )?", re.M)
_START = re.compile(_LOG_PREFIX.pattern + r"服务启动：.*\n?", re.M)
_CRASH = re.compile(r"\b(?:NameError|UnboundLocalError|ImportError|ModuleNotFoundError|SyntaxError|IndentationError|TabError)\b", re.ASCII)
_ECHO = re.compile(
    r"(?:定向提醒|命令行|部署通知|队列 API|推送了)（|(?:公告|会话消息|项目|账号|队列登记|调度|算力池|平台登记|平台纳管|外部主机)："
    r"|问题报告(?:处置|自动推进)：|(?:借用|续租|抢卡) \S+：指令 .*? → |(?:lan|public) \S+ \"(?:GET|POST) "
)


def last_start(text: str) -> int:
    """只认服务日志的启动记录头，提醒正文也可能引用启动日志。"""
    return max((m.end() for m in _START.finditer(text)), default=0)


def _runtime_lines(text: str) -> Iterator[str]:
    """人工正文可能有换行。按 service.log 的记录头切分，推送失败只保留失败原因。"""
    raw, *records = _LOG_PREFIX.split(text)
    for record in [*raw.splitlines(), *records]:
        if record.startswith("推送失败（"):
            record = record.partition("；消息：")[0]
        elif record.startswith("重跑已生效，审计写入失败"):
            record = record.partition("{")[0]
        if not _ECHO.match(record):
            yield from record.splitlines()


def crash_errors(text: str) -> Counter[str]:
    """日志或事件中只统计固定异常类型，不返回异常参数、消息或命令。"""
    if not _CRASH.search(text):
        return Counter()
    return Counter(name for line in _runtime_lines(text) for name in _CRASH.findall(line))


def log_text(off: int | None, log: Path | None = None) -> str:
    """服务日志：off 给了就是那个位置之后的（重启前记下的长度；文件变短说明轮转过，连 .1 一起）；
    没给就是最后一次「服务启动」那一行之后的。log 缺省 service.LOG。"""
    log = log or S.LOG
    rd = lambda p: p.read_bytes() if p.exists() else b""   # noqa: E731
    old, cur = rd(log.with_name(log.name + ".1")), rd(log)
    if off is not None:
        text = old[off:] + cur if len(cur) < off else cur[off:]
        return text.decode(errors="replace")
    text = (old + cur).decode(errors="replace")
    return text[last_start(text):]


def tracebacks(text: str) -> list[str]:
    """日志里每个 Traceback 的异常那一行。"""
    if "Traceback" not in text:
        return []
    lines, out = list(_runtime_lines(text)), []
    for i, line in enumerate(lines):
        if "Traceback (most recent call last)" not in line:
            continue
        exc = next((m.strip() for m in lines[i + 1:] if m.strip() and not m.startswith((" ", "\t"))
                    and not m.startswith(("Traceback", "During handling", "The above exception"))), "（没找到异常行）")
        out.append(exc[:160])
    return out


# ---------- 服务端 ----------
@contextlib.contextmanager
def track_worker_op(host: str, act: str) -> Iterator[None]:
    """登记在途同步 worker start/stop（#1584），与 _claim()/restart 双向互斥，防止重启腰斩推包或启停过程。"""
    key = (str(host or "—"), f"worker-{act}")
    with _WORKER_OPS_LOCK:
        if restarting():
            raise Refused("看板马上要重启，请稍后再启停 worker")
        _WORKER_OPS[key] = _WORKER_OPS.get(key, 0) + 1
    try:
        yield
    finally:
        with _WORKER_OPS_LOCK:
            left = _WORKER_OPS.get(key, 0) - 1
            if left > 0:
                _WORKER_OPS[key] = left
            else:
                _WORKER_OPS.pop(key, None)


def _worker_ops_busy() -> dict[str, str]:
    with _WORKER_OPS_LOCK:
        if not _WORKER_OPS:
            return {}
        out: dict[str, str] = {}
        for host, kind in _WORKER_OPS:
            out[host] = f"{out[host]}、{kind}" if host in out else kind
        return out


def busy() -> dict:
    from . import fleetops
    ops = fleetops.busy()
    wops = _worker_ops_busy()
    if not wops:
        return ops
    merged = dict(ops)
    for k, v in wops.items():
        merged[k] = f"{merged[k]}、{v}" if k in merged else v
    return merged


def status() -> dict:
    """GET /api/admin/deploy：代码、启动时刻、平台操作和本次启动以来的日志摘要。"""
    text = log_text(None)
    return {**RUNNING, "head": head(), "busy": busy(), "tracebacks": tracebacks(text), "crash_errors": crash_errors(text)}


# ---------- 按需进程自诊（#536，只读、零副作用）与 Linux glibc 低频内存回收（#884） ----------
DIAG_STACK_DEPTH = 4
DIAG_ROWS_TOP = 5
DIAG_TOP_FILES = 15
DIAG_ARENA_BYTES = 64 * 1024 * 1024  # 64 位 Linux glibc ptmalloc2 非主 arena 虚拟地址槽跨度（64 MiB）
TRIM_INTERVAL_S = 300.0              # Linux glibc malloc_trim(0) 周期节流间隔（秒）
TRIM_GC_RSS_MB = 256.0               # 进程 VmRSS 达到此软阈值（MiB）时，trim 前先执行一轮 gc.collect()
_TRIM_UNSET = object()
_TRIM_LOCK = threading.Lock()
_TRIM_FN: object = _TRIM_UNSET
_TRIM_STATE: dict = {
    "last_at": None,
    "last_wall": None,
    "calls": 0,
    "trimmed": 0,
    "gc_runs": 0,
    "last_released": None,
}


def _get_malloc_trim() -> Callable[[int], int] | None:
    """懒加载并缓存 Linux glibc libc.so.6 的 malloc_trim(size_t) -> int；非 Linux、musl 或缺符号返回 None。"""
    global _TRIM_FN
    if not sys.platform.startswith("linux"):
        return None
    with _TRIM_LOCK:
        if _TRIM_FN is not _TRIM_UNSET:
            return cast(Callable[[int], int] | None, _TRIM_FN)
        fn = None
        try:
            libc = ctypes.CDLL("libc.so.6")
            cand = getattr(libc, "malloc_trim", None)
            if cand is not None:
                cand.argtypes = [ctypes.c_size_t]
                cand.restype = ctypes.c_int
                fn = cand
        except (OSError, AttributeError, ValueError, TypeError):
            fn = None
        _TRIM_FN = fn
        return fn


def malloc_trim(pad: int = 0) -> bool:
    """Linux glibc malloc_trim(pad) 安全封装（唯一实现，#884）：归还空闲堆页返回 True，未归还或平台不支持/异常静默返回 False。"""
    fn = _get_malloc_trim()
    if fn is None:
        return False
    try:
        return bool(fn(max(0, int(pad))))
    except Exception:  # noqa: BLE001 — 跨平台与异常场景绝对零报错降级
        return False


def maybe_trim_memory(
    *,
    now: float | None = None,
    interval: float = TRIM_INTERVAL_S,
    gc_rss_mb: float | None = TRIM_GC_RSS_MB,
    force: bool = False,
) -> bool:
    """Linux glibc 低频安全内存回收（唯一实现，#884）：按单调时钟以 interval 节流，高水位时先 gc.collect() 再 malloc_trim(0)。"""
    if _get_malloc_trim() is None:
        return False
    t = time.monotonic() if now is None else float(now)
    with _TRIM_LOCK:
        last = _TRIM_STATE["last_at"]
        if not force and last is not None and 0.0 <= t - last < interval:
            return False
        _TRIM_STATE["last_at"] = t
    did_gc = False
    if gc_rss_mb is not None:
        rss = _rss_mb()
        if rss is not None and rss >= gc_rss_mb:
            gc.collect()
            did_gc = True
    released = malloc_trim(0)
    with _TRIM_LOCK:
        _TRIM_STATE["calls"] += 1
        if did_gc:
            _TRIM_STATE["gc_runs"] += 1
        if released:
            _TRIM_STATE["trimmed"] += 1
        _TRIM_STATE["last_released"] = released
        _TRIM_STATE["last_wall"] = round(time.time(), 2)
    return released


def _trim_diag() -> dict:
    """返回只读脱敏的 malloc_trim 运行态摘要（供 diag() 使用）。"""
    supported = _get_malloc_trim() is not None
    with _TRIM_LOCK:
        return {
            "supported": supported,
            "calls": _TRIM_STATE["calls"],
            "trimmed": _TRIM_STATE["trimmed"],
            "gc_runs": _TRIM_STATE["gc_runs"],
            "last_at": _TRIM_STATE["last_wall"],
            "last_released": _TRIM_STATE["last_released"],
        }


def _proc_status_mem(proc_status: Path = Path("/proc/self/status")) -> dict[str, float | None]:
    """Linux 读 /proc/self/status 的 VmRSS / RssAnon / RssFile（MiB，保留 2 位小数）；非 Linux 或读取失败返回 None。"""
    out: dict[str, float | None] = {"rss_mb": None, "rss_anon_mb": None, "rss_file_mb": None}
    key_map = {"VmRSS:": "rss_mb", "RssAnon:": "rss_anon_mb", "RssFile:": "rss_file_mb"}
    try:
        with proc_status.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                head = line.split(None, 2)
                if len(head) >= 2 and head[0] in key_map:
                    try:
                        out[key_map[head[0]]] = round(int(head[1]) / 1024.0, 2)
                    except ValueError:
                        out[key_map[head[0]]] = None
    except OSError:
        pass
    return out


def _rss_mb(proc_status: Path = Path("/proc/self/status")) -> float | None:
    """Linux 读 /proc/self/status 的 VmRSS（MiB，保留 2 位小数）；非 Linux 或读取失败返回 None。"""
    return _proc_status_mem(proc_status)["rss_mb"]


def _proc_smaps_arenas(proc_smaps: Path = Path("/proc/self/smaps")) -> dict[str, int | float | None]:
    """Linux 按需流式解析 /proc/self/smaps 的主堆 [heap] 与 64 MiB 对齐匿名 arena 摘要（全脱敏、零路径/地址）。"""
    empty: dict[str, int | float | None] = {
        "heap_mb": None,
        "arena_count": None,
        "arena_mb": None,
        "arena_dirty_mb": None,
    }
    arena_bytes = DIAG_ARENA_BYTES
    heap_kb = 0
    merged_count = 0
    merged_rss_kb = 0
    merged_dirty_kb = 0
    # slot_idx -> [vsize_bytes, has_rw, rss_kb, dirty_kb]
    slots: dict[int, list] = {}
    # 相邻满 64 MiB arena 与尾槽半段被内核合并为单条 rw-p VMA 时的延迟结算项：[tail_slot, full_slots, vlen, rss_kb, dirty_kb]
    spans: list[list] = []
    # 当前 VMA 分类：None（忽略）| "heap" | ("slot", slot_idx) | ("merged", n_slots) | ("span", span_idx)
    cur_kind: object = None
    try:
        with proc_smaps.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line:
                    continue
                if line.startswith("Rss:"):
                    if cur_kind is None:
                        continue
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    try:
                        kb = int(parts[1])
                    except ValueError:
                        continue
                    if cur_kind == "heap":
                        heap_kb += kb
                    elif cur_kind[0] == "slot":
                        slots[cur_kind[1]][2] += kb
                    elif cur_kind[0] == "span":
                        spans[cur_kind[1]][3] += kb
                    else:
                        merged_rss_kb += kb
                    continue
                if line.startswith("Private_Dirty:"):
                    if cur_kind is None or cur_kind == "heap":
                        continue
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    try:
                        kb = int(parts[1])
                    except ValueError:
                        continue
                    if cur_kind[0] == "slot":
                        slots[cur_kind[1]][3] += kb
                    elif cur_kind[0] == "span":
                        spans[cur_kind[1]][4] += kb
                    else:
                        merged_dirty_kb += kb
                    continue
                # 属性行前 20 字符含 ':' 且无 '-'，直接快速跳过；VMA 头行首字段形如 <hex>-<hex>
                head20 = line[:20]
                if ":" in head20 and "-" not in head20:
                    continue
                parts = line.split(None, 5)
                if len(parts) < 5 or ":" in parts[0] or "-" not in parts[0]:
                    continue
                a_s, _, b_s = parts[0].partition("-")
                try:
                    start = int(a_s, 16)
                    end = int(b_s, 16)
                except ValueError:
                    continue
                perms = parts[1]
                pathname = parts[5].strip() if len(parts) > 5 else ""
                if pathname == "[heap]":
                    cur_kind = "heap"
                    continue
                is_anon = (pathname == "" or pathname.startswith("[anon:")) and perms in ("rw-p", "---p")
                if not is_anon or end <= start:
                    cur_kind = None
                    continue
                vlen = end - start
                slot0 = start // arena_bytes
                slot1 = (end - 1) // arena_bytes
                if perms == "rw-p" and start % arena_bytes == 0 and end % arena_bytes == 0:
                    # 完整独占 1 个或多个 64 MiB 对齐槽（含内核合并的相邻满 arena）
                    n_slots = vlen // arena_bytes
                    merged_count += n_slots
                    cur_kind = ("merged", n_slots)
                elif slot0 == slot1:
                    entry = slots.get(slot0)
                    if entry is None:
                        entry = [0, False, 0, 0]
                        slots[slot0] = entry
                    entry[0] += vlen
                    if perms == "rw-p":
                        entry[1] = True
                    cur_kind = ("slot", slot0)
                elif perms == "rw-p" and start % arena_bytes == 0:
                    # 起点 64 MiB 对齐且跨入后续槽：前 slot1-slot0 个完整满槽 + 尾槽前半段（等待紧随的 ---p 补齐 64 MiB）
                    full_slots = slot1 - slot0
                    tail_len = end - slot1 * arena_bytes
                    merged_count += full_slots
                    entry = slots.get(slot1)
                    if entry is None:
                        entry = [0, False, 0, 0]
                        slots[slot1] = entry
                    entry[0] += tail_len
                    entry[1] = True
                    spans.append([slot1, full_slots, vlen, 0, 0])
                    cur_kind = ("span", len(spans) - 1)
                else:
                    cur_kind = None
    except OSError:
        return empty

    arena_count = merged_count
    arena_rss_kb = float(merged_rss_kb)
    arena_dirty_kb = float(merged_dirty_kb)
    full_tail_slots: set[int] = set()
    for sidx, (vsize, has_rw, rss_kb, dirty_kb) in slots.items():
        if vsize == arena_bytes and has_rw:
            arena_count += 1
            arena_rss_kb += rss_kb
            arena_dirty_kb += dirty_kb
            full_tail_slots.add(sidx)
    for tail_slot, full_slots, vlen, rss_kb, dirty_kb in spans:
        if tail_slot in full_tail_slots:
            arena_rss_kb += rss_kb
            arena_dirty_kb += dirty_kb
        else:
            frac = (full_slots * arena_bytes) / vlen
            arena_rss_kb += rss_kb * frac
            arena_dirty_kb += dirty_kb * frac
    return {
        "heap_mb": round(heap_kb / 1024.0, 2),
        "arena_count": arena_count,
        "arena_mb": round(arena_rss_kb / 1024.0, 2),
        "arena_dirty_mb": round(arena_dirty_kb / 1024.0, 2),
    }


def _thread_cpu_s(native_id: int | None, task_dir: Path = Path("/proc/self/task"), clk_tck: float | None = None) -> float | None:
    """Linux 读 /proc/self/task/<native_id>/stat 解析 utime+stime 换算累计 CPU 秒数；comm 含括号与空格须用 rfind(')') 定位。"""
    if native_id is None:
        return None
    if clk_tck is None:
        try:
            clk_tck = float(os.sysconf("SC_CLK_TCK"))
        except (AttributeError, OSError, ValueError):
            return None
    if clk_tck <= 0:
        return None
    try:
        raw = (task_dir / str(native_id) / "stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rp = raw.rfind(")")
    if rp < 0:
        return None
    rest = raw[rp + 1:].split()
    # 字段 1=pid, 2=(comm), rest[0]=字段 3(state), ..., rest[11]=字段 14(utime), rest[12]=字段 15(stime)
    if len(rest) <= 12:
        return None
    try:
        ticks = int(rest[11]) + int(rest[12])
    except ValueError:
        return None
    return round(ticks / clk_tck, 2)


def _stack_frames(frame: FrameType | None, depth: int = DIAG_STACK_DEPTH) -> list[str]:
    """提取栈顶最多 depth 帧（仅 basename:lineno funcname，绝不含局部变量或参数值）。"""
    out: list[str] = []
    cur = frame
    while cur is not None and len(out) < depth:
        code = cur.f_code
        out.append(f"{os.path.basename(code.co_filename)}:{cur.f_lineno} {code.co_name}")
        cur = cur.f_back
    return out


def _diag_threads(task_dir: Path = Path("/proc/self/task"), clk_tck: float | None = None) -> list[dict]:
    """枚举活跃 Python 线程，附栈顶摘要与 Linux 累计 CPU 秒数，按 cpu_s 降序排列。"""
    if clk_tck is None:
        try:
            clk_tck = float(os.sysconf("SC_CLK_TCK"))
        except (AttributeError, OSError, ValueError):
            clk_tck = None
    frames = sys._current_frames()
    rows: list[dict] = []
    try:
        for t in threading.enumerate():
            ident = t.ident
            nid = getattr(t, "native_id", None)
            rows.append({
                "name": t.name,
                "tid": nid if nid is not None else ident,
                "ident": ident,
                "daemon": bool(t.daemon),
                "cpu_s": _thread_cpu_s(nid, task_dir=task_dir, clk_tck=clk_tck),
                "stack": _stack_frames(frames.get(ident)) if ident is not None else [],
            })
    finally:
        del frames
    rows.sort(key=lambda r: (r["cpu_s"] is None, -(r["cpu_s"] or 0.0), r["name"]))
    return rows


def _rel_cache_name(key: str, root: Path) -> str:
    """缓存键路径脱敏：优先相对 state_root() 路径，否则仅保留文件名，绝不暴露宿主机绝对路径。"""
    p = Path(key)
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        pass
    try:
        return p.resolve().relative_to(root.resolve()).as_posix()
    except (OSError, ValueError):
        return p.name or key


def _packed_bytes(packed: object) -> int:
    if not isinstance(packed, tuple) or len(packed) < 2:
        return 0
    raw, gz = packed[0], packed[1]
    return (len(raw) if isinstance(raw, (bytes, bytearray)) else 0) + (len(gz) if isinstance(gz, (bytes, bytearray)) else 0)


def _diag_caches(root: Path) -> dict:
    """安全汇总进程内核心缓存的条目数与字节估算，以及 SQLite 混合存储摘要（仅持锁浅快照，绝不抛异常）。"""
    from . import disk as DK
    from . import state as ST
    from . import store as DB

    rows_info: dict = {"count": 0, "raw_bytes": 0, "top": []}
    try:
        with ST._ROWS_CACHE_LOCK:
            ritems = list(ST._ROWS_CACHE.items())
        parsed = []
        total_raw = 0
        for k, v in ritems:
            raw_b = int(v[0][2]) if isinstance(v, tuple) and len(v) >= 4 and isinstance(v[0], tuple) and len(v[0]) >= 3 else 0
            n_rows = len(v[3]) if isinstance(v, tuple) and len(v) >= 4 else 0
            total_raw += raw_b
            parsed.append((raw_b, n_rows, _rel_cache_name(str(k), root)))
        parsed.sort(key=lambda x: (-x[0], -x[1], x[2]))
        rows_info = {
            "count": len(ritems),
            "raw_bytes": total_raw,
            "top": [{"file": fn, "rows": nr, "raw_bytes": rb} for rb, nr, fn in parsed[:DIAG_ROWS_TOP]],
        }
    except Exception:  # noqa: BLE001
        pass

    snap_info: dict = {"count": 0, "raw_bytes": 0}
    try:
        with ST._SNAP_CACHE_LOCK:
            svals = list(ST._SNAP_CACHE.values())
        snap_info = {
            "count": len(svals),
            "raw_bytes": sum(int(v[0][2]) for v in svals if isinstance(v, tuple) and v and isinstance(v[0], tuple) and len(v[0]) >= 3),
        }
    except Exception:  # noqa: BLE001
        pass

    sqlite_info: DB.StoreStats = {"exists": False, "db_bytes": 0, "wal_bytes": 0, "journal_mode": None, "rows": {}, "event_kinds": {}, "event_kinds_total": 0}
    try:
        sqlite_info = DB.stats(root)
    except Exception:  # noqa: BLE001
        pass

    disk_info: dict = {"count": 0}
    try:
        with DK._VIEW_CACHE_LOCK:
            disk_info = {"count": len(DK._VIEW_CACHE)}
    except Exception:  # noqa: BLE001
        pass

    serve_names = (
        ("overview", "_OVERVIEW_CACHE"),
        ("proj_snap", "_PROJ_SNAP_CACHE"),
        ("html", "_HTML_CACHE"),
        ("records", "_RECORDS_CACHE"),
        ("events", "_EVENTS_RESP_CACHE"),
        ("host_series", "_HOST_SERIES_CACHE"),
        ("pool_series", "_POOL_SERIES_CACHE"),
        ("pool_queue", "_POOL_QUEUE_CACHE"),
        ("overview_occ", "_OVERVIEW_OCC_CACHE"),
        ("disk_detail", "_DISK_DETAIL_CACHE"),
    )
    serve_info: dict = {alias: {"count": 0, "bytes": 0} for alias, _ in serve_names}
    serve_total = 0
    try:
        from . import serve as SV
        with SV._RESP_CACHE_LOCK:
            snaps = {alias: list(getattr(SV, attr, {}).values()) for alias, attr in serve_names}
        for alias, vals in snaps.items():
            b = sum(_packed_bytes(value) for _, value in vals)
            serve_info[alias] = {"count": len(vals), "bytes": b}
            serve_total += b
    except Exception:  # noqa: BLE001
        pass
    serve_info["total_bytes"] = serve_total

    return {
        "rows": rows_info,
        "snap": snap_info,
        "sqlite": sqlite_info,
        "disk_view": disk_info,
        "serve": serve_info,
    }


def _top_files(root: Path, limit: int = DIAG_TOP_FILES) -> list[dict]:
    """只读遍历 state_root() 取前 limit 个最大文件（os.scandir，跳过符号链接与 *.lock，绝不读文件内容）。"""
    if not root.exists():
        return []
    found: list[tuple[int, str]] = []
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for ent in it:
                    try:
                        if ent.is_symlink():
                            continue
                        if ent.is_dir(follow_symlinks=False):
                            stack.append(Path(ent.path))
                        elif ent.is_file(follow_symlinks=False):
                            if ent.name.endswith(".lock"):
                                continue
                            sz = ent.stat(follow_symlinks=False).st_size
                            rel = os.path.relpath(ent.path, root).replace(os.sep, "/")
                            found.append((sz, rel))
                    except OSError:
                        continue
        except OSError:
            continue
    top = heapq.nsmallest(limit, found, key=lambda x: (-x[0], x[1]))
    return [{"path": rel, "mb": round(sz / 1048576, 2)} for sz, rel in top]


def diag() -> dict:
    """GET /api/admin/deploy?diag=1：按需返回轻量只读进程自诊（内存与 64 MiB arena 构成、线程栈与 CPU、进程内缓存、状态目录大文件）。"""
    from . import state as ST

    root = ST.state_root()
    mem = _proc_status_mem()
    arenas = _proc_smaps_arenas()
    raw_arena_max = os.environ.get("MALLOC_ARENA_MAX")
    arena_max = raw_arena_max.strip()[:32] if isinstance(raw_arena_max, str) and raw_arena_max.strip() else None
    return {
        "rss_mb": mem["rss_mb"],
        "rss_anon_mb": mem["rss_anon_mb"],
        "rss_file_mb": mem["rss_file_mb"],
        "heap_mb": arenas["heap_mb"],
        "arena_count": arenas["arena_count"],
        "arena_mb": arenas["arena_mb"],
        "arena_dirty_mb": arenas["arena_dirty_mb"],
        "malloc_arena_max": arena_max,
        "malloc_trim": _trim_diag(),
        "gc_counts": list(gc.get_count()),
        "threads": _diag_threads(),
        "caches": _diag_caches(root),
        "top_files": _top_files(root),
    }


def apply(b64: str) -> dict:
    """收一个 git bundle（base64）快进 checkout 的 main。返回 {old, new, commits, files, restart, worker, msg}；不部署抛 Refused。
    old 是改动的起点：在跑的代码（RUNNING，是新提交的祖先时），否则 checkout 原来的提交；bundle 里就是 checkout 现在的提交也照这样算，
    上次快进后没重启成的这次补上重启。"""
    if not isinstance(b64, str) or not b64:
        raise Refused("请求体要有 bundle（git bundle 的 base64）")
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise Refused("bundle 不是 base64") from None
    if not _LOCK.acquire(blocking=False):
        raise Refused("另一次部署正在做")
    try:
        if restarting():
            raise Refused("看板已安排重启")
        if (b := busy()):
            raise Refused("平台操作在做（" + "、".join(f"{k} {v}" for k, v in b.items()) + "）：做完再部署")
        if not (ROOT / ".git").exists():
            raise Refused(f"看板服务不是从 git checkout 跑的（{ROOT}）")
        if git("rev-parse", "--abbrev-ref", "HEAD") != BRANCH:
            raise Refused(f"看板服务的 checkout 不在 {BRANCH} 上（它只放 {BRANCH}）")
        if git("status", "--porcelain", "--untracked-files=no"):
            raise Refused("看板服务的 checkout 有没提交的改动（它只放 main）")
        old = git("rev-parse", "HEAD")
        with tempfile.TemporaryDirectory(prefix="labmon-deploy-") as td:
            f = Path(td) / "main.bundle"
            f.write_bytes(data)
            git("bundle", "verify", str(f))
            git("fetch", "--no-tags", str(f), BRANCH)
        new = git("rev-parse", "FETCH_HEAD")
        if new != old:
            if not _ancestor(old, new):
                raise Refused(f"不是快进：checkout 的 {old[:7]} 不在 bundle 的 {new[:7]} 的历史里（服务端的 main 有别处来的提交？）")
            git("merge", "--ff-only", new)
        # 改动按在跑的代码算：上次快进了、重启却没成（restart_later 失败、等平台操作等满）时 checkout 已是新的，在跑的还是旧的，这次补上
        run = RUNNING["commit"]
        base = run if run and run != old and _ancestor(run, old) and any(not is_doc(x) for x in git("diff", "--name-only", run, old).splitlines()) else old
        commits = git("log", "--oneline", "--no-decorate", f"{base}..{new}").splitlines() if base != new else []
        files = git("diff", "--name-only", base, new).splitlines() if base != new else []
    finally:
        _LOCK.release()
    restart = any(not is_doc(x) for x in files)
    if restart:
        threading.Thread(target=_restart, name="deploy-restart", daemon=True).start()
    msg = (f"快进到 {new[:7]}（{len(commits)} 个提交）" if new != old else
           f"checkout 已是 {new[:7]}，在跑的是 {base[:7]}（{len(commits)} 个提交没生效）" if base != new else "已是这个提交，没动")
    return {"old": base, "new": new, "commits": commits, "files": files, "restart": restart, "worker": has_worker(files),
            "msg": msg + ("，马上重启" if restart else "，不用重启" if commits else "")}


def _ancestor(a: str, b: str) -> bool:
    try:
        git("merge-base", "--is-ancestor", a, b)
        return True
    except Refused:
        return False


def restarting() -> bool:
    """已安排重启、还没重启：平台操作不再开始（fleetops.start 在 op.json 的锁里问它）。安排后 RESTART_HOLD_S 还没重启的不再挡。"""
    at = RESTART["at"]
    return at is not None and 0 <= util.monotonic() - at < RESTART_HOLD_S


def planned_restart() -> bool:
    """只认当前进程为本机登记的部署重启。主租约另在停机时核实。"""
    return restarting() and RESTART.get("pid") == os.getpid() and RESTART.get("holder") == LS.ident()


def _cancel(request_id: str | None) -> None:
    with _WORKER_OPS_LOCK:
        if RESTART.get("request_id") == request_id:
            RESTART.update(at=None, holder=None, pid=None, request_id=None)


def local_restart(action: str, request_id: str) -> None:
    """本机部署脚本调用服务管理器前登记，失败时只撤销同一次请求。"""
    if not isinstance(request_id, str) or not 1 <= len(request_id) <= 64:
        raise Refused("缺少有效的重启请求标识")
    if action == "cancel":
        return _cancel(request_id)
    if action != "prepare":
        raise Refused("重启动作应为 prepare 或 cancel")
    if not _LOCK.acquire(blocking=False):
        raise Refused("另一次部署正在做")
    try:
        if _claim(request_id):
            raise Refused("已有在途操作或已安排重启")
    finally:
        _LOCK.release()


def _claim(request_id: str | None = None) -> dict[str, str | None]:
    """在 op.json 与 _WORKER_OPS_LOCK 锁里（与 fleetops.start、track_worker_op 双向互斥）：
    平台操作与在途 worker 启停都没在做就记下要重启，返回空；在做就返回 {服务器: 操作}。"""
    from . import fleet as F
    from . import fleetops as FO

    def f(st: dict) -> dict[str, str | None]:
        with _WORKER_OPS_LOCK:
            if restarting():
                return {"—": "已安排重启"}
            b: dict[str, str | None] = {}
            if st.get("active") and FO._live(st):
                b = {i: st.get("kind") for i in st.get("ids") or []} or {"—": st.get("kind")}
            for host, kind in _WORKER_OPS:
                prev = b.get(host)
                b[host] = f"{prev}、{kind}" if prev else kind
            if b:
                return b
            RESTART.update(holder=LS.ident(), pid=os.getpid(), request_id=request_id, at=util.monotonic())
            return {}
    return F.edit_state("op.json", f)


def _restart(sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = util.monotonic, *,
             deadline: float | None = None) -> None:
    """部署后重启：平台操作在做就等它做完（最多 IDLE_MAX_S）；没在做就在同一把锁里记下要重启（之后不再开新的平台操作，
    免得被 restart_later 的那几秒延迟后的重启杀在半路），再交给服务管理重启（service.restart_later）。"""
    start = now()
    if deadline is None:
        deadline = start + IDLE_MAX_S
    while now() < deadline:
        if not _claim():
            if now() >= deadline:  # 等互斥锁期间已过期，撤回本次登记
                _cancel(None)
                break
            try:
                S.restart_later()
            except OSError as e:
                _cancel(None)
                S.log(f"部署后重启没成：{e}")
            return
        if restarting():
            return
        left = deadline - now()
        if left > 0:
            sleep(min(IDLE_POLL_S, left))
    S.log(f"部署等待空闲超时（{now() - start:.1f} 秒），未重启。操作结束后请执行 labmon service restart")
