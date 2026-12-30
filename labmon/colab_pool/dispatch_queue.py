"""按实例派发已提交的热卡意图。持久队列就是槽位上的启动预约和重置代次。"""
from __future__ import annotations

import threading
from contextlib import contextmanager


_active = set()
_lock = threading.Lock()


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
    except OSError:
        # 目录操作已登记原编号，下轮补投。
        pass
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
                except Exception:  # 失败时保留原重置代次，交给下轮巡检。
                    continue
            else:
                results.append(start(pid, item, clock()))
    return results
