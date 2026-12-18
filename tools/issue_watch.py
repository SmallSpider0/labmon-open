#!/usr/bin/env python3
"""issue_watch：总控的常驻等待，遇到新 Issue、新报告或漏分诊催办时退出（Issue #44）。

    python3 -I tools/issue_watch.py wait [--every 300] [--reports-token 文件] [--replace]   # 后台跑；有新 Issue、新报告或漏分诊催办时打印每条并退出（退出码 0）
    python3 -I tools/issue_watch.py wait --reports-token 文件 --reports-only  # 只监听看板问题报告与漏分诊催办，不查 GitHub Issue
    python3 -I tools/issue_watch.py mark 48 49           # 把这几个号记为已见（自己 gh issue create 开的，紧接着跑）
    python3 -I tools/issue_watch.py seen                 # 列出已见的 Issue 号
    python3 -I tools/issue_watch.py forget 43 44         # 把这几个号标回未见（测试用：下一次 wait 会报它们）
    python3 -I tools/issue_watch.py triage add/list/find # 读写本地私有分诊台账（$LABMON_STATE/issue_watch/triage.jsonl）

- 默认每 --every 秒用 `gh issue list --state all` 查一次，与已见列表比；没有新的就接着睡，什么都不输出。
- --reports-only 与默认模式共用同一把锁，跳过 gh、Issue 已见列表读写和已修复回写。
- 新 Issue 每条一行：号、标签、标题、作者、链接；待报的新 Issue 与待处理报告在成功打印并刷新 stdout 后再记为已见，避免中途被接管或断管漏报。没见过但已经关了的直接记为已见、不报
  （停久了重挂不刷屏，#658）；未见但已处置（`status` 非空）的问题报告同样静默记为已见、不报，仅报仍待处理的（#708；兼容旧服务端未返回 `status` 时按待处理兜底）。
- 已见列表在状态根目录（labmon.state.state_root：$LABMON_STATE，缺省 ~/.local/state/labmon）的 issue_watch/<owner>--<name>.json，
  读写经 labmon.state；没有或写坏了当作首次运行：把现有 Issue 全记为已见、不报，接着等
  （成功返回空列表也初始化，支持刚创建、没有 Issue 的仓库）。
- wait 每轮查之前重读已见列表、与内存里的取并集，存之前再并一次：别人中途 mark 的号它不报、也不会被它覆盖掉
  （Issue #50）。所以 forget 只对下一次启动的 wait 生效，正在跑的那个内存里还记着。
- mark 时还没有已见列表（首次 wait 之前）就什么都不写、退出码 0：首次 wait 会把那时现有的 Issue 全记为已见，
  这几个号自然在内；这时若只写这几个号，首次 wait 会把列表当成已有的，把其余现有 Issue 全当新的报。
- gh 或读报告出错（网络、超时、输出不是 JSON）静默重试；连续失败满 FAIL_SAY 秒才往 stderr 打一行，接着等，不退出。
  因新条目退出时，还在失败的那一路在 stderr 补一行失败了多久、原因，不被新条目吞掉（#658）。
- 报告经 labmon CLI 只读获取（`labmon report --list`），另一份已见列表记报告编号。无令牌时只查 Issue。脚本自身支持 Python 3.8+。
- 看板不认报告令牌（labmon 退出码 4：无效、过期、吊销、作用域不够、令牌文件读不了）不重试：打完本轮新条目，
  往 stderr 说原因与重建办法，退出码 3（AUTH_RC）。总控按 AGENTS.md 非 0 不重挂，先换令牌（#658）。
- 同时监听 Issue 和报告时，每轮把 gh 看到的“以 completed 关闭”的单号经 `labmon report fixed` 交给看板：
  看板把关联这些单号的已采纳、重复报告推进为已修复（#657）。推进是幂等的、没推进时不写记录；集合没变也照交，
  因为管理员可能事后才把报告归并到早已关闭的单，只看 GitHub 一侧的变化会漏掉它。这一路任何失败（含令牌被拒）都只按 FAIL_SAY 提示、下轮重交，
  不挡新 Issue 与新报告；令牌被拒由读报告那一路发现并退出。
- 单实例排他锁（#1217）：wait 在状态文件同目录对 `<stem>.wait.lock` 经 `labmon.worker.osutil.lock_file` 加非阻塞排他锁（POSIX `fcntl.flock`），
  拿锁后原地写入 `{pid, started_at, state}` 并全程持锁至退出（不替换/删除锁文件以规避 inode 竞态）。
  若已有活跃监听持锁，默认往 stderr 提示持锁 PID 及 `--replace` 并以退出码 4（LOCK_RC）退出，绝不静默双开；
  传 `--replace` 或经 `ps` 确认持锁进程为 `ppid == 1` 的孤儿 `issue_watch.py wait` 时，才发送 SIGTERM 并在最多 3 秒内等待接管，
  对非匹配或无法确认的 PID 一律拒绝发信号。wait 期间托管 SIGTERM 优雅退锁：待报的新 Issue/报告未打印刷新前绝不提前写入 seen，
  中途被接管时立即中断阻塞检查并释放锁（退出码 TERM_RC），由接管者下一轮完整交付；若已开始打印则完成刷新与落盘后立即退锁。
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from labmon import state  # noqa: E402
from labmon.records import REPORT_FIXED_LIMIT, REPORT_TRIAGE_GRACE_S, REPORT_TRIAGE_STATUSES  # noqa: E402
from labmon.state import append_row, load_json, load_rows, save_json  # noqa: E402
from labmon.worker.osutil import lock_file, unlock_file  # noqa: E402

REPO = "SmallSpider0/labmon-open"
EVERY = 300          # 缺省多久查一次（秒）
FAIL_SAY = 3600      # gh 连续失败多久才说一句（秒）；说过之后再满这么久才说下一句
REPORT_REMIND_S = 30 * 60  # 同一报告两次催办的最短间隔
GH_TIMEOUT = 60
LABMON_AUTH_RC = 4   # labmon report --list 认证失败的退出码（__main__.cmd_report）
AUTH_RC = 3          # 本脚本因报告令牌被拒而退出的退出码
LOCK_RC = 4          # 已有活跃 wait 实例持锁或接管失败时的退出码
TERM_RC = 128 + int(getattr(signal, "SIGTERM", 15))  # 收到 SIGTERM 优雅让锁退出的退出码
TAKEOVER_WAIT_S = 3.0
TAKEOVER_POLL_S = 0.1
TOKEN_FIX = ("重建报告令牌（docs/api.md「问题报告」）：在看板那台以服务账号跑 "
             "labmon user token <管理员> --scope reports --name 等待 --out ~/.config/labmon/reports.token，"
             "放到这台同一路径、权限 600，用 labmon report --list --token-file ~/.config/labmon/reports.token 核对后再重挂")
TRIAGE_DECISIONS = (
    "ACCEPT_AUTO",
    "ACCEPT_NEED_APPROVAL",
    "DUPLICATE",
    "OUT_OF_SCOPE",
    "WONTFIX",
    "NEED_INFO",
)

_now = time.time      # 测试打桩
_sleep = time.sleep
_kill = os.kill


class AuthFailed(Exception):
    """看板不认报告令牌：重试没用，要人换令牌。"""


class _StopRequested(BaseException):
    """wait 收到 SIGTERM 时的内部优雅退锁信号（继承 BaseException 以立即中断阻塞子进程与 sleep）。"""


@contextlib.contextmanager
def _sigterm_guard():
    """wait 期间托管 SIGTERM：非临界区立即抛 _StopRequested 退锁，交付与落盘临界区延迟触发。"""
    st = {"stop": False, "defer": False}

    def _handler(_signum, _frame):
        st["stop"] = True
        if not st["defer"]:
            raise _StopRequested

    prev = None
    installed = False
    if hasattr(signal, "SIGTERM"):
        try:
            prev = signal.signal(signal.SIGTERM, _handler)
            installed = True
        except (ValueError, OSError):
            pass
    try:
        yield st
    finally:
        if installed:
            try:
                signal.signal(signal.SIGTERM, prev)
            except (ValueError, OSError):
                pass


@contextlib.contextmanager
def _defer_stop(sig_state: dict | None):
    if sig_state is None:
        yield
        return
    sig_state["defer"] = True
    try:
        yield
    finally:
        sig_state["defer"] = False


def state_file() -> Path:
    return state.state_root() / "issue_watch" / (REPO.lower().replace("/", "--") + ".json")


def lock_file_path(path: Path) -> Path:
    """wait 单实例排他锁路径：与状态文件同目录，命名为 <stem>.wait.lock。"""
    return path.with_name(path.stem + ".wait.lock")


def _is_issue_watch_wait_cmd(command: str) -> bool:
    """校验 ps 命令行确为运行 issue_watch.py wait 的进程（防误杀无关进程或复用 PID）。"""
    tokens = (command or "").split()
    if not tokens:
        return False
    first = os.path.basename(tokens[0])
    if first == "issue_watch.py":
        idx = 0
    elif first.lower().startswith("python"):
        i = 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                i += 1
                break
            if tok in ("-W", "-X"):
                i += 2
                continue
            if tok.startswith(("-W", "-X")):
                i += 1
                continue
            if tok.startswith("-") and not tok.startswith("--"):
                if "c" in tok[1:] or "m" in tok[1:]:
                    return False
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            break
        if i >= len(tokens) or os.path.basename(tokens[i]) != "issue_watch.py":
            return False
        idx = i
    else:
        return False
    i = idx + 1
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("--repo", "--state"):
            i += 2
            continue
        if tok.startswith("--repo=") or tok.startswith("--state="):
            i += 1
            continue
        return tok == "wait"
    return False


def _inspect_holder(pid: int) -> tuple[int, str] | None:
    """查询持锁 PID 的 (ppid, command)；进程不存在、无权查或超时时返回 None。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return None
    try:
        r = subprocess.run(
            ["ps", "-ww", "-o", "ppid=,command=", "-p", str(pid)],
            capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    for raw in (r.stdout or "").splitlines():
        line_s = raw.strip()
        if not line_s:
            continue
        parts = line_s.split(None, 1)
        if len(parts) < 2 or not parts[0].isdigit():
            return None
        return int(parts[0]), parts[1].strip()
    return None


def _try_lock(lp: Path):
    """非阻塞尝试对锁文件加排他锁（不截断原内容）；成功返回 (fh, tok)，冲突返回 (None, None)。"""
    lp.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lp), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fh = os.fdopen(fd, "r+", encoding="utf-8")
    except Exception:
        os.close(fd)
        raise
    try:
        tok = lock_file(fh, nonblocking=True)
    except BlockingIOError:
        fh.close()
        return None, None
    except Exception:
        fh.close()
        raise
    return fh, tok


