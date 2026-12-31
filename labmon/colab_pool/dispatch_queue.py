"""按实例派发已提交的热卡意图。持久队列就是槽位上的启动预约和重置代次。"""
from __future__ import annotations

import threading
from collections import OrderedDict
from contextlib import contextmanager

from ..state import state_dir


CANCEL_PHASES = ((180, "verifying"), (300, "blocked"), (600, "attention"))
_active = set()
_lock = threading.Lock()
_failures = OrderedDict()


def failed(pid, action, exc):
    """即使写库失败也能查询本进程的最后错误。异常原文可能含凭据，只取类型与系统错误码。"""
    key = state_dir(), pid
    reason = type(exc).__name__
    if isinstance(exc, OSError) and exc.errno:
        reason += f" ({exc.errno})"
    with _lock:
        rows = _failures.setdefault(key, {})
        rows[action] = dict(count=rows.get(action, {}).get("count", 0) + 1, last_error=reason)
        _failures.move_to_end(key)
        if len(_failures) > 128:
            _failures.popitem(last=False)


def failures(pid):
    with _lock:
        return {k: dict(v) for k, v in _failures.get((state_dir(), pid), {}).items()}


@contextmanager
def claim(pid, host_id):
    """巡检、抢卡和终态回报可并发到达。占用只到本次调用结束，重启后由账本恢复。"""
    key = (pid, host_id)
    with _lock:
        acquired = key not in _active
        if acquired:
            _active.add(key)
    try:
        yield acquired
    finally:
        if acquired:
            with _lock:
                _active.remove(key)


def cancel_deadlines(grab, now):
    """只为尚未跨过的诊断阈值设闹钟。重投随心跳，过期不反复返回当前时刻。"""
    for card in grab["warm_cards"].values():
        recovery = card.get("recovery") or card.get("cancel_release") or {}
        if "cancelled_at" in recovery:
            for sec, _ in CANCEL_PHASES:
                if recovery["cancelled_at"] + sec > now:
                    yield recovery["cancelled_at"] + sec
            if recovery.get("retry_at", 0) > now:
                yield recovery["retry_at"]
        progress = card.get("cancel_progress")
        if not progress:
            continue
        if progress.get("cancel_mode") == "probe_only" and progress.get("retry_at", 0) > now:
            yield progress["retry_at"]
        for sec, _ in CANCEL_PHASES:
            if progress["started_at"] + sec > now:
                yield progress["started_at"] + sec


def pending(grab, slots):
    """重启丢失唤醒信号也能发现尚未冲刷的意图，不依赖另有待抢任务。"""
    if any(grab.get(k) for k in ("pending_cancels", "pending_outbox", "pending_cleanups")):
        return True
    for _, slot in slots:
        if (slot.get("state") == "start_pending" and slot.get("start_op_payload")
                and slot.get("drive_stage") in (None, "ready")
                and slot.get("start_accepted_at") is None):
            return True
        if (slot.get("state") in ("resetting", "draining_release") and slot.get("reset_gen")
                and not slot.get("sync_failed") and slot.get("reset_accepted_gen") != slot["reset_gen"]):
            return True
    return False


def drain(pid, resets, starts, *, clock, flush, reset, start, sharing, status):
    """先补偿供给侧发件箱，再派发巡检从本代槽位恢复的操作。每次调用都重新终检。"""
    flush(pid, t=clock())
    try:
        sharing.dispatch(pid, status, clock())
    except OSError as exc:
        failed(pid, "sharing", exc)
    results = []
    seen = set()
    for op, items in (("reset", resets), ("start", starts)):
        for item in items:
            payload = item["payload"]
            key = (op, item.get("instance_id"), payload["attempt_id"], payload["gen"])
            if key in seen:
                continue
            seen.add(key)
            if op == "reset":
                try:
                    reset(host_id=item["host_id"], t=clock(), **payload)
                except Exception as exc:  # 保留原重置代次，交给下轮巡检。
                    failed(pid, "reset", exc)
            else:
                results.append(start(pid, item, clock()))
    return results
