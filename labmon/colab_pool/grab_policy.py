"""Colab 抢卡的退避、在途归属和名额分配。"""
from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .. import colab_cli as CC
from ..domain.fleet_recovery import MAX_ERR_STREAK, advance_error_streak


PROBE_DELAYS = (300, 900, 1800)
RETRYABLE = frozenset({"preflight", "transient", "timeout", "offline", "submit_timeout",
                       "capacity", "capacity_412", "limited", "limited_429"})
HARD_REASONS = {
    "auth": "请池主重新授权 Colab",
    "account_disabled": "请池主检查账号和计费状态",
    "forbidden": "请池主核对会话名与操作权限",
    "config": "请池主检查本机 CLI 与开卡参数",
    "ineligible_400": "请池主检查档位订阅资格",
}


def _failure_evidence(task):
    """只读结构化原因。存量回执与任务字段不一致时优先保留硬故障。"""
    att = task.get("attempt") or {}
    for raw in (task.get("last_reason"), task.get("error_kind"), att.get("failure_kind")):
        if raw:
            kind = str(raw).removeprefix("reconcile_")
            yield CC.classify_error("", command="new", error_kind=kind)
    for raw in (task.get("http_code"), att.get("failure_http_code")):
        if raw:
            yield CC.classify_error("", command="new", http_code=raw)


def trip_kind(task):
    if not task or task.get("status") not in ("tripped", "paused"):
        return None
    reasons = set(_failure_evidence(task))
    for reason in HARD_REASONS:
        if reason in reasons:
            return reason
    return "unknown" if task["status"] == "tripped" else "paused"


def account_blocked(grab):
    return any(trip_kind(t) in ("auth", "account_disabled") for t in grab.get("tasks", ()))


def _stage(task):
    return min(len(PROBE_DELAYS), max(0, int(task.get("err_count") or 0) - MAX_ERR_STREAK + 1))


def backoff_stage(task):
    if not task or task.get("status") != "waiting" or not task.get("next_retry_at"):
        return 0
    return _stage(task)


def schedule_probe(task, ts):
    """连续失败次数决定退避档，保留更晚的限流期限和原错误。"""
    task["status"] = "waiting"
    task["err_count"] = max(MAX_ERR_STREAK, int(task.get("err_count") or 0))
    stage = _stage(task)
    task["next_retry_at"] = max(task.get("next_retry_at") or 0, ts + PROBE_DELAYS[stage - 1])
    task["last_note"] = f"连续 {task['err_count']} 次未开卡，稍后自动重试"


def record_retry(task, ts):
    """满卡、限流或对账确认未开卡。前两次沿用各自的档位和池级节拍。"""
    if task["status"] == "waiting" and advance_error_streak(task) >= MAX_ERR_STREAK:
        schedule_probe(task, ts)


def recoverable_trip(task):
    if task.get("pause_requested") or task.get("cancel_requested"):
        return False
    reasons = set(_failure_evidence(task))
    return bool(reasons) and reasons <= RETRYABLE


def attention_title(frozen, tripped, paused, reconcile, waiting):
    if frozen:
        return "主备切换后已冻结自动申请"
    if tripped or paused:
        title = "部分抢卡任务已暂停" if waiting else ("自动抢卡已暂停" if tripped else "自动申请已暂停")
        return title + ("，有实例需确认" if reconcile else "")
    return "有 Colab 实例需确认"


def web_inflight_block(tasks, inflight, endpoints):
    """仅接受可逐笔对应开卡申请的操作号。派单前的匿名清单不会随投递水位更新。"""
    if inflight is not False and inflight is not None and (
            not isinstance(inflight, list) or len(inflight) > 32
            or any(not isinstance(op, str) or not op or len(op) > 80 for op in inflight)):
        return "无法核实在途操作类型"
    remaining = set(inflight or ())
    active = {}
    require_proof = bool(inflight) or any(t.get("status") == "submitting" for t in tasks)
    for task in tasks:
        status = task.get("status")
        if status not in ("submitting", "needs_reconcile"):
            continue
        att = task.get("attempt") or {}
        oid = att.get("op_id")
        if not isinstance(oid, str) or not oid or oid in active:
            return "在途申请缺少唯一操作号"
        if not require_proof:
            continue
        if not att.get("submit_sent") or att.get("refused"):
            return "无法核实在途开卡申请"
        remaining.discard(oid)
        active[oid] = att
    if remaining:
        return "有未核实的在途操作，请等待对账"
    for att in active.values():
        start = att.get("submit_at")
        base = att.get("baseline_endpoints")
        if type(start) not in (int, float) or not math.isfinite(start) or start <= 0:
            return "在途申请缺少可靠的发起时间"
        # 两个时间均来自看板，不能把供给端 observed_at 与看板墙钟比较。
        seen = att.get("baseline_at")
        if type(seen) not in (int, float) or not 0 < seen < start:
            return "缺少开卡申请前的可信会话采样"
        if not isinstance(base, list) or not all(ep in base for ep in endpoints):
            return "无法确认网页实例在开卡申请前已存在，请等待对账"
    return None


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
    return max(int(task.get("try_count") or 0), int(task.get("err_count") or 0), int(bool(task.get("attempt"))))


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
    trimmed = set()
    for task in active[keep:]:
        if backoff_stage(task) and task["next_retry_at"] > now:
            if not keep:
                record(task, "standby", True)
            continue
        trimmed.add(task["id"])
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