def _write_lock_meta(fh, state_path: Path) -> None:
    """拿锁后原地写入持锁元数据（不替换 inode，保持 flock 互斥）。"""
    payload = json.dumps(
        {"pid": os.getpid(), "started_at": int(_now()), "state": str(state_path)},
        ensure_ascii=False,
    )
    fh.seek(0)
    fh.truncate(0)
    fh.write(payload + "\n")
    fh.flush()


def _read_lock_meta(lp: Path) -> dict | None:
    """读取持锁方写入的 JSON 元数据；遇刚拿锁尚未落盘的极短窗口重试一次。"""
    for attempt in range(2):
        try:
            data = json.loads(lp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
        if attempt == 0:
            _sleep(0.05)
    return None


def _takeover_lock(lp: Path, state_path: Path, pid: int, ppid: int, *, replace: bool):
    try:
        _kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    except OSError as e:
        print(f"issue_watch：向旧监听进程（PID {pid}）发送 SIGTERM 失败：{e}", file=sys.stderr, flush=True)
        return None, None, LOCK_RC
    deadline = _now() + TAKEOVER_WAIT_S
    max_steps = max(1, int(TAKEOVER_WAIT_S / TAKEOVER_POLL_S) + 1)
    for i in range(max_steps):
        fh, tok = _try_lock(lp)
        if fh is not None:
            _write_lock_meta(fh, state_path)
            tag = "，孤儿进程" if (ppid == 1 and not replace) else ""
            print(f"issue_watch：已接管旧监听进程（PID {pid}{tag}）", file=sys.stderr, flush=True)
            return fh, tok, 0
        if i + 1 >= max_steps or _now() >= deadline:
            break
        _sleep(TAKEOVER_POLL_S)
    print(
        f"issue_watch：已向旧监听进程（PID {pid}）发送 SIGTERM，但 {TAKEOVER_WAIT_S:g} 秒内仍未释放锁，放弃启动。",
        file=sys.stderr, flush=True,
    )
    return None, None, LOCK_RC


def _acquire_wait_lock(path: Path, *, replace: bool = False):
    """获取 wait 单实例排他锁；成功返回 (fh, tok, 0)，失败向 stderr 说明原因并返回 (None, None, LOCK_RC)。"""
    lp = lock_file_path(path)
    fh, tok = _try_lock(lp)
    if fh is not None:
        _write_lock_meta(fh, path)
        return fh, tok, 0
    meta = _read_lock_meta(lp)
    raw_pid = meta.get("pid") if meta else None
    pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0 else None
    holder = _inspect_holder(pid) if (pid is not None and pid != os.getpid()) else None
    if holder is None:
        fh, tok = _try_lock(lp)
        if fh is not None:
            _write_lock_meta(fh, path)
            return fh, tok, 0
        if pid is not None:
            print(
                f"issue_watch：锁文件 {lp} 已被占用（记录 PID {pid}，无法确认属于 issue_watch.py wait 进程），"
                "已拒绝接管并退出，请核查持锁进程。",
                file=sys.stderr, flush=True,
            )
        else:
            print(
                f"issue_watch：锁文件 {lp} 已被占用（无法读取持锁 PID），本次不重复启动，请核查持锁进程。",
                file=sys.stderr, flush=True,
            )
        return None, None, LOCK_RC
    ppid, cmd = holder
    if not _is_issue_watch_wait_cmd(cmd):
        print(
            f"issue_watch：锁文件 {lp} 已被占用，但记录的 PID {pid} 不是 issue_watch.py wait 进程，"
            "已拒绝接管并退出，请人工核查。",
            file=sys.stderr, flush=True,
        )
        return None, None, LOCK_RC
    if not replace and ppid != 1:
        print(
            f"issue_watch：已有活跃监听在跑（PID {pid}，锁文件 {lp}），本次不重复启动；如需接管请加 --replace。",
            file=sys.stderr, flush=True,
        )
        return None, None, LOCK_RC
    return _takeover_lock(lp, path, pid, ppid, replace=replace)


def triage_file(state_path: Path | None = None) -> Path:
    """本地私有分诊台账路径；未传 --state 时固定在 $LABMON_STATE/issue_watch/triage.jsonl。"""
    base = state_path.parent if state_path else (state.state_root() / "issue_watch")
    return base / "triage.jsonl"


def load_seen(path: Path):
    """已见的 Issue 号集合；没有或写坏了返回 None（当作首次运行）。"""
    d = load_json(path, None)
    try:
        return {int(n) for n in d["seen"]}
    except (TypeError, KeyError, ValueError):
        return None


def save_seen(path: Path, seen: set) -> None:
    save_json(path, {"seen": sorted(seen)})


def gh_issues() -> list:
    """本仓库的全部 Issue（不含 PR）；gh 出错抛 RuntimeError。"""
    # 与 /api/report/fixed 的单批上限对齐，避免事后关联的老单被最近 1000 条截掉。
    cmd = ["gh", "issue", "list", "--repo", REPO, "--state", "all", "--limit", str(REPORT_FIXED_LIMIT),
           "--json", "number,title,state,stateReason,labels,author,createdAt,url"]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(str(e))
    if r.returncode:
        last = (r.stderr or r.stdout).strip().splitlines()
        raise RuntimeError(last[-1] if last else f"退出码 {r.returncode}")
    try:
        rows = json.loads(r.stdout)
        return [x for x in rows if isinstance(x.get("number"), int)]
    except (ValueError, AttributeError) as e:
        raise RuntimeError(f"gh 输出不是 Issue 列表：{e}")


def line(x: dict) -> str:
    labels = ",".join(l.get("name", "") for l in x.get("labels") or []) or "无标签"
    who = (x.get("author") or {}).get("login") or "?"
    url = x.get("url") or f"https://github.com/{REPO}/issues/{x['number']}"
    return f"#{x['number']} [{labels}] {x.get('title', '')} — {who} {url}"


def merge_seen(path: Path, seen):
    """内存里的已见与文件里的取并集（别人中途 mark 进去的号）；两边都没有时仍是 None（首次运行）。"""
    disk = load_seen(path)
    if seen is None or disk is None:
        return disk if seen is None else seen
    return seen | disk


def board_reports(token: Path) -> list:
    """经已安装的 labmon 复用看板连接与认证。只接收固定格式的元数据。
    令牌被拒（退出码 LABMON_AUTH_RC）抛 AuthFailed，别的失败抛 RuntimeError（带 labmon 的最后一行 stderr）。"""
    try:
        r = subprocess.run(["labmon", "report", "--list", "--token-file", str(token)],
                           capture_output=True, text=True, timeout=GH_TIMEOUT)
        if r.returncode:
            last = (r.stderr or "").strip().splitlines()
            why = last[-1] if last else f"退出码 {r.returncode}"
            if r.returncode == LABMON_AUTH_RC:
                raise AuthFailed(why)
            raise RuntimeError(f"读取报告退出码 {r.returncode}：{why}")
        rows = json.loads(r.stdout)["reports"]
        if not isinstance(rows, list) or any(
                not isinstance(e, dict)
                or not re.fullmatch(r"R-[0-9a-f]{32}", str(e.get("report_id")))
                or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,31}", str(e.get("reporter")))
                or type(e.get("t")) is not int
                or ("status" in e and (not isinstance(e["status"], str)
                                       or (e["status"] != "" and e["status"] not in REPORT_TRIAGE_STATUSES)))
                for e in rows):
            raise ValueError
        return rows
    except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, KeyError) as e:
        raise RuntimeError("读取报告失败") from e


