"""Colab 受管内核的租用、执行、退役和崩溃恢复。"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time

from . import util
from . import colab_kernel_ledger as ledger
from . import colab_kernel_runtime as runtime

REUSABLE = frozenset({"guard_status", "guard_inspect", "launch_check", "relay_probe", "drive_check"})
_sweeping = set()
_last_sweep = {}
_sweep_lock = threading.Lock()


def retire_kernel(book, rt, generation):
    r = book.verify(generation)
    if r.state in ("starting", "leased", "ready"):
        book.change(generation, "delete_pending")
    return rt.delete_owned(book, generation)


def reconcile_endpoint(book, rt):
    r = book.record
    if r.due(util.now()):
        retire_kernel(book, rt, r.generation)
    r = book.record
    if r.state == "delete_pending":
        raise ledger.Blocked(r.state, r.delete_after)
    if r.state != "create_unknown":
        return
    if util.now() < r.create_after:
        raise ledger.Blocked(r.state, r.create_after)
    book.budget()
    if not rt.probe_health():
        r = book.failed(r.generation, "create_unknown")
        raise ledger.Blocked(r.state, r.create_after)
    # 健康检查只恢复创建资格，不能证明上次创建的内核归属。
    book.clear(r.generation)


def acquire_kernel(book, rt, reuse):
    reconcile_endpoint(book, rt)
    r = book.record
    if r.state == "ready" and reuse:
        book.change(r.generation, "leased")
        outcome = rt.attach_only(r.kernel_id)
        if outcome == "ready":
            return
        if outcome != "missing":
            raise ledger.Blocked("transient")
        book.clear(r.generation)
    elif r.state == "ready":
        book.budget()
        if not retire_kernel(book, rt, r.generation):
            raise ledger.Blocked("delete_pending", book.record.delete_after)
    rt.probe["probe_stage"] = "kernel_budget"
    created = rt.create_once(book)
    rt.connect(created.kernel_id)
    book.change(created.generation, "leased")


def _finish(book, rt, success, reuse):
    r = book.record
    if r.state not in ("starting", "leased"):
        return
    if success:
        book.change(r.generation, "ready" if reuse else "delete_pending", create_failures=0, create_after=0)
    else:
        book.failed(r.generation, "delete_pending")
    try:
        rt.disconnect()
    except Exception:
        if book.record.state == "ready":
            book.change(r.generation, "delete_pending")
    if book.record.state == "delete_pending":
        retire_kernel(book, rt, r.generation)


def execute_managed(rt, source, idle, *, reuse, publish=None, operation=""):
    rt.probe.clear()
    rt.probe.update(probe_stage="kernel_budget", exec_state="not_sent")
    with ledger.locked(rt.key, operation=operation) as book:
        try:
            acquire_kernel(book, rt, reuse)
            rt.probe["probe_stage"] = "execute"
            result = rt.execute(source, idle)
        except BaseException as exc:
            rt.probe.setdefault("probe_cause", runtime.failure_cause(exc))
            counts = exc.counts if isinstance(exc, ledger.Blocked) else None
            rt.probe.update(counts or book.create_counts(util.now()))
            _finish(book, rt, False, reuse)
            raise
        # 先传回完整结果。即使关闭通道或清理卡住，父进程也不应重放业务。
        if publish:
            publish(result)
        with contextlib.suppress(Exception):
            _finish(book, rt, True, reuse)
        return result


def _cleanup_one(key, generation, clean):
    try:
        clean(key, generation)
    except Exception:
        pass  # 台账保留至下次巡检，禁止打印子进程异常。
    finally:
        with _sweep_lock:
            _sweeping.discard(key)


def _due_jobs(key, operation):
    """仅检查本机台账，跳过仍持锁的执行。网络清理各自限时，最多两路。"""
    paths = [ledger.directory() / (key + ".json")] if key else ledger.directory().glob("*.json")
    jobs = []
    for path in paths:
        try:
            with ledger.locked(path.stem, wait=False) as book:
                r = book.record
                if not r.due(util.now()) or (operation and r.operation != operation):
                    continue
                # 已经不在当前账号分配列表的旧端点不能长期占满两个清理槽。
                jobs.append((_last_sweep.get(path.stem, 0), r.delete_after or r.updated, path.stem, r.generation))
        except (OSError, ledger.Blocked):
            continue
    return sorted(jobs)


def cleanup_due(clean, *, key="", wait=0, operation=""):
    threads = []
    for _, _, target, generation in _due_jobs(key, operation):
        with _sweep_lock:
            if target in _sweeping or len(_sweeping) >= 2:
                continue
            _sweeping.add(target)
            _last_sweep[target] = time.monotonic()
        thread = threading.Thread(target=_cleanup_one, args=(target, generation, clean), daemon=True)
        thread.start()
        threads.append(thread)
    until = time.monotonic() + wait
    for thread in threads:
        thread.join(max(0, until - time.monotonic()))


def _run(p, publish, probe=None):
    budget = p["budget"]
    deadline = util.monotonic() + budget
    if probe is None:
        probe = {}
    probe.update(probe_stage="sessions", exec_state="not_sent")
    state, rows = runtime.assignments(p["config"], p["auth"])
    if p["action"] not in ("exec", "cleanup"):
        return runtime.assignment_action(state, rows, p)
    probe["probe_stage"] = "ownership"
    row = runtime.resolve_assignment(state, rows, p["endpoint"], p["name"], p.get("key", ""))
    if row is None:
        return None
    native = {s.kernel_id for s in state.store.list().values() if s.endpoint == row.endpoint and getattr(s, "kernel_id", None)}
    # 前 4 秒留给工作，余量最多取 2 秒退役，最后留出回传时间。
    reserve = min(2, max(0, budget - 4)) if p["action"] == "exec" else 0
    rt = runtime.Runtime(row, deadline - reserve, native=native, cleanup_deadline=deadline - min(.25, reserve))
    if p["action"] == "cleanup":
        with ledger.locked(rt.key, wait=False) as book:
            book.verify(p["generation"])
            reconcile_endpoint(book, rt)
        return ""
    rt.probe = probe
    return execute_managed(rt, p["source"], p["idle"], reuse=p["reuse"], publish=publish, operation=p["operation"])


def _error(exc):
    if isinstance(exc, ledger.Blocked):
        return str(exc)
    if isinstance(exc, TimeoutError) or type(exc).__name__ in ("ReadTimeout", "ConnectTimeout"):
        return "timeout"
    if type(exc).__name__ == "ProxyError":
        return "ProxyError"
    if type(exc).__name__ in ("ConnectionError", "SSLError"):
        return "connection reset"
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return "HTTP %d" % code if code in (401, 403, 429, 500, 502, 503, 504) else "failed"


def child_main(fd):
    sent = False
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        def publish(value, status="ok"):
            nonlocal sent
            if not sent:
                json.dump([status, value], stream)
                stream.flush()
                sent = True

        try:
            probe = {}
            result = _run(json.load(sys.stdin), publish, probe)
            publish("" if result is None else result, "missing" if result is None else "ok")
        except BaseException as exc:
            probe.setdefault("probe_cause", runtime.failure_cause(exc))
            publish(probe, _error(exc))
