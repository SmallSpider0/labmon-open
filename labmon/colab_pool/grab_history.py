"""自动让位历史的保存和只读投影共用同一合并规则。"""
from __future__ import annotations


# 旧版没有原因字段。存量历史全部滚出窗口后可删。
LEGACY_NOTE = "超出池并发上限，已让出自动抢卡名额，原作业仍在队列中"
REASONS = {"capacity_shrink", "fair_preempted", "tier_blocked", "queue_blocked", "legacy"}


def ended(task):
    return task.get("done_at") or task.get("updated_at") or task.get("created_at") or 0


def split_history(grab, terminal, *, limit=None):
    """相同时间取后写入的一条。不修改原始记录，未结申请仍可按操作号核对。"""
    pending = set(grab.get("pending_cancels", ()))
    pending.update(x.get("op_id") for x in grab.get("pending_outbox", ()))
    processed = grab.get("processed_ops", {})
    positions, protected = {}, set()
    active, history = [], []
    for task in grab.get("tasks") or ():
        if task.get("status") not in terminal:
            active.append(task)
            continue
        reason = task.get("cancel_reason")
        if not reason and task.get("last_note") == LEGACY_NOTE:
            reason = "legacy"
        jid = task.get("job_id")
        att = task.get("attempt") or {}
        oid = att.get("op_id")
        unresolved = oid and (oid in pending or not (att.get("refused") or processed.get(oid, {}).get("resolved")))
        if unresolved and task["status"] == "cancelled":
            protected.add(oid)
        if (task["status"] != "cancelled" or not isinstance(jid, int) or reason not in REASONS
                or task.get("cancel_requested") or unresolved):
            history.append(task)
            continue
        key = jid, reason
        if key not in positions:
            positions[key] = len(history)
            history.append(task)
            continue
        index = positions[key]
        old = history[index]
        latest, dropped = (task, old) if ended(task) >= ended(old) else (old, task)
        if limit is not None:
            # 被折叠的明确拒绝仍须向供给端补发结论，沿用已有回执索引。
            op = (dropped.get("attempt") or {}).get("op_id")
            if op in processed:
                processed[op]["resolved"] = True
        count = old.get("collapse_count", 1) + task.get("collapse_count", 1)
        history[index] = dict(latest, collapse_count=count, cancel_reason=reason)
        if reason == "legacy":
            history[index]["last_note"] = "旧版自动让位，未记录具体原因"
    if limit is not None and len(history) > limit:
        # 先淘汰已结历史，待确认的操作仍须能按原操作号查到。
        history.sort(key=lambda t: ((t.get("attempt") or {}).get("op_id") in protected, ended(t)))
        history = history[-limit:]
    return active, history