def board_fixed(token: Path, closed: set) -> None:
    """把已关闭（completed）的单号交给看板，关联它们的已采纳报告推进为已修复（#657）。匹配在看板里做，这里拿不到报告编号。"""
    try:
        r = subprocess.run(["labmon", "report", "fixed", "--token-file", str(token), *map(str, sorted(closed))],
                           capture_output=True, text=True, timeout=GH_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError("推进已修复失败") from e
    if r.returncode:            # 令牌被拒也只当一般失败：读报告那一路会发现并退出，这一路不单独停下
        last = (r.stderr or "").strip().splitlines()
        raise RuntimeError(f"推进已修复退出码 {r.returncode}：{last[-1] if last else '—'}")


def closed_done(issues: list) -> set:
    """以 completed 关闭的单号：PR 用 Closes 关单、急修事后关单都是这种；not planned 关的不算。"""
    return {x["number"] for x in issues if x.get("state") == "CLOSED" and x.get("stateReason") == "COMPLETED"}


def _commit_issue_seen(path: Path, seen: set | None, nums: set) -> set:
    """把已交付的 Issue 号并入已见列表并落盘（重读磁盘防冲掉中途 mark 的号）。"""
    merged = merge_seen(path, (seen or set()) | nums)
    save_seen(path, merged)
    return merged


def _report_state(path: Path) -> tuple:
    saved = load_json(path, {})
    ids = saved.get("seen") if isinstance(saved, dict) else None
    seen = {x for x in ids if isinstance(x, str)} if isinstance(ids, list) else set()
    return seen, saved.get("reminded", {}) if isinstance(saved, dict) else {}


def _overdue(row: dict, now: float) -> bool:
    return row.get("status") == "" and now - row["t"] > REPORT_TRIAGE_GRACE_S


def _commit_report_seen(path: Path, rows: list) -> None:
    """超时后首次发现也计入冷却，避免总控重挂立刻再醒。"""
    seen, reminded = _report_state(path)
    now = _now()
    for row in rows:
        rid = row["report_id"]
        seen.add(rid)
        if _overdue(row, now):
            reminded[rid] = now
    save_json(path, {"seen": sorted(seen), "reminded": reminded})


def new_issues(path: Path, seen: set | None, *, commit_reported: bool = True) -> tuple:
    """返回 (新 Issue, 已见, 已关闭（completed）的单号)。
    commit_reported=False 时仅静默落盘首次初始化与已关闭单号，待报新 Issue 留到调用方打印刷新后再提交。"""
    seen = merge_seen(path, seen)
    issues = gh_issues()
    if seen is None:
        seen = {x["number"] for x in issues}
        save_seen(path, seen)
        return [], seen, closed_done(issues)
    unseen = [x for x in issues if x["number"] not in seen]
    to_report = sorted((x for x in unseen if x.get("state") != "CLOSED"), key=lambda x: x["number"])
    silent = {x["number"] for x in unseen if x.get("state") == "CLOSED"}
    to_save = {x["number"] for x in unseen} if commit_reported else silent
    if to_save:      # 已关的一并记为已见、不报：停久了重挂时只报还开着的（#658）
        seen = merge_seen(path, seen | to_save)
        save_seen(path, seen)
    return to_report, seen, closed_done(issues)


def new_reports(path: Path, token: Path, *, commit_reported: bool = True) -> list:
    """已处置报告静默记账，新报告与到期催办由 wait 刷新输出后再记账。"""
    seen, reminded = _report_state(path)
    rows = board_reports(token)
    now = _now()
    to_report, silent = [], []
    for row in reversed(rows):
        rid = row["report_id"]
        if rid not in seen:
            (silent if row.get("status") else to_report).append(row)
        elif _overdue(row, now) and (rid not in reminded or now - reminded[rid] >= REPORT_REMIND_S):
            to_report.append(dict(row, overdue_minutes=int((now - row["t"]) // 60)))
    to_save = silent + to_report if commit_reported else silent
    if to_save:
        _commit_report_seen(path, to_save)
    return to_report


def wait(every: float, path: Path, report_token: Path | None = None, *,
         replace: bool = False, reports_only: bool = False) -> int:
    fh, tok, lock_rc = _acquire_wait_lock(path, replace=replace)
    if fh is None:
        return lock_rc
    try:
        with _sigterm_guard() as sig_state:
            return _wait_loop(every, path, report_token, sig_state=sig_state, reports_only=reports_only)
    except _StopRequested:
        return TERM_RC
    finally:
        try:
            unlock_file(tok)
        finally:
            fh.close()


def _wait_loop(
    every: float,
    path: Path,
    report_token: Path | None = None,
    *,
    sig_state: dict | None = None,
    reports_only: bool = False,
) -> int:
    seen = None
    closed = None          # 这轮 gh 看到的已关闭（completed）单号，每轮都交给看板（#657）
    reports_path = path.with_name(path.stem + "-reports.json")

    def check_issues():
        nonlocal seen, closed
        closed = None  # 本轮查询失败时不能沿用上轮已关闭集合，单号可能已重开
        rows, seen, closed = new_issues(path, seen, commit_reported=False)
        return rows

    def check_fixed():             # 单列一路：失败照常按 FAIL_SAY 提示、下轮重交，不挡新报告
        if closed:                 # 还没有关掉的单就没什么可交
            board_fixed(report_token, closed)
        return []

    checks = [] if reports_only else [("gh", check_issues)]
    if report_token:
        checks.append(("看板", lambda: new_reports(reports_path, report_token, commit_reported=False)))
        if not reports_only:
            checks.append(("看板推进已修复", check_fixed))
    failed = {}       # source -> [开始失败的时刻, 上次说的时刻, 最近的原因]
    while True:
        found, denied = {}, None
        for source, check in checks:
            if sig_state and sig_state["stop"]:
                raise _StopRequested
            try:
                found[source] = check()
            except AuthFailed as e:
                denied = e
            except RuntimeError as e:
                t = _now()
                f = failed.setdefault(source, [t, t, e])
                f[2] = e
                if t - f[1] >= FAIL_SAY:
                    print(f"issue_watch：{source} 已连续失败 {round((t - f[0]) / 60)} 分钟，接着重试：{e}",
                          file=sys.stderr, flush=True)
                    f[1] = t
            else:
                failed.pop(source, None)
        if sig_state and sig_state["stop"]:
            raise _StopRequested
        has_found = any(found.values())
        if has_found:
            with _defer_stop(sig_state):
                if found.get("gh"):
                    print(f"{len(found['gh'])} 个新 Issue：")
                    for x in found["gh"]:
                        print(line(x))
                if found.get("看板"):
                    fresh = [x for x in found["看板"] if "overdue_minutes" not in x]
                    if fresh:
                        print(f"{len(fresh)} 个新问题报告（到看板「记录」按编号查阅）：")
                        for x in fresh:
                            print(f"{x['report_id']} — {x['reporter']}，提交时间戳 {x['t']}")
                    for x in found["看板"]:
                        if "overdue_minutes" in x:
                            print(f"催办：{x['report_id']} 已挂起 {x['overdue_minutes']} 分钟仍未分诊，请执行 labmon report triage")
                sys.stdout.flush()
                if found.get("gh"):
                    seen = _commit_issue_seen(path, seen, {x["number"] for x in found["gh"]})
                if found.get("看板"):
                    _commit_report_seen(reports_path, found["看板"])
                if denied is not None:
                    print(f"issue_watch：看板不认报告令牌（{denied}），报告这一路停了，等待退出、别重挂。{TOKEN_FIX}",
                          file=sys.stderr, flush=True)
                    return AUTH_RC
                for source, (since, _, e) in failed.items():
                    print(f"issue_watch：{source} 这一路仍在失败（已 {round((_now() - since) / 60)} 分钟）：{e}",
                          file=sys.stderr, flush=True)
                return 0
        if denied is not None:
            print(f"issue_watch：看板不认报告令牌（{denied}），报告这一路停了，等待退出、别重挂。{TOKEN_FIX}",
                  file=sys.stderr, flush=True)
            return AUTH_RC
        if sig_state and sig_state["stop"]:
            raise _StopRequested
        _sleep(every)


def _parse_issue_num(raw: str) -> int:
    s = raw.strip()
    if s.startswith("#"):
        s = s[1:]
    if not s.isdigit() or int(s) <= 0:
        raise argparse.ArgumentTypeError("Issue 号须为正整数")
    return int(s)


def _triage_source(row: dict) -> tuple:
    return (row.get("report_id") or "", row.get("ext_issue"))


def _triage_key(row: dict) -> tuple:
    return (
        row.get("report_id") or "",
        row.get("ext_issue"),
        row.get("decision") or "",
        row.get("issue"),
        row.get("summary") or "",
    )


def triage_add(
    path: Path,
    *,
    decision: str,
    summary: str,
    report_id: str = "",
    ext_issue: int | None = None,
    issue: int | None = None,
    reporter: str = "",
) -> tuple:
    """向本地私有分诊台账追加一条记录；完全相同的记录幂等跳过并返回 (existing, False)。"""
    report_id = (report_id or "").strip()
    reporter = (reporter or "").strip()
    summary = (summary or "").strip()
    if decision not in TRIAGE_DECISIONS:
        raise ValueError(f"非法裁决：{decision}")
    if bool(report_id) == (ext_issue is not None):
        raise ValueError("必须且只能指定 --report 或 --ext-issue 之一")
    if ext_issue is not None and (type(ext_issue) is not int or ext_issue <= 0):
        raise ValueError("外部 Issue 号须为正整数")
    if issue is not None and (type(issue) is not int or issue <= 0):
        raise ValueError("关联 Issue 号须为正整数")
    if not summary:
        raise ValueError("摘要不能为空")
    row = {
        "ts": int(_now()),
        "report_id": report_id,
        "ext_issue": ext_issue,
        "reporter": reporter,
        "decision": decision,
        "issue": issue,
        "summary": summary,
    }
    src = _triage_source(row)
    key = _triage_key(row)
    for existing in reversed(load_rows(path)):
        if _triage_source(existing) == src:
            if _triage_key(existing) == key:
                return existing, False
            break
    append_row(path, row)
    return row, True


def triage_list(path: Path, *, limit: int = 20, decision: str | None = None) -> list:
    """按最新优先列出分诊记录。"""
    rows = load_rows(path)
    if decision:
        rows = [r for r in rows if r.get("decision") == decision]
    rows = list(reversed(rows))
    if limit and limit > 0:
        rows = rows[:limit]
    return rows


def _triage_haystack(row: dict) -> str:
    parts = [
        str(row.get("report_id") or ""),
        f"ext#{row['ext_issue']} {row['ext_issue']}" if row.get("ext_issue") is not None else "",
        f"#{row['issue']} {row['issue']}" if row.get("issue") is not None else "",
        str(row.get("reporter") or ""),
        str(row.get("decision") or ""),
        str(row.get("summary") or ""),
    ]
    return " ".join(parts).lower()


def triage_find(path: Path, terms: list, *, limit: int = 20, decision: str | None = None) -> list:
    """按关键词（全部命中、大小写不敏感）检索分诊记录，最新优先。"""
    words = [w.strip().lower() for w in terms if w and w.strip()]
    if not words:
        raise ValueError("关键词不能为空")
    rows = load_rows(path)
    if decision:
        rows = [r for r in rows if r.get("decision") == decision]
    matched = [r for r in reversed(rows) if all(w in _triage_haystack(r) for w in words)]
    if limit and limit > 0:
        matched = matched[:limit]
    return matched


def triage_line(row: dict) -> str:
    ts = row.get("ts")
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if isinstance(ts, (int, float)) else "????-??-?? ??:??"
    src = row.get("report_id") or (f"ext#{row['ext_issue']}" if row.get("ext_issue") is not None else "?")
    linked = f" -> #{row['issue']}" if row.get("issue") is not None else ""
    who = f" ({row['reporter']})" if row.get("reporter") else ""
    return f"{when} [{row.get('decision', '?')}] {src}{linked}{who} {row.get('summary', '')}".rstrip()


def _cmd_triage(a, ap: argparse.ArgumentParser) -> int:
    tpath = triage_file(a.state)
    if a.triage_cmd == "add":
        try:
            row, added = triage_add(
                tpath,
                decision=a.decision,
                summary=a.summary,
                report_id=a.report or "",
                ext_issue=a.ext_issue,
                issue=a.issue,
                reporter=a.reporter or "",
            )
        except ValueError as e:
            ap.error(str(e))
        if added:
            print(f"已记录：{triage_line(row)}")
        else:
            print(f"已存在相同分诊记录，跳过：{triage_line(row)}")
        return 0
    if a.triage_cmd == "list":
        rows = triage_list(tpath, limit=a.limit, decision=a.decision)
        if a.as_json:
            print(json.dumps(rows, ensure_ascii=False))
        elif not rows:
            print("暂无分诊记录")
        else:
            for r in rows:
                print(triage_line(r))
        return 0
    if a.triage_cmd == "find":
        try:
            rows = triage_find(tpath, a.query, limit=a.limit, decision=a.decision)
        except ValueError as e:
            ap.error(str(e))
        if a.as_json:
            print(json.dumps(rows, ensure_ascii=False))
        elif not rows:
            print("未找到匹配的分诊记录")
        else:
            for r in rows:
                print(triage_line(r))
        return 0
    return 1


def main(argv=None) -> int:
    global REPO
    ap = argparse.ArgumentParser(description="总控的常驻等待与分诊台账")
    ap.add_argument("--repo", default=REPO, help="等待的仓库，格式 owner/name；默认公开 labmon 仓库")
    ap.add_argument("--state", type=Path, help="已见列表的文件（缺省按仓库隔离）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("wait", help="有新 Issue、新问题报告或漏分诊催办时打印并退出")
    w.add_argument("--reports-token", type=Path, help="读取问题报告的令牌文件")
    w.add_argument("--reports-only", action="store_true", help="只监听看板问题报告与漏分诊催办，不查 GitHub Issue")
    w.add_argument("--every", type=float, default=EVERY, help=f"多久查一次（秒，缺省 {EVERY}）")
    w.add_argument("--replace", action="store_true", help="已有活跃监听持锁时，校验进程后发送 SIGTERM 接管")
    m = sub.add_parser("mark", help="把这几个号记为已见（自己开的 Issue，开完紧接着跑）；"
                                    "还没有已见列表时不写、退出码 0：首次 wait 会把现有的全记为已见")
    m.add_argument("nums", type=int, nargs="+")
    sub.add_parser("seen", help="列出已见的 Issue 号")
    f = sub.add_parser("forget", help="把这几个号标回未见（只对下一次启动的 wait 生效）")
    f.add_argument("nums", type=int, nargs="+")
    tr = sub.add_parser("triage", help="读写本地私有分诊台账（$LABMON_STATE/issue_watch/triage.jsonl）")
    tr_sub = tr.add_subparsers(dest="triage_cmd", required=True)
    ta = tr_sub.add_parser("add", help="追加一条分诊裁决记录")
    ta_src = ta.add_mutually_exclusive_group(required=True)
    ta_src.add_argument("--report", help="看板问题报告编号（如 R-...）")
    ta_src.add_argument("--ext-issue", type=_parse_issue_num, help="外部 GitHub Issue 编号")
    ta.add_argument("--decision", required=True, choices=TRIAGE_DECISIONS, help="分诊裁决结论")
    ta.add_argument("--issue", type=_parse_issue_num, help="关联的公开仓库 Issue 号（可选）")
    ta.add_argument("--reporter", default="", help="报告人或外部作者（可选）")
    ta.add_argument("--summary", required=True, help="一句话脱敏摘要")
    tl = tr_sub.add_parser("list", help="列出近期分诊台账")
    tl.add_argument("--limit", type=int, default=20, help="最多显示条数（<=0 显示全部，缺省 20）")
    tl.add_argument("--decision", choices=TRIAGE_DECISIONS, help="按裁决筛选")
    tl.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 数组输出")
    tf = tr_sub.add_parser("find", help="按关键词检索分诊台账")
    tf.add_argument("query", nargs="+", help="检索关键词（多词全部命中）")
    tf.add_argument("--limit", type=int, default=20, help="最多显示条数（<=0 显示全部，缺省 20）")
    tf.add_argument("--decision", choices=TRIAGE_DECISIONS, help="按裁决筛选")
    tf.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 数组输出")
    a = ap.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", a.repo):
        ap.error("仓库要写成 owner/name")
    REPO = a.repo
    if a.cmd == "triage":
        return _cmd_triage(a, ap)
    path = a.state or state_file()
    if a.cmd == "wait":
        if a.reports_only and not a.reports_token:
            ap.error("--reports-only 需要配合 --reports-token 使用")
        return wait(
            a.every,
            path,
            a.reports_token.expanduser() if a.reports_token else None,
            replace=a.replace,
            reports_only=a.reports_only,
        )
    seen = load_seen(path)
    if a.cmd == "seen":
        print(" ".join(f"#{n}" for n in sorted(seen)) if seen else
              "已见列表是空的" if seen is not None else "还没有已见列表（首次 wait 时建）")
        return 0
    if a.cmd == "mark" and seen is None:
        print("还没有已见列表，不用 mark：首次 wait 会把现有 Issue 全记为已见，这几个号也在内")
        return 0
    if seen is None:
        print("还没有已见列表，先跑一次 wait", file=sys.stderr)
        return 1
    save_seen(path, seen | set(a.nums) if a.cmd == "mark" else seen - set(a.nums))
    return 0


if __name__ == "__main__":
    sys.exit(main())
