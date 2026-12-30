"""自动守候的名额分配。只读规划，写事务再应用变动。"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


NOTES = {
    "capacity_shrink": "池内可用并发名额减少，已让位，作业仍在排队",
    "fair_preempted": "已让位给公平排位更靠前的作业，原作业仍在排队",
    "job_inactive": "作业不再需要自动抢卡，已结束守候",
    "tier_blocked": "目标档位暂不可用，保留原申请等待恢复",
    "queue_blocked": "清单并行名额已满，保留原申请等待空位",
    "admission_blocked": "暂未满足调度条件，保留原申请",
    "standby": "正在等空余申请名额",
}


def _try_count(task: Mapping[str, Any]) -> int:
    return max(int(task.get("try_count") or 0), int(task.get("err_count") or 0) + int(bool(task.get("attempt"))))


@dataclass
class Change:
    task: dict
    reason: str | None
    parked: bool
    metadata: dict

    @property
    def cancel(self):
        return self.reason in ("capacity_shrink", "fair_preempted", "job_inactive")

    def apply(self, ts):
        task = self.task
        task.update(updated_at=ts, rev=int(task.get("rev") or 0) + 1)
        for key in ("wait_reason", "parked", *self.metadata):
            task.pop(key, None)
        if self.reason:
            task.update(self.metadata)
            if self.cancel:
                task.update(status="cancelled", done_at=ts, cancel_reason=self.reason, last_note=NOTES[self.reason])
            else:
                task.update(wait_reason=self.reason, parked=self.parked)


def allocate(automatic, plan, excluded, invalid, ready, *, max_c, occupied, keep, can_replace, due, now):
    """只有原本占名额的守候参与缩容。绕行留下的守候按当前公平排位重新入选。"""
    jobs = {j["job_id"]: j for j in plan}
    reasons = {}
    live = []
    changes = []

    def record(task, reason, parked=False, replacement=None):
        if task.get("wait_reason") == reason and bool(task.get("parked")) == parked:
            return
        old = jobs.get(task["job_id"], {})
        changes.append(Change(task, reason, parked, dict(max_c=max_c, occupied=occupied, keep=keep,
                              old_rank=old.get("fair_rank"), new_rank=(replacement or {}).get("fair_rank"))))

    for task in automatic:
        jid = task["job_id"]
        job = jobs.get(jid)
        if jid in invalid or not job or not job["targets"]:
            record(task, "job_inactive")
            continue
        if not job["eligible"]:
            reasons[jid] = "queue_blocked" if job.get("par_blocked") else "admission_blocked"
        elif not ready(job):
            reasons[jid] = "tier_blocked"
        live.append(task)

    # 稳定排序保留队列计划的公平顺序，实占增加时先裁不可派发的队尾。
    live.sort(key=lambda t: t["job_id"] in reasons)
    active = [t for t in live if not t.get("parked")]
    trimmed = {t["id"] for t in active[keep:]}
    for task in active[keep:]:
        record(task, "capacity_shrink")
    remaining = [t for t in live if t["id"] not in trimmed]
    if not keep:
        return None, changes

    # 已让位的旧申请恢复时，不能让仍在退避的申请挡住另一份可派发的守候。
    if can_replace and len(remaining) > keep:
        remaining.sort(key=lambda t: t["job_id"] in reasons or (t.get("next_retry_at") or 0) > now
                       or (not due and _try_count(t) > 0))
    selected = remaining[:keep] if can_replace else active[:keep]
    candidates = (j for j in plan if j["eligible"] and j["job_id"] not in excluded)
    fallback = first = None
    if len(remaining) < keep or can_replace:
        for job in candidates:
            fallback = fallback or job
            if ready(job):
                first = job
                break
    candidate = None
    if len(selected) < keep:
        candidate = first or fallback
    elif can_replace and first:
        tail = selected[-1]
        jid = tail["job_id"]
        if jid in reasons:
            selected.pop()
            candidate = first
        elif due and (tail.get("next_retry_at") or 0) <= now and jobs[jid]["fair_rank"] > first["fair_rank"]:
            record(selected.pop(), "fair_preempted", replacement=first)
            remaining.remove(tail)
            candidate = first

    chosen = {t["id"] for t in selected}
    for task in remaining:
        parked = task["id"] not in chosen
        reason = reasons.get(task["job_id"]) or ("standby" if parked else None)
        record(task, reason, parked, candidate if parked else None)
    return candidate, changes
