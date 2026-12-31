"""热卡资格、冻结原因和状态转移。只读本轮证据，由调用方在原事务内执行决定。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..colab_vm_guard import RESULT_RESCUE_HARD_S, recovery_protected, PROOF_TTL, RECOVERY_KEYS, RECOVERY_CANCEL_PROTOCOL


@dataclass(frozen=True)
class HoldRule:
    allow_evidence: frozenset[str]
    recovery_path: str
    forbidden_events: frozenset[str]
    needs_manual: bool
    occupies_capacity: bool = True
    allow_dispatch: bool = False


def _hold(path, *evidence, manual=False):
    # 只有可信清单确认原实例消失才可统一结案，不能借此把旧卡恢复成待命。
    allowed = frozenset((*evidence, "instance_gone"))
    if "cleaned" in allowed:
        allowed |= {"recovery_cancel_release"}
    forbidden = frozenset({"channel_idle", "cancelled_idle", "launch_unstarted", "running", "reset_retry", "dispatch"}) - allowed
    return HoldRule(allowed, path, forbidden, manual)


_CHANNEL = _hold("空卡双端核实，或按原代运行、清理回执结转", "channel_idle", "running", "cleaned")
_START = _hold("原代确认运行或明确未执行后回排", "running", "unstarted")
_LAUNCH = _hold("原实例首次同步、核实从未启动或确认实例消失", "launch_synced", "launch_unstarted")
HOLD_RULES = {
    "agent_offline": _CHANNEL,
    "process_dead": _hold(_CHANNEL.recovery_path, *_CHANNEL.allow_evidence, "reset_retry"),
    "start_uncertain": _START,
    "start_timeout": _START,
    "stale_gen_reject": _START,
    "reset_timeout": _hold("重派同代重置或接收迟到清理回执", "reset_retry", "cleaned"),
    "reset_blocked": _hold("核实同代清理回执", "cleaned"),
    "result_unconfirmed": _hold("确认交付并清理，或同代撤权隔离", "cleaned", "isolated"),
    "cancel_prepare": _hold("原准备撤销回执结转", "prepare_cancelled"),
    "launch_timeout": _LAUNCH,
    "launch_failed": _LAUNCH,
    "target_revoked": _hold("核对冷启预约与实例归属，确认消失后结案", manual=True),
    "register_failed": _hold("核对注册环境，确认实例消失后结案", manual=True),
    "start_failed": _hold("核对启动环境，确认实例消失后结案", manual=True),
    "stopped": _hold("等待平台清单确认原实例消失"),
    "stop_revalidate": _hold("核实未投递撤单和空卡，或等待原实例消失", "cancelled_idle"),
}
CHANNEL_HOLDS = tuple(k for k, rule in HOLD_RULES.items() if "channel_idle" in rule.allow_evidence)


CANCEL_PHASES = ("cancel_pending", "cancel_verified")


def cancelled(progress):
    return bool(progress and ("cancelled_at" in progress or progress.get("cancel_reason")
                              or progress.get("phase") in CANCEL_PHASES))


def supports_cancel(peer):
    value = peer.get("recovery_cancel_protocol")
    return type(value) is int and value == RECOVERY_CANCEL_PROTOCOL


def original_identity(card, p):
    if not all(p.get(k) for k in RECOVERY_KEYS):
        return False
    if card.get("cleaned_attempt_id") == p["attempt_id"] and not card.get("attempt_id"):
        keys = ("host_id", "instance_id", "session_name", "vm_launch_op_id", "endpoint", "lease_id", "lease_gen", "project", "submitted_by")
    elif card.get("reset_attempt_id") == p["attempt_id"] and card.get("reset_lease_id") == p["lease_id"]:
        keys = RECOVERY_KEYS
    else:
        return False
    return all(type(card.get(k)) is type(p[k]) and card[k] == p[k] for k in keys)


def fresh_cancel(p, now):
    verified = p.get("release_verified_at")
    if not supports_cancel(p) or type(verified) not in (int, float) or now is None:
        return False
    return (p.get("phase") == "cancel_verified" and "cancelled_at" in p and p.get("cancel_reason") == "member_revoked"
            and bool(p.get("cancel_probe_id")) and type(p.get("generation")) is int and p["generation"] > 0
            and type(p.get("verified_generation")) is int and p["verified_generation"] == p["generation"]
            and p["cancelled_at"] <= verified <= now < verified + PROOF_TTL)


def recovery_candidate(card, *, event="cleaned"):
    """清理前须满足隔离原因的证据表，清理后只续办尚未确认的交接。"""
    blocked = ("slot_states", "shared_slot", "active_slots", "append_cancel", "cancel_prepare",
               "identity_conflict", "orphan", "missing_count", "stop_delivered", "stop_op_id", "release_kind",
               "manual_stop", "stop_requested", "target_revoked", "revoked", "token_revoked")
    held = card.get("state") == "reconcile_hold" and allows_evidence(card, event)
    if event == "launch_unstarted":
        return held and not stopping(card, dispatch=False) and not any(card.get(k) for k in blocked)
    handoff = card.get("state") == "warm_idle" and card.get("recovery_keep") and card.get("recovery")
    return (bool(held or handoff)
            and card.get("guard_version") == 1 and not stopping(card, dispatch=False)
            and not any(card.get(k) for k in blocked))


def allows_evidence(card, event):
    rule = HOLD_RULES.get(card.get("hold_from"))
    return bool(rule and event in rule.allow_evidence)


def accepts_submitter(card, job):
    """同系统账号不能隔离跨成员读取。未确认副本在机时只给原提交者。"""
    return not card.get("rescue_owner") or card["rescue_owner"] == job.get("submitted_by")


def delivery_deadline(card: Mapping[str, Any]) -> float:
    hard = card.get("rescue_hard_until", float("inf"))
    if "delivery_until" in card:
        return min(hard, card["delivery_until"])
    if card.get("state") in ("resetting", "draining_release") and card.get("reset_since") is not None:
        return min(hard, float(card["reset_since"]) + RESULT_RESCUE_HARD_S)
    return hard


def delivery_expired(card: Mapping[str, Any], *, now: float) -> bool:
    """单次交付到期不代表计算已退出，也不授予物理释放权。"""
    if card.get("result_state") == "confirmed":
        return False
    if card.get("drive_stage") == "expired" or card.get("hold_from") == "result_unconfirmed":
        return True
    if card.get("sync_mode") == "auto":
        return now >= delivery_deadline(card)
    return now >= card.get("rescue_hard_until", float("inf"))


def slot_result_release_decision(card: Mapping[str, Any], *, now: float) -> str:
    """单槽交付核验。整卡有余槽时由 guard 逐槽汇总。"""
    if card.get("result_held") or delivery_expired(card, now=now) or card.get("sync_failed") or card.get("rescue_started_at") is not None:
        return "hold"
    if card.get("sync_mode") == "auto" and (card.get("result_state") != "confirmed" or not card.get("drive_verified")):
        return "hold"
    if card.get("guard_version") and card.get("state") in ("busy", "start_pending") and (
        card.get("guard_state") == "active" and not card.get("agent_drained")
    ):
        return "hold"
    if card.get("result_state") in ("pending", "failed") or (
        card.get("require_drive_sync") and card.get("result_state") != "confirmed"
    ):
        return "rescue"
    return "allow"


@dataclass(frozen=True)
class Eligibility:
    outcome: str
    reason: str


def stopping(card, *, dispatch):
    """停止中的卡不能接单。磁盘限制只阻止派发，不阻止核实空闲后正常释放。"""
    return bool((dispatch and card.get("disk_block")) or card.get("state") in ("draining_release", "releasing")
                or card.get("guard_state") in ("releasing", "fallback")
                or any(card.get(k) for k in ("reset_release", "release_claimed", "agent_drained", "release_reason")))


START_FIELDS = ("start_op_payload", "start_binding", "start_requests", "start_deadline", "start_accepted_at")


def _idle_blocker(card, now):
    """排除看似空闲但仍有执行、交付或停机证据的卡。隔离后的副本另按提交者处理。"""
    if card.get("identity_conflict") or card.get("orphan"):
        return "identity"
    if (any(card.get(k) for k in ("recovery", "slot_states", "shared_slot", "active_slots", "active_attempt_ids", "local_busy"))
            or any(card.get(k) is not None for k in (
                "attempt_id", "job_id", "pending_job", *START_FIELDS,
                "reset_gen", "reset_attempt_id", "reset_lease_id", "cancel_prepare", "append_cancel", "last_cleanup",
                "execution_gen", "reset_since"))
            or card.get("compute_state") not in (None, "ended")):
        return "occupied"
    if (stopping(card, dispatch=False) or card.get("guard_state") == "active" or any(card.get(k) for k in (
            "stop_op_id", "release_kind",
            "stop_requested", "release_after_cancel", "hold_after_cancel", "manual_stop", "reset_error"))):
        return "stopping"
    if (card.get("guard_state") == "rescuing" or card.get("sync_revoked") or card.get("isolation_gen")
            or card.get("drive_stage") not in (None, "confirmed")
            or (card.get("guard_version") and card.get("result_state") == "unknown")
            or slot_result_release_decision(card, now=now if now is not None else 0) != "allow"):
        return "result"
    return None


def card_eligibility(card, job=None, *, now=None, hardware_ok=False, lifetime_ok=False, match_only=False,
                     queue_full=False, budget_ok=True, occupied=False):
    """无任务时判定空卡能否释放。拼卡和推演只问匹配，执行占用由各自的槽位核对。"""
    if card is not None:
        if not match_only:
            if card.get("state") != "warm_idle":
                return Eligibility("hold", "state")
            blocker = _idle_blocker(card, now)
            if blocker or occupied:
                return Eligibility("hold", blocker or "occupied")
        if not accepts_submitter(card, job or {}) or (card.get("rescue_owner") and card.get("disk_block")):
            return Eligibility("hold", "rescue_owner")
        if card.get("disk_block"):
            return Eligibility("releasable", "disk_block")
        if not match_only and card.get("warm_agent_ready") and not card.get("instance_id"):
            return Eligibility("keep_idle", "await_identity")
    if job is None:
        return Eligibility("releasable", "no_job")
    if queue_full:
        return Eligibility("releasable", "queue_full")
    if not job.get("eligible", True):
        return Eligibility("releasable", "job_ineligible")
    if not hardware_ok:
        return Eligibility("releasable", "hardware")
    if not lifetime_ok:
        return Eligibility("releasable", "lifetime")
    if not budget_ok:
        return Eligibility("releasable", "budget")
    return Eligibility("dispatchable", "matched")


# 仅撤去本轮自然空闲停止写入的字段，保留空闲起点和物理租约身份。
STOP_RETRY_FIELDS = ("stop_fail_count", "stop_timeout_count", "last_stop_error", "release_alerted")
STOP_FIELDS = ("stop_op_id", "release_kind", "release_reason", "releasing_since", "releasing_at",
               "release_prov_base", "stop_delivered", "next_stop_retry_at", "cancelled_stop_op_id", *STOP_RETRY_FIELDS)


def idle_projection(card):
    """只用于复核原空卡。能否真正回到待命由转移表决定。"""
    idle = dict(card, state="warm_idle")
    for key in STOP_FIELDS:
        idle.pop(key, None)
    return idle


@dataclass(frozen=True)
class Decision:
    state: str
    allowed: bool
    reason: str
    actions: tuple[str, ...]
    message: str


# 状态边与调用方提供的证据分开，登记动作仍由原事务执行。
_EDGES = {
    "freeze": (("warm_idle", "launching", "start_pending", "busy", "resetting", "draining_release",
                "releasing", "reconcile_hold"), "reconcile_hold", "冻结复核"),
    "running": (("start_pending", "busy", "reconcile_hold"), "busy", "本代已确认运行"),
    "recovery_cancel_release": (("reconcile_hold", "warm_idle"), "releasing", "核实原实例后手动释卡"),
    "idle_stop": (("warm_idle", "releasing"), "releasing", "登记空闲停卡"),
    "launch_unstarted": (("reconcile_hold",), "warm_idle", "确认未启动，解除预约"),
    "prepare_cancelled": (("reconcile_hold",), "warm_idle", "已确认撤销输入准备"),
    "channel_idle": (("reconcile_hold",), "warm_idle", "通道恢复，已核实空闲"),
    "cancelled_idle": (("releasing", "reconcile_hold"), "warm_idle", "已撤销未投递的空闲停卡"),
    "reset_retry": (("reconcile_hold",), "resetting", "按原代次重派清理"),
}


def pending_cancel(card):
    return card.get("append_cancel") or card.get("cancel_prepare")


def cancel_idle_projection(card):
    idle = dict(card, state="warm_idle")
    for key in ("cancel_prepare", "append_cancel", "cancel_progress", "hold_from", "reconcile_reason",
                "hold_after_cancel", "channel_lost_at"):
        idle.pop(key, None)
    if idle.pop("release_after_cancel", False):
        for key in ("release_reason", "release_kind", "manual_stop"):
            idle.pop(key, None)
    return idle


def _stop_unverified(card):
    return (card.get("release_kind") != "idle" or card.get("stop_delivered") is not False
                or not card.get("cancelled_stop_op_id") or card.get("stop_op_id")
                or card.get("stop_fail_count") or card.get("last_stop_error") or card.get("stop_error")
                or not isinstance(card.get("idle_since"), (int, float)))


def _unstarted_idle(card, proof):
    # 只豁免准备阶段的初始 unknown。其余执行、结果和停止证据仍由空卡资格统一拦截。
    blocked = ("process_started", "remote_pid", "agent_launched", "warm_agent_ready", "guard_version", "guard_state",
               "recovery_keep", "rescue_owner", "isolated_gen", "guard_reason", "delivery_until", "drive_verified",
               "prepare_until", "prepared_launch", "prepare_failed", "sync_fail_count", "rescue_until", "rescue_hard_until",
               "want_stop", "stop_by", "release_pending", "cancel_release", "cancelled_stop_op_id")
    if not recovery_candidate(card, event="launch_unstarted") or any(card.get(k) for k in blocked):
        return None
    stage = "ready" if card.get("sync_mode") == "auto" else None
    if (proof.get("reservation_verified") is not True or card.get("drive_stage") != stage
            or card.get("result_state") != "unknown" or card.get("compute_state") is not None):
        return None
    return dict(card, state="warm_idle", pending_job=None, job_id=None, attempt_id=None,
                drive_stage=None, sync_mode=None, require_drive_sync=False, result_state="not_required")


def _idle_decision(card, event, proof, now):
    idle = dict(card, state="warm_idle")
    if event == "launch_unstarted":
        idle = _unstarted_idle(card, proof)
        if not idle:
            return None, "launch_unverified"
    if event == "prepare_cancelled":
        if not proof.get("cancel_verified"):
            return None, "cancel_unverified"
        idle = cancel_idle_projection(card)
    if event == "cancelled_idle":
        if _stop_unverified(card):
            return None, "stop_unverified"
        idle = idle_projection(card)
    if card_eligibility(idle, now=now).outcome != "releasable":
        return None, "protected"
    return idle, None


def cancel_projection(card, generation, now):
    """仅供手动核验使用，原卡的恢复保护由登记停卡的事务消费。"""
    p = card.get("recovery") or {}
    if type(generation) is not int or not fresh_cancel(p, now) or generation != p["generation"]:
        return None
    if not original_identity(card, p):
        return None
    if not recovery_candidate(card) or any(card.get(k) for k in (
            "rescue_owner", "isolated_gen", "isolation_gen", "sync_revoked", "pending_job", "active_attempt_ids", "local_busy")):
        return None
    projected = dict(card)
    projected.pop("recovery")
    projected.pop("recovery_keep", None)
    if projected.get("drive_stage") == "expired" or slot_result_release_decision(projected, now=now) != "allow":
        return None
    return projected


def _cancel_permitted(card, policy, proof, now):
    return policy == "manual" and proof.get("release_ready") is True and cancel_projection(card, proof.get("generation"), now)


def _freeze_actions(card, cause, held, now):
    if cause in CHANNEL_HOLDS:
        if held and not allows_evidence(card, "channel_idle"):
            return (), "protected_hold"
        if (now is not None and now > card.get("channel_lost_at", 0) and not card.get("attempt_id")
                and not card.get("pending_job") and not card.get("reset_gen")):
            return ("refresh_channel",), None
        if held:
            return (), "unchanged"
    elif held and card.get("hold_from") == cause:
        return (), "unchanged"
    return (), None


def transition(card, event, *, evidence=None, policy=None, now=None):
    """不修改卡片。拒绝时保持原状态，且不产生任何动作。"""
    state = card.get("state")
    proof = evidence or {}
    edge = _EDGES.get(event)

    def reject(reason):
        return Decision(state, False, reason, (), "保持原状态")

    if not edge or state not in edge[0]:
        return reject("illegal_edge")
    _, target, message = edge
    held = state == "reconcile_hold"
    actions: tuple[str, ...] = ()
    if event == "freeze":
        cause = proof.get("cause")
        if cause not in HOLD_RULES:
            return reject("unknown_hold")
        actions, error = _freeze_actions(card, cause, held, now)
        if error:
            return reject(error)
    elif event == "idle_stop":
        if recovery_protected(card) or card.get("missing_count") or policy != "idle" or (state == "releasing" and card.get("release_kind") != "idle"):
            return reject("no_permit")
        if card_eligibility(idle_projection(card) if state == "releasing" else card, now=now).outcome != "releasable":
            return reject("protected")
        actions = ("enqueue_stop",)
    elif held and not allows_evidence(card, event):
        return reject("wrong_evidence")
    elif event == "recovery_cancel_release":
        if not _cancel_permitted(card, policy, proof, now):
            return reject("no_permit")
        actions = ("consume_recovery", "enqueue_stop")
    elif event == "running":
        if not proof.get("lease_matched") or card.get("reset_gen"):
            return reject("lease_unverified")
        actions = ("clear_start",)
    elif event == "reset_retry":
        if not card.get("reset_gen") or not proof.get("ready"):
            return reject("reset_unverified")
        actions = ("retry_reset",)
    else:
        if card.get("missing_count") or not proof.get("idle_verified"):
            return reject("idle_unverified")
        _, error = _idle_decision(card, event, proof, now)
        if error:
            return reject(error)
        if event == "cancelled_idle":
            actions = ("clear_stop",)
    return Decision(target, True, event, actions, message)
