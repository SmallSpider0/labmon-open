"""供给健康、结果抢救和停卡许可。仅计算状态，不执行平台操作。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..i18n import notice
from ..colab_vm_guard import RESULT_RESCUE_HARD_S, RESULT_RESCUE_S
from .model import _card_end, card_slots, managed_unconfirmed_cards, stop_kind, effective_idle_release_s

PROVIDER_OFFLINE_FREEZE_S = 180
SESSION_LIST_ALERT_STREAK = 2
RELEASE_ALERT_GRACE_S = 60
RESCUE_NOTIFY_GRACE_S = 60
GUARD_STATES = ("active", "idle", "rescuing", "releasing", "fallback")
RESULT_STATES = ("not_required", "pending", "confirmed", "failed", "unknown")
RESCUE_KEYS = ("sync_failed", "sync_fail_count", "rescue_started_at", "rescue_until", "rescue_hard_until",
               "guard_reason", "guard_alerted", "release_deadline", "reset_error", "takeover_until")


@dataclass(frozen=True)
class ProviderHealth:
    online: bool
    reconciled: bool
    offline_frozen: bool
    needs_reconcile: bool
    age_s: float | None
    quiet_session_failure: bool


def session_list_failure(prev: Mapping[str, Any], health: ProviderHealth, *, same_process: bool,
                         sessions_ok: bool, error: str | None) -> dict[str, Any]:
    """以上一轮已核对的在线状态为准，本轮重连也只静默首次瞬断。"""
    from .. import colab_cli
    previous = prev.get("session_list_fail_streak", 0) if same_process else 0
    streak = 0 if sessions_ok else previous + 1
    quiet = bool(
        0 < streak < SESSION_LIST_ALERT_STREAK and same_process
        and health.online and health.reconciled and error and colab_cli.summary_kind(error) == "transient"
        and "401" not in error and "403" not in error
    )
    return {"session_list_fail_streak": streak, "quiet_session_failure": quiet}


def provider_health(pstat: Mapping[str, Any], *, now: float) -> ProviderHealth:
    from ..agent import PROVIDER_STALE_S
    last = pstat.get("last_valid_heartbeat_at", pstat.get("last_seen"))
    age = max(0., now - last) if isinstance(last, (float, int)) else None
    online = bool(pstat.get("configured", True) and age is not None and age <= PROVIDER_STALE_S)
    frozen = bool((age is not None and age >= PROVIDER_OFFLINE_FREEZE_S) or pstat.get("offline_latched"))
    ready = bool(pstat.get("reconciled")) and not frozen
    return ProviderHealth(online, ready, frozen, online and not ready, age, bool(pstat.get("quiet_session_failure")))


def dispatch_block_reason(grab: Mapping[str, Any], health: ProviderHealth) -> str | None:
    if grab.get("lease_frozen"):
        return "lease_frozen"
    if health.offline_frozen:
        return "offline"
    if health.needs_reconcile:
        return "reconciling"
    return None if health.online else "stale"


def _vm_stopping(card, rec=None, *, dispatch=True):
    """预约、追加与实际投递共用停止门禁，迟到的旧实例心跳不影响新实例。"""
    if ((dispatch and card.get("disk_block")) or card.get("state") in ("draining_release", "releasing") or card.get("guard_state") in ("releasing", "fallback")
            or any(card.get(k) for k in ("reset_release", "release_claimed", "agent_drained", "release_reason"))):
        return True
    if rec is None and card.get("instance_id") and card.get("host_id"):
        from .. import ephemeral as EP
        from ..state import load_json
        rec = load_json(EP._file(card["host_id"]), None)
    if not rec or rec.get("instance_id") != card.get("instance_id"):
        return False
    pl = rec.get("pool_lease") or {}
    # 旧 Agent 未传 drained 时，临时机为历史收尾兼容默认记真，不能据此阻止全新实例启动。
    return ((dispatch and bool(pl.get("disk_block"))) or any(rec.get(k) for k in ("want_stop", "closing", "release_pending")) or bool(pl and rec.get("drained"))
            or pl.get("warm_state") == "releasing" or bool(pl.get("drained") or pl.get("release_claimed")))


def isolation_ready(hb, card):
    """两端均报告支持才允许发出隔离指令。"""
    return all(peer.get("guard_version") == 1 and type(peer.get("isolation_protocol")) is int
               and peer["isolation_protocol"] == 1 for peer in (hb, card))


def accepts_submitter(card, job):
    """同系统账号不能隔离跨成员读取。未确认副本在机时只给原提交者。"""
    return not card.get("rescue_owner") or card["rescue_owner"] == job.get("submitted_by")


def supply_blocked(pid: str, now: float) -> bool:
    from .. import agent
    return not agent.provider_online(pid, t=now)


def guard_fields(raw: Mapping[str, Any], *, lease_meta: bool = False) -> dict[str, Any]:
    out = {}
    for key, allowed in (("guard_state", GUARD_STATES), ("result_state", RESULT_STATES),
                         ("guard_reason", ("result_unconfirmed", "drive_auth_expired", "missing_target", "runtime_limit", "release_failed"))):
        if raw.get(key) in allowed:
            out[key] = raw[key]
    if raw.get("drive_stage") in ("running", "pushing_ckpt", "finalizing", "pushing_out", "confirmed", "rescuing", "expired"):
        out["drive_stage"] = raw["drive_stage"]
    for key in ("guard_version", "sync_protocol", "isolation_protocol", "sync_fail_count", "rescue_rem_s", "rescue_hard_rem_s"):
        val = raw.get(key)
        if type(val) is int and val >= 0:
            out[key] = val
    if raw.get("disk_block") in ("low", "unknown", ""):
        out["disk_block"] = raw["disk_block"]
    # 仅租约回执携带隔离身份，对账时不能用上报字段覆盖卡片身份。
    if lease_meta and out.get("isolation_protocol") == 1 and type(raw.get("isolated_gen")) is int:
        for key in ("isolated_gen", "job_id"):
            if type(raw.get(key)) is int and raw[key] > 0:
                out[key] = raw[key]
        if isinstance(raw.get("vm_launch_op_id"), str):
            out["vm_launch_op_id"] = raw["vm_launch_op_id"][:128]
    return out


def enter_result_rescue(card: dict[str, Any], *, now: float, reason: str, remaining_s: float | None = None) -> bool:
    if card.get("state") == "releasing" or card.get("result_state") == "confirmed":
        return False
    first = card.get("rescue_started_at") is None
    start = card.setdefault("rescue_started_at", now)
    hard = min(card.get("rescue_hard_until", start + RESULT_RESCUE_HARD_S),
               now + (RESULT_RESCUE_HARD_S if remaining_s is None else remaining_s))
    if card.get("sync_mode") == "auto":
        hard = min(hard, card.get("delivery_until", hard))
    card.update(sync_failed=True, guard_reason=card.get("guard_reason") or reason,
                rescue_until=min(start + RESULT_RESCUE_S, hard - (RESULT_RESCUE_HARD_S - RESULT_RESCUE_S)),
                rescue_hard_until=hard, agent_drained=False)
    return first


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


def all_slots_ended(card: Mapping[str, Any]) -> bool:
    return all(slot.get("compute_state") == "ended" for slot in card_slots(card))


def hold_expired_result(card: dict[str, Any], *, now: float) -> bool:
    """只隔离过期槽。所有槽都退出后，整机才转入保留态。"""
    if card.get("state") == "reconcile_hold" and card.get("hold_from") == "result_unconfirmed":
        return False
    if card.get("slot_states"):
        if not all_slots_ended(card) or not any(delivery_expired(s, now=now) for s in card_slots(card)):
            return False
    else:
        if not delivery_expired(card, now=now) and not (card.get("state") == "releasing" and stop_kind(card) == "delivery_expired"):
            return False
        if card.get("result_state") != "confirmed":
            card.setdefault("guard_reason", "result_unconfirmed")
            if card.get("sync_mode") == "auto":
                card.update(drive_stage="expired", delivery_until=min(now, delivery_deadline(card)))
    card.update(state="reconcile_hold", hold_from="result_unconfirmed", reconcile_reason="交付未确认，已保留实例和租约目录")
    return True


def result_release_decision(card: Mapping[str, Any], *, now: float) -> str:
    if card.get("identity_conflict"):
        return "hold"
    if card.get("slot_states"):
        # 先核对每个槽的退出证据，交付状态不能代替进程退出。
        if not all_slots_ended(card) or any(result_release_decision(s, now=now) != "allow" for s in card_slots(card)):
            return "hold"
        return "allow"
    if delivery_expired(card, now=now) or card.get("sync_failed") or card.get("rescue_started_at") is not None:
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


def freeze_card(card, cause, reason):
    """保留租约、执行身份和交付证据，等同一代次回报。"""
    if card.get("state") == "reconcile_hold" and card.get("hold_from") == cause:
        return False
    card.update(state="reconcile_hold", hold_from=cause, reconcile_reason=reason)
    return True


def reset_requests_release(card):
    """旧版也会为普通回排设置 reset_release，只有手动整机授权可以延续。"""
    return bool(card.get("reset_release")) and stop_kind(card) == "manual"


def release_permit(card, grab, now, *, idle_s=None, manual=False):
    """登记、重派、投递共用。交付和身份是前提，旧排空标志与文案均不授权。"""
    if (card.get("rescue_owner") or card.get("shared_slot") or card.get("identity_conflict") or stop_kind(card) == "delivery_expired"
            or result_release_decision(card, now=now) != "allow"):
        return None
    if manual or stop_kind(card) == "manual":
        return "manual"
    if grab.get("lease_frozen") or card.get("missing_count"):
        return None
    if card.get("orphan"):
        if card.get("adopted") or card.get("session_name") in grab.get("adopted_sessions", {}):
            return None
        return "orphan"
    if card.get("slot_states") or card.get("attempt_id") or card.get("pending_job") or card.get("cancel_prepare"):
        return None
    # 只有物理终点可提前结束保卡。排空和收尾缓冲均由调度端处理。
    end = _card_end(card)
    if end is not None and now >= end:
        return "lifetime"
    since = card.get("idle_since")
    if (idle_s is not None and idle_s >= 0 and isinstance(since, (int, float))
            and (card.get("state") == "warm_idle" or
                 (card.get("state") == "releasing" and card.get("release_kind") == "idle"))
            and now - since >= effective_idle_release_s(card, idle_s)):
        return "idle"
    return None


def reconcile_guard_report_in_tx(card: dict[str, Any], report: Mapping[str, Any], *, now: float) -> bool:
    """调用者已在写事务中核对实例、尝试、租约和代次。"""
    if card.get("state") == "releasing":
        return False
    before = card.copy()
    fields = guard_fields(report)
    if "guard_version" in fields and "isolation_protocol" not in fields:
        card.pop("isolation_protocol", None)
    if card.get("rescue_owner") and card.get("state") == "warm_idle" and not card.get("attempt_id"):
        # 末槽 cleaned 会重复上报。只更新物理盘状态，不能把上一单抢救标记带回空卡。
        if report.get("attempt_id") == card.get("cleaned_attempt_id") and "disk_block" in fields:
            card["disk_block"] = fields["disk_block"]
        return card != before
    if report.get("stage") in ("exited", "sync_failed", "cleaned"):
        fields["compute_state"] = "ended"
    failures = fields.pop("sync_fail_count", None)
    remaining = fields.pop("rescue_hard_rem_s", None)
    fields.pop("rescue_rem_s", None)
    was_confirmed = card.get("result_state") == "confirmed"
    if was_confirmed:
        fields["result_state"] = "confirmed"
    elif card.get("sync_mode") == "auto":
        if remaining is not None:
            card["delivery_until"] = min(card.get("delivery_until", float("inf")), now + remaining)
        if fields.get("result_state") == "confirmed" and not card.get("drive_verified"):
            fields["drive_stage"] = "finalizing"
            fields["result_state"] = "pending"
    effective_rs = fields.get("result_state") or card.get("result_state")
    confirmed = effective_rs == "confirmed"
    if confirmed:
        if card.get("guard_state") == "rescuing":
            card.pop("guard_state")
        if card.get("sync_mode") == "auto":
            fields["drive_stage"] = "confirmed"
        if fields.get("guard_state") == "rescuing" or (
            card.get("guard_state") == "idle" and fields.get("guard_state") == "active"
        ):
            fields.pop("guard_state", None)
        fields.pop("guard_reason", None)
        for key in RESCUE_KEYS:
            card.pop(key, None)
    else:
        if card.get("drive_stage") == "expired":
            fields["drive_stage"] = "expired"
        if fields.get("guard_reason") == "result_unconfirmed" and card.get("guard_reason"):
            fields.pop("guard_reason")
    # 交付未确认期间暂停清理计时，确认回执只重置一次。
    if not was_confirmed and confirmed and card.get("reset_since") is not None and (card.get("sync_mode") == "auto" or card.get("require_drive_sync")):
        card["reset_since"] = now
    card.update(fields)
    if not confirmed and (report.get("stage") == "sync_failed" or fields.get("guard_state") == "rescuing"):
        if card.get("sync_mode") == "auto":
            # 新看门狗按实际上传失败计数，重复心跳不累加。旧端只认明确的失败回报。
            if failures is not None:
                card["sync_fail_count"] = failures
            elif report.get("stage") == "sync_failed":
                card["sync_fail_count"] = card.get("sync_fail_count", 0) + 1
        enter_result_rescue(card, now=now, reason=card.get("guard_reason", "result_unconfirmed"), remaining_s=remaining)
    elif report.get("stage") == "cleaned" and (
        confirmed or not card.get("guard_version") or
        (effective_rs == "not_required" and not card.get("require_drive_sync"))
    ):
        for key in RESCUE_KEYS:
            card.pop(key, None)
        card.pop("require_drive_sync", None)
    return before != card


def rescue_notice(card: dict[str, Any], *, now: float) -> str | None:
    start = card.get("rescue_started_at")
    if (card.get("sync_mode") == "auto" and card.get("guard_reason") == "result_unconfirmed"
            and card.get("sync_fail_count", 0) < 2 and start is not None and now - start < RESCUE_NOTIFY_GRACE_S):
        return None
    if card.get("sync_failed") and not card.get("guard_alerted"):
        card["guard_alerted"] = True
        if card.get("sync_mode") == "auto":
            return notice("rescue_auto")
        if card.get("guard_reason") == "missing_target":
            return notice("rescue_missing")
        return notice("rescue")
    return None


def release_in_grace(card: Mapping[str, Any], *, now: float) -> bool:
    """仅传入已核对归属的池卡，停卡重派不延长宽限。"""
    since = card.get("releasing_since")
    return (isinstance(since, (int, float)) and 0 <= now - since < RELEASE_ALERT_GRACE_S
            and not (card.get("last_stop_error") or card.get("stop_error") or card.get("stop_fail_count")
                     or card.get("guard_reason") == "release_failed" or card.get("release_reason") in ("release_failed", "stop_failed")))


def guard_view(pid: str, grab: Mapping[str, Any], health: ProviderHealth, *, now: float, is_owner: bool) -> dict[str, Any]:
    block = dispatch_block_reason({}, health)
    reason = block
    if health.needs_reconcile:
        reason = None if health.quiet_session_failure else "reconciling"
    out: dict[str, Any] = {"provider_online": block is None, "provider_frozen": health.offline_frozen,
                           "provider_status": reason or "online", "lease_frozen": bool(grab.get("lease_frozen"))}
    cards = managed_unconfirmed_cards(grab, pool_id=pid)
    rescues = [s for c in cards if c.get("state") != "releasing" for s in card_slots(c) if s.get("sync_failed")]
    releasing = any(c.get("state") == "releasing" and not release_in_grace(c, now=now) for c in cards)
    card_alert = "release_unconfirmed" if releasing else "rescuing" if rescues else None
    if is_owner:
        out.update(rescue_hard_until=min((c["rescue_hard_until"] for c in rescues if c.get("rescue_hard_until")), default=None),
                   managed_unconfirmed=len(cards), rescue_count=sum(c.get("state") != "releasing" and
                       any(s.get("sync_failed") for s in card_slots(c)) for c in cards),
                   rescue_until=min((c["rescue_until"] for c in rescues if c.get("rescue_until")), default=None),
                   supply_alert=card_alert or reason,
                   guarded_count=sum(c.get("guard_version") == 1 for c in cards))
    elif card_alert:
        out["supply_block"] = card_alert
    return out
