"""供给健康、租约身份、空卡恢复与停卡许可。仅计算状态，不执行平台操作。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .. import store as DB
from ..ephemeral_fields import EphemeralError
from ..i18n import notice
from ..colab_vm_guard import RESULT_RESCUE_HARD_S, RESULT_RESCUE_S
from ..state import load_json
from . import card_lifecycle, quota
from .card_lifecycle import (
    STOP_FIELDS, idle_projection, allows_evidence,
    delivery_deadline, delivery_expired, transition,
)
from .model import (
    LIVE_SESSION_STATUSES, GRAB_LAUNCH_FAIL_TRIP, _card_end, _json_loads_dict, _queue_cancel_in_tx, card_slots, effective_idle_release_s, is_pool_owned_session,
    idle_session, managed_unconfirmed_cards, reconciled_sessions, session_changes_blocked, stop_kind, web_binding,
)

CHANNEL_HOLDS = card_lifecycle.CHANNEL_HOLDS
accepts_submitter = card_lifecycle.accepts_submitter
PROVIDER_OFFLINE_FREEZE_S = 180
SESSION_LIST_ALERT_STREAK = 2
RELEASE_ALERT_GRACE_S = 60
RESCUE_NOTIFY_GRACE_S = 60
GUARD_STATES = ("active", "idle", "rescuing", "releasing", "fallback")
RESULT_STATES = ("not_required", "pending", "confirmed", "failed", "unknown")
RESCUE_KEYS = ("sync_failed", "sync_fail_count", "rescue_started_at", "rescue_until", "rescue_hard_until",
               "guard_reason", "guard_alerted", "release_deadline", "reset_error", "takeover_until")


STATS_KINDS = ("auth", "proxy", "offline", "transient", "limited", "other")
STATS_CHANNELS = ("usage", "drive")


def _stats_error_kind(kind):
    if kind == "timeout":
        return "transient"
    return kind if kind in STATS_KINDS else "other"


def stats_sample(previous, at, *, ok, kind=None):
    """只记录一次真实尝试。手动查询和周期采集共用同一计数。"""
    prev = previous or {}
    return {
        "last_attempt_at": at,
        "last_success_at": at if ok else prev.get("last_success_at"),
        "fail_streak": 0 if ok else prev.get("fail_streak", 0) + 1,
        "error_kind": None if ok else _stats_error_kind(kind),
    }


def _stats_time(value, now):
    if type(value) in (int, float) and 0 < value <= now + 60:
        return round(value, 3)
    return None


def _stats_channel(raw, now):
    if not isinstance(raw, Mapping):
        return None
    attempt = _stats_time(raw.get("last_attempt_at"), now)
    success = _stats_time(raw.get("last_success_at"), now)
    count = raw.get("fail_streak")
    if not attempt or type(count) is not int or count < 0 or (success and success > attempt):
        return None
    if not count:
        return stats_sample(None, attempt, ok=True) if success == attempt and not raw.get("error_kind") else None
    kind = raw.get("error_kind")
    return dict(last_attempt_at=attempt, last_success_at=success, fail_streak=count,
                error_kind=_stats_error_kind(kind))


def merge_stats_health(previous, incoming, *, now):
    """只接收两组白名单字段，按各自采样时间合并。相同时刻的回执和心跳只生效一次。"""
    if not isinstance(incoming, Mapping):
        return None
    result = {}
    for key in STATS_CHANNELS:
        old = _stats_channel((previous or {}).get(key), now)
        new = _stats_channel(incoming.get(key), now)
        if old and (not new or old["last_attempt_at"] >= new["last_attempt_at"]):
            new = old
        elif old and old["last_success_at"] and (new["last_success_at"] or 0) < old["last_success_at"]:
            new["last_success_at"] = old["last_success_at"]
        result[key] = new
    return result if any(result.values()) else None


def _stats_status(sample, now, stale_s):
    if sample["error_kind"] in ("auth", "proxy"):
        return sample["error_kind"]
    if sample["last_success_at"] and now - sample["last_success_at"] >= stale_s:
        return "stale"
    if sample["fail_streak"] >= 3:
        return "failed"
    return "retrying" if sample["fail_streak"] else "ok"


def stats_health_view(raw, *, now, stale_s=quota.COLAB_SYNC_STALE_S):
    """只供池主展示。默认两个正常采样周期无成功即过期，零速率也检查。"""
    result = merge_stats_health(None, raw, now=now)
    if not result:
        return None
    priority = ("ok", "retrying", "stale", "failed", "proxy", "auth")
    status, issue = "ok", None
    for key in STATS_CHANNELS:
        sample = result[key]
        if sample:
            current = sample["status"] = _stats_status(sample, now, stale_s)
            if priority.index(current) > priority.index(status):
                status = current
                issue = key if current != "retrying" else None
    return dict(result, status=status, issue=issue)


@dataclass(frozen=True)
class ProviderHealth:
    online: bool
    reconciled: bool
    offline_frozen: bool
    needs_reconcile: bool
    age_s: float | None
    quiet_session_failure: bool
    reconcile_failed: bool


def session_list_failure(prev: Mapping[str, Any], health: ProviderHealth, *, same_process: bool,
                         sessions_ok: bool, error: str | None) -> dict[str, Any]:
    """以上一轮已核对的在线状态为准，本轮重连也只静默首次瞬断。"""
    from .. import colab_cli
    previous = prev.get("session_list_fail_streak", 0) if same_process else 0
    streak = 0 if sessions_ok else previous + 1
    quiet = bool(
        0 < streak < SESSION_LIST_ALERT_STREAK and same_process
        and health.online and health.reconciled and error and colab_cli.summary_kind(error) in ("transient", "proxy")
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
    pending = online and not ready
    since = pstat.get("unreconciled_since")
    failed = pending and not frozen and since is not None and now - since >= PROVIDER_OFFLINE_FREEZE_S
    return ProviderHealth(online, ready, frozen, pending, age, bool(pstat.get("quiet_session_failure")), failed)


def dispatch_block_reason(grab: Mapping[str, Any], health: ProviderHealth) -> str | None:
    if grab.get("lease_frozen"):
        return "lease_frozen"
    if health.offline_frozen:
        return "offline"
    if health.needs_reconcile:
        return "reconcile_failed" if health.reconcile_failed else "reconciling"
    return None if health.online else "stale"


def _vm_stopping(card, rec=None, *, dispatch=True):
    """预约、追加与实际投递共用停止门禁，迟到的旧实例心跳不影响新实例。"""
    if card_lifecycle.stopping(card, dispatch=dispatch):
        return True
    if rec is None and card.get("instance_id") and card.get("host_id"):
        from .. import ephemeral as EP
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


def supply_blocked(pid: str, now: float) -> bool:
    from .. import agent
    return not agent.provider_online(pid, t=now)


def idle_evidence_blocked(item):
    """卡片和原始租约回报共用。白名单过滤不能把异常或未完成阶段当作空闲。"""
    return (item.get("drive_stage") not in (None, "confirmed") or item.get("compute_state") not in (None, "ended")
            or any(item.get(k) for k in (
                "local_busy", "stop_requested", "release_claimed", "reset_error", "sync_revoked", "isolation_gen",
                "isolated_gen", "rescue_owner", "guard_reason", "sync_failed", "active_slots", "active_attempt_ids")))


def guard_fields(raw: Mapping[str, Any], *, lease_meta: bool = False) -> dict[str, Any]:
    out = {}
    for key, allowed in (("guard_state", GUARD_STATES), ("result_state", RESULT_STATES),
                         ("guard_reason", ("result_unconfirmed", "drive_auth_expired", "missing_target", "runtime_limit", "release_failed"))):
        if raw.get(key) in allowed:
            out[key] = raw[key]
    if raw.get("drive_stage") in ("running", "pushing_ckpt", "finalizing", "pushing_out", "confirmed", "rescuing", "expired"):
        out["drive_stage"] = raw["drive_stage"]
    for key in ("guard_version", "sync_protocol", "recovery_protocol", "recovery_cancel_protocol", "isolation_protocol", "sync_fail_count", "rescue_rem_s", "rescue_hard_rem_s"):
        val = raw.get(key)
        if type(val) is int and val >= 0:
            out[key] = val
    if raw.get("disk_block") in ("low", "unknown", ""):
        out["disk_block"] = raw["disk_block"]
    if lease_meta and raw.get("warm_state") == "warm_idle" and idle_evidence_blocked(raw):
        out["idle_blocked"] = True
    # 仅租约回执携带隔离身份，对账时不能用上报字段覆盖卡片身份。
    if lease_meta and out.get("isolation_protocol") == 1 and type(raw.get("isolated_gen")) is int:
        for key in ("isolated_gen", "job_id"):
            if type(raw.get(key)) is int and raw[key] > 0:
                out[key] = raw[key]
        if isinstance(raw.get("vm_launch_op_id"), str):
            out["vm_launch_op_id"] = raw["vm_launch_op_id"][:128]
    return out


def _lease_labels(raw, out):
    for k in ("pool_id", "instance_id", "lease_id", "attempt_id", "project", "stage", "reset_error", "work_dir", "jobs_name"):
        v = raw.get(k)
        if isinstance(v, str) and v.strip():
            out[k] = v.strip()[:256]


def _lease_counters(raw, out):
    for ik in ("lease_gen", "prev_gen"):
        iv = raw.get(ik)
        if isinstance(iv, int) and not isinstance(iv, bool):
            out[ik] = max(0, int(iv))
    for bk in ("keepalive_idle", "start_safe", "drained", "autonomous_timeout"):
        bv = raw.get(bk)
        if isinstance(bv, bool):
            out[bk] = bv
    dl = raw.get("deadlines")
    if isinstance(dl, dict):
        out["deadlines"] = {
            dk: round(float(dl[dk]), 1)
            for dk in ("idle_rem_s", "task_rem_s", "release_rem_s")
            if isinstance(dl.get(dk), (int, float)) and not isinstance(dl.get(dk), bool)
        }


def _lease_slots(items, instance_id):
    if not isinstance(items, list):
        return []
    return [s for item in items if (s := norm_pool_lease_meta(item, nested=True))
            and s.get("attempt_id") and s.get("instance_id") == instance_id]


def _cancel_guard(raw, out):
    from ..colab_vm_isolation import cancel_guard_summary
    proof = raw.get("cancel_guard")
    if isinstance(proof, dict) and not raw.get("release_claimed"):
        out.update(cancel_guard_summary(proof.get("launch"), proof.get("prepare"), proof.get("gen"), proof.get("cancelled")))


def norm_pool_lease_meta(raw: object, *, nested: bool = False) -> dict | None:
    """白名单规范化 Colab 池热卡租约状态摘要（#1171 / P0-E / P1-B / P1-E）。"""
    if not isinstance(raw, dict):
        return None
    ws = str(raw.get("warm_state") or "").strip()
    if ws not in ("warm_idle", "starting", "busy", "start_failed", "start_uncertain", "resetting", "reset_blocked", "releasing"):
        return None
    out: dict = {"warm_state": ws}
    _lease_labels(raw, out)
    out.update(guard_fields(raw, lease_meta=True))
    _lease_counters(raw, out)
    _cancel_guard(raw, out)
    if not nested and isinstance(raw.get("active_slots"), list):
        if type(raw.get("slot_protocol")) is int and raw["slot_protocol"] == 1:
            out["slot_protocol"] = 1
        for key in ("active_slots", "completed_slots"):
            out[key] = _lease_slots(raw.get(key), out.get("instance_id"))
        out["active_attempt_ids"] = [s["attempt_id"] for s in out["active_slots"]]
    return out


def reported_lease(meta, rec):
    if "pool_lease" in meta:
        return norm_pool_lease_meta(meta["pool_lease"])
    lease = rec.get("pool_lease")
    if lease:
        lease["stale"] = True  # 缺报时只留作日志对账，不能据此解冻。
    return lease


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


def all_slots_ended(card: Mapping[str, Any]) -> bool:
    return all(slot.get("compute_state") == "ended" for slot in card_slots(card))


def result_release_decision(card: Mapping[str, Any], *, now: float) -> str:
    if card.get("identity_conflict"):
        return "hold"
    if card.get("slot_states"):
        # 先核对每个槽的退出证据，交付状态不能代替进程退出。
        if not all_slots_ended(card) or any(result_release_decision(s, now=now) != "allow" for s in card_slots(card)):
            return "hold"
        return "allow"
    return card_lifecycle.slot_result_release_decision(card, now=now)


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
    return freeze_card(card, "result_unconfirmed", "交付未确认，已保留实例和租约目录")


def freeze_card(card, cause, reason, *, now=None):
    """保留租约、执行身份和交付证据，等同一代次回报。"""
    decision = transition(card, "freeze", evidence={"cause": cause}, now=now)
    if not decision.allowed:
        return False
    if "refresh_channel" in decision.actions:
        card["channel_lost_at"] = now
        if card.get("state") == decision.state:
            return True
    card.update(state=decision.state, hold_from=cause, reconcile_reason=reason)
    if card_lifecycle.allows_evidence(card, "launch_synced") and now is not None:
        card.setdefault("launch_probe_hold_at", now)
    return True


def _occupied_identities(conn, pid):
    return {v for row in conn.execute(
        "SELECT host_id, instance_id FROM colab_attempts WHERE pool_id=? AND status IN ('running','stopping') "
        "UNION SELECT host_id, instance_id FROM colab_leases WHERE pool_id=? AND state IN ('active','releasing')",
        (pid, pid)) for v in row if v}


def may_have_started(slot):
    """启动未确认仍可能已执行。准备撤销和重置超时另有既定的对账路径。"""
    return slot.get("state") in ("busy", "start_pending") or (
        slot.get("state") == "reconcile_hold" and not slot.get("reset_gen") and
        allows_evidence(slot, "running"))


def _sync_lease_scope_aid(rec: Mapping[str, Any]) -> tuple[str | None, Mapping[str, Any] | None]:
    """提取同步记录顶层声明的租约 attempt_id 与 pool_lease 摘要，供日志/终态防串账核对（P0-A）。"""
    pl = rec.get("pool_lease") if isinstance(rec.get("pool_lease"), Mapping) else None
    pl_aid = str(pl.get("attempt_id") or "").strip() if pl else ""
    rec_aid = str(rec.get("attempt_id") or "").strip()
    return (pl_aid or rec_aid or None), pl


def _online_pool_agent_host(
    hid: str,
    instance_id: str | None = None,
    *,
    t: float | None = None,
    attempt_id: str | None = None,
) -> dict[str, Any] | None:
    """若目标 Colab 池临时 Agent 当前在线且 instance_id 匹配，返回可供 link_for 使用的宿主配置。"""
    if not hid:
        return None
    from .. import agent as AG
    from .. import ephemeral as EP
    rec = load_json(EP._file(hid), None)
    if not isinstance(rec, dict) or rec.get("state") != "online":
        return None
    if instance_id and rec.get("instance_id") != instance_id:
        return None
    if attempt_id:
        scope, pl = _sync_lease_scope_aid(rec)
        if (scope and scope != attempt_id and attempt_id not in (pl or {}).get("active_attempt_ids", [])) or (pl and pl.get("warm_state") == "warm_idle"):
            return None
    if not AG.is_online(hid, t=t):
        return None
    host = EP.active_agent_host(hid, t=t)
    return host if not instance_id or (host and host.get("instance_id") == instance_id) else None


def had_idle_agent(card):
    return bool(card.get("warm_agent_ready") or card.get("agent_launched") or card.get("recovery_keep"))


def refresh_idle_agent(card, now):
    """已启动是历史事实，只有当前实例的普通通道在线才可复用。"""
    iid = card.get("instance_id")
    ready = bool(iid and _online_pool_agent_host(card.get("host_id"), iid, t=now) is not None)
    if card.get("warm_agent_ready") is ready:
        return False
    if card.get("warm_agent_ready"):
        card["agent_launched"] = True
    card["warm_agent_ready"] = ready
    return True


def _offline_idle(card, session, occupied, now):
    """换代须同时核实原会话空闲、没有库内占用且没有其他实例接管宿主。"""
    from .. import ephemeral
    from ..colab_vm_guard import RECOVERY_TTL
    hid, iid = card.get("host_id"), card.get("instance_id")
    if not hid or not iid or hid in occupied or iid in occupied or card.get("recovery") or card.get("missing_count"):
        return False
    if card.get("recovery_keep") and now < (card.get("idle_since") or now) + RECOVERY_TTL:
        return False
    if not idle_session(card, session) or session.get("instance_id") not in (None, iid) or _online_pool_agent_host(hid, iid, t=now):
        return False
    return _inactive_agent(card, load_json(ephemeral._file(hid), None))


def unused_launch_agent(rec):
    """预注册退役前与网页卡再次接单前，都不得有真实同步、任务或租约。"""
    blocked = ("jobs", "lost_jobs", "unmatched_running", "attempt_id", "pool_job_id", "pool_lease", "lease_id",
               "active_slots", "active_attempt_ids", "want_stop", "release_pending")
    return (rec.get("synced_once") is False and not any(rec.get(k) for k in blocked)
            and not any(g.get("mem_used") for g in rec.get("gpus") or ()))


def _retired_web_launch(card, rec):
    """回排后网页清单恢复前代空绑定，临时机文件仍指向刚退役的预注册。"""
    retired = card.get("launch_probe_retired") or {}
    return (card.get("state") == "warm_idle" and web_binding(card.get("session_name"), card)
            and rec.get("host_id") == card["host_id"] and rec.get("closing") is True
            and rec.get("state") == "down" and unused_launch_agent(rec)
            and all(retired.get(k) and retired[k] == rec.get(k) for k in ("instance_id", "expected_launch_op_id")))


def _inactive_agent(card, rec):
    if not rec:
        return True
    return ((rec.get("instance_id") == card["instance_id"] or _retired_web_launch(card, rec)) and rec.get("state") != "releasing"
            and not _vm_stopping(card, rec) and not rec.get("unmatched_running")
            and not any(j.get("status") == "running" for j in rec.get("jobs") or ())
            and not any(g.get("mem_used") for g in rec.get("gpus") or ()))


def _idle_inflight(provider, grab, idle):
    """只排除已收到执行不明回执、转为只读复核的另一台卡。未知操作仍按全池拦截。"""
    pending = set(provider.get("inflight_ops") or ())
    if not pending:
        return False
    for card in grab["warm_cards"].values():
        oid = card.get("launch_op_id")
        if (oid in pending and DB.launch_reserved(card) and card.get("launch_claimed") == oid
                and card.get("launch_probe_code") == "probe_error" and not card.get("identity_conflict")
                and all(card.get(k) and idle.get(k) and card[k] != idle[k]
                        for k in ("session_name", "endpoint", "host_id", "instance_id"))):
            pending.remove(oid)
    return bool(pending)


def can_restart_idle(pid, grab, card, provider, occupied, now):
    if _idle_inflight(provider, grab, card) or session_changes_blocked(provider, grab, pid):
        return False
    live = reconciled_sessions(provider, grab["warm_cards"])
    return bool(live and _offline_idle(card, live.get(card["session_name"], {}), occupied, now))


def _card_matches_pool_lease_identity(
    card: Mapping[str, Any],
    *,
    hid: str,
    iid: str | None,
    pl_aid: str,
    pl_lid: str,
    pl_gen: int | None,
    allow_auto_timeout: bool = False,
    upload: bool = False,
    cleaned: bool = False,
) -> bool:
    """在 SQLite 写事务内严格比对四元组 (instance_id, attempt_id, lease_id, lease_gen)（P0-02 / P1-B / P1-E）：
    - 处于活跃/待确认态的热卡，必填身份字段任一缺失或不匹配一律返回 False；
    - 仅当 allow_auto_timeout=True 且热卡为 busy 时，允许 Agent 自主超时上报的下一代 (lease_gen == card_gen + 1) 进入受控超时收敛。"""
    if str(card.get("host_id") or "") != hid:
        return False
    c_iid = str(card.get("instance_id") or "").strip()
    if not c_iid or not iid or c_iid != iid:
        return False
    st = str(card.get("state") or "")
    active_st = st in ("start_pending", "busy", "resetting", "draining_release", "reconcile_hold")
    use_reset_gen = (st in ("resetting", "draining_release")
                     or (st in ("releasing", "reconcile_hold") and bool(card.get("reset_gen"))))
    c_gen_raw = card.get("reset_gen") if use_reset_gen else card.get("lease_gen")
    c_gen = int(c_gen_raw) if isinstance(c_gen_raw, int) and not isinstance(c_gen_raw, bool) else 0
    if active_st or c_gen > 0:
        if type(pl_gen) is not int or pl_gen <= 0 or c_gen <= 0:
            return False
        # 同一尝试逐次递增的重置均可能有在途尾记录。控制回执只认最新一代。
        execution = upload and use_reset_gen and int(card.get("execution_gen") or c_gen) <= pl_gen < c_gen
        if pl_gen != c_gen and not execution and not (allow_auto_timeout and may_have_started(card) and pl_gen == c_gen + 1):
            return False
    c_aid = str(card.get("reset_attempt_id") or card.get("attempt_id") or "").strip()
    # 仅空卡复核和已解绑卡的重复回报可用末次清理身份，不赋予上传、启动或重置权限。
    if not c_aid and not use_reset_gen and (cleaned or st == "warm_idle"):
        c_aid = str(card.get("cleaned_attempt_id") or "").strip()
    if active_st or c_aid:
        if not c_aid or not pl_aid or pl_aid != c_aid:
            return False
    c_lid = str(card.get("reset_lease_id") or card.get("lease_id") or "").strip()
    if active_st or c_lid:
        if not c_lid or not pl_lid or pl_lid != c_lid:
            return False
    return True


def _blocked_idle_pair(card, pl):
    summary = pl.get("cancel_guard") or {}
    return (idle_evidence_blocked(card) or idle_evidence_blocked(pl) or summary.get("prepare")
            or summary.get("launch") not in (None, card.get("vm_launch_op_id")))


def _idle_lease_matches(card, pl, session, provider):
    """首单前没有尝试身份。已跑过的卡只认本实例末次清理的原代回执。"""
    if pl.get("warm_state") != "warm_idle" or pl.get("keepalive_idle") is False or pl.get("idle_blocked"):
        return False
    if _blocked_idle_pair(card, pl):
        return False
    # 单独升级供给端不改变旧 VM 的普通清理协议。已启用隔离的 VM 不能按旧协议降级。
    if (card.get("isolation_protocol") or pl.get("isolation_protocol")) and not (
            isolation_ready(provider, card) and isolation_ready(provider, pl)):
        return False
    if not card.get("cleaned_attempt_id"):
        return (not card.get("vm_init_attempt_id") and not pl.get("stage") and pl.get("lease_gen") == 0
                and pl.get("keepalive_idle") is True
                and all(not item.get("attempt_id") and not item.get("lease_id") and not item.get("lease_gen")
                        and item.get("guard_state") in (None, "idle") and item.get("result_state") in (None, "not_required")
                        for item in (card, pl, session)))
    return (pl.get("stage") == "cleaned"
            and all(item.get("guard_state") == "idle" and item.get("result_state") in ("confirmed", "not_required")
                    and item.get("guard_version") == 1 and item.get("sync_protocol") == 1 for item in (card, pl))
            and session.get("attempt_id") in (None, pl.get("attempt_id"))
            and session.get("lease_gen") in (None, pl.get("lease_gen"))
            and _card_matches_pool_lease_identity(
                card, hid=session.get("host_id"), iid=pl.get("instance_id"), pl_aid=pl.get("attempt_id"),
                pl_lid=pl.get("lease_id"), pl_gen=pl.get("lease_gen"), cleaned=True))


def _idle_hold_ready(card, rec, session, provider, occupied, now, *, dispatch):
    """已运行的卡须同时具备清理回执与库内空闲证据。"""
    from ..agent import AGENT_STALE_S
    hid, iid = card.get("host_id"), card.get("instance_id")
    known_agent = card.get("warm_agent_ready") is True or (card.get("channel_lost_at") and card.get("agent_launched"))
    if (not hid or not iid or hid in occupied or iid in occupied or not known_agent
            or card.get("orphan") or card.get("release_kind")):
        return False
    pl = rec.get("pool_lease") or {}
    if (session.get("local_busy") is not False or session.get("guard_state") != "idle"
            or session.get("status", "").upper() not in LIVE_SESSION_STATUSES
            or session.get("host_id") != hid or session.get("instance_id") != iid):
        return False
    if (rec.get("host_id") != hid or rec.get("instance_id") != iid or rec.get("state") != "online"
            or rec.get("colab_pool") != provider["pool_id"] or pl.get("pool_id") != provider["pool_id"]
            or pl.get("instance_id") != iid or pl.get("stale") or rec.get("released")
            or rec.get("last_seen", 0) <= card.get("channel_lost_at", 0) or now - rec.get("last_seen", 0) > AGENT_STALE_S
            or any(g.get("mem_used") for g in rec.get("gpus") or ())
            or rec.get("unmatched_running") or any(j.get("status") == "running" for j in rec.get("jobs") or ())):
        return False
    return (not _vm_stopping(card, rec, dispatch=dispatch) and result_release_decision(card, now=now) == "allow"
            and _idle_lease_matches(card, pl, session, provider))


def recover_idle_holds_in_tx(conn, pid, grab, now, events, *, source=None):
    """Agent 同步和周期巡检共用。只在有候选卡时读取一次供给快照和库内占用。"""
    candidates = [(name, c) for name, c in grab["warm_cards"].items()
                  if c.get("state") == "reconcile_hold" and allows_evidence(c, "channel_idle")
                  and not c.get("attempt_id") and c.get("host_id") and is_pool_owned_session(name, grab, pool_id=pid)
                  and (source is None or source.get("host_id") == c["host_id"])]
    return _recover_idle_in_tx(conn, pid, grab, now, events, candidates, "channel_idle", source)


def recover_cancelled_stops_in_tx(conn, pid, grab, now, events, candidates):
    """只供停卡复核调用。未能同轮证实空闲就冻结，下一轮沿原撤单凭据重验。"""
    from .. import agent
    if not candidates:
        return False
    provider = agent.provider_status(pid, t=now, strict_read=True)
    inflight = provider.get("inflight_ops") or ()
    changed = False
    for _, card in candidates:
        if card.get("cancelled_stop_op_id") in inflight:
            # 迟到的在途记录推翻了此前的撤单凭据，后续空闲报告不能再解冻。
            card.pop("cancelled_stop_op_id")
            changed = True
        if card.get("state") == "releasing" and (op := card.pop("stop_op_id", None)):
            _queue_cancel_in_tx(grab, op)
            if (stop_kind(card) == "idle" and card.get("stop_delivered") is False
                    and op not in inflight and not agent.provider_op_was_delivered(pid, op)):
                card["cancelled_stop_op_id"] = op
    proven = [(name, card) for name, card in candidates if card.get("cancelled_stop_op_id")]
    changed |= _recover_idle_in_tx(conn, pid, grab, now, events, proven, "cancelled_idle", provider=provider)
    for _, card in candidates:
        if card.get("state") == "releasing":
            changed |= freeze_card(card, "stop_revalidate", "停卡许可已失效，待核对实例")
    return changed


def _unstarted_idle(idle, session, occupied):
    hid, iid = idle.get("host_id"), idle.get("instance_id")
    # 首次启动前没有 Agent 回执，须由供给端确认原会话仍在且没有执行。
    return (any(idle.get(k) and idle[k] == session.get(k) for k in ("instance_id", "endpoint"))
            and (not hid or session.get("host_id") in (None, hid))
            and hid not in occupied and iid not in occupied and not idle_evidence_blocked(idle)
            and not idle_evidence_blocked(session) and session.get("local_busy") is False
            and session.get("status", "").upper() in LIVE_SESSION_STATUSES
            and session.get("result_state") in (None, "not_required")
            and not any(session.get(k) for k in ("attempt_id", "lease_id", "lease_gen", "remote_pid"))
            and session.get("guard_state") in (None, "", "idle"))


def _verify_idle(idle, session, provider, occupied, now, event, source, grab):
    from .. import ephemeral
    hid, iid = idle.get("host_id"), idle.get("instance_id")
    if (event == "cancelled_idle" and not any(idle.get(k) for k in (
            "warm_agent_ready", "agent_launched", "vm_launch_op_id", "vm_init_attempt_id", "lease_gen",
            "lease_id", "cleaned_attempt_id"))):
        return _unstarted_idle(idle, session, occupied)
    if event == "channel_idle" and not _idle_inflight(provider, grab, idle) and _offline_idle(idle, session, occupied, now):
        return True
    rec = load_json(ephemeral._file(hid), None) if hid else None
    return bool(provider.get("guard_version") == 1 and rec
                and (source is None or source.get("pool_lease") == rec.get("pool_lease"))
                and _idle_hold_ready(idle, rec, session, provider, occupied, now, dispatch=event == "channel_idle")
                and _online_pool_agent_host(hid, iid, t=now) is not None)


def _recover_idle_in_tx(conn, pid, grab, now, events, candidates, event, source=None, *, provider=None):
    from .. import agent
    if not candidates or grab.get("lease_frozen"):
        return False
    provider = provider or agent.provider_status(pid, t=now)
    live = reconciled_sessions(provider, grab["warm_cards"])
    if not live or session_changes_blocked(provider, grab, pid):
        return False
    occupied = _occupied_identities(conn, pid)
    changed = False
    for name, card in candidates:
        session = live.get(name, {})
        idle = idle_projection(card) if event == "cancelled_idle" else card
        if event == "cancelled_idle" and _idle_inflight(provider, grab, idle):
            continue
        verified = _verify_idle(idle, session, provider, occupied, now, event, source, grab)
        decision = transition(card, event, evidence={"idle_verified": verified}, now=now)
        if not decision.allowed:
            continue
        if "clear_stop" in decision.actions:
            for key in STOP_FIELDS:
                card.pop(key, None)
        card["state"] = decision.state
        refresh_idle_agent(card, now)
        if not isinstance(card.get("idle_since"), (int, float)):
            card["idle_since"] = round(now, 3)
        for key in ("hold_from", "reconcile_reason", "channel_lost_at"):
            card.pop(key, None)
        events.append(dict(kind="grab", host=pid, msg=f"热卡 {name} {decision.message}"))
        changed = True
    return changed


def reset_requests_release(card):
    """旧版也会为普通回排设置 reset_release，只有手动整机授权可以延续。"""
    return bool(card.get("reset_release")) and stop_kind(card) == "manual"


def _recovery_owned(name, card, grab, pid):
    from .model import valid_endpoint, pending_manual_stop
    if any(op.get("op") == "stop" and (not card.get("cancel_release") or op.get("op_id") != card.get("stop_op_id"))
           and op.get("payload", {}).get("session_name") == name
           for op in grab.get("pending_outbox", ())):
        return False
    return (is_pool_owned_session(name, grab, pool_id=pid) and valid_endpoint(card.get("endpoint"))
            and not pending_manual_stop(grab, name, card.get("endpoint")))


def _remote_matches(card, remote, p):
    return (remote.get("endpoint") == card["endpoint"]
            and str(remote.get("status", "")).upper() in LIVE_SESSION_STATUSES
            and all(not remote.get(k) or remote[k] == card.get(k) for k in ("host_id", "instance_id", "origin_op_id"))
            and remote.get("attempt_id") in (None, p["attempt_id"])
            and remote.get("lease_id") in (None, p["lease_id"])
            and remote.get("vm_launch_op_id") in (None, p["vm_launch_op_id"])
            and remote.get("lease_gen") in (None, p["execution_gen"], p["reset_gen"]))


def _fresh_session(pid, grab, card, p, status):
    from . import model
    from .. import lease
    if not lease.primary() or grab.get("lease_frozen") or grab.get("lease_owner") != lease.ident():
        return False
    if status.get("inflight_ops") or model.session_changes_blocked(status, grab, pid):
        return False
    live = model.reconciled_sessions(status, grab["warm_cards"])
    if not live or not _remote_matches(card, live.get(p["session_name"], {}), p):
        return False
    # 探测前可能仍显示原进程忙。手动确认和领取须另见供给端空闲采样。
    remote = live[p["session_name"]]
    if p["phase"] == "cancel_verified" and (remote.get("local_busy") or remote.get("guard_state") not in (None, "", "idle")):
        return False
    return (_recovery_owned(p["session_name"], card, grab, pid)
            and model._is_sample_after_provider_baseline(p["provider_baseline"], **model._norm_provider_baseline(status)))


def cancel_environment(pid, grab, card, progress, now, status):
    from .. import ephemeral
    if not _fresh_session(pid, grab, card, progress, status):
        return "provider_unverified"
    if not ephemeral.recovery_available(pid, dict(progress, recovery_op_id=None), now):
        return "channel_busy"
    return None


def verified_cancel(conn, pid, grab, card, now, status, *, releasing=False):
    from . import recovery
    return recovery.cancel_release_ready(conn, pid, grab, card, now, status, environment=cancel_environment, releasing=releasing)


def release_permit(card, grab, now, *, idle_s=None, manual=False, recovery_generation=None):
    """登记、重派、投递共用。交付和身份是前提，旧排空标志与文案均不授权。"""
    if recovery_generation is not None:
        projected = card_lifecycle.cancel_projection(card, recovery_generation, now)
        if not manual or not projected or grab.get("lease_frozen"):
            return None
        return release_permit(projected, grab, now, manual=True)
    return _ordinary_permit(card, grab, now, idle_s, manual)


def _ordinary_permit(card, grab, now, idle_s, manual):
    if any((card_lifecycle.recovery_protected(card), card_lifecycle.pending_cancel(card))):
        return None
    if (card.get("rescue_owner") or card.get("shared_slot") or card.get("identity_conflict") or stop_kind(card) == "delivery_expired"
            or result_release_decision(card, now=now) != "allow"):
        return None
    if manual or stop_kind(card) == "manual":
        return "manual"
    return _automatic_permit(card, grab, now, idle_s)


def _automatic_permit(card, grab, now, idle_s):
    if grab.get("lease_frozen") or card.get("missing_count"):
        return None
    if card.get("orphan"):
        if card.get("adopted") or card.get("session_name") in grab.get("adopted_sessions", {}):
            return None
        return "orphan"
    if card.get("slot_states") or card.get("attempt_id") or card.get("pending_job"):
        return None
    return _idle_permit(card, now, idle_s)


def _idle_permit(card, now, idle_s):
    if (card.get("unstarted_count", 0) >= GRAB_LAUNCH_FAIL_TRIP
            and (card.get("state") == "warm_idle" or (card.get("state") == "releasing" and stop_kind(card) == "launch_failed"))
            and card_lifecycle.card_eligibility(idle_projection(card), now=now).outcome == "releasable"):
        return "launch_failed"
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


def reconcile_guard_report_in_tx(card: dict[str, Any], report: Mapping[str, Any], *, now: float, slot_replay: bool = False) -> bool:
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
    if slot_replay:
        # 末槽解绑已清空计算和交付阶段。重放仍可更新整机状态，不能写回上一单的阶段。
        fields.pop("drive_stage", None)
    elif report.get("stage") in ("exited", "sync_failed", "cleaned"):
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


def release_evidence(rec, pool_id, provider_stopped, force_undrained):
    """调用方已核对实例且排除重复确认。供给侧停机证据只对同池生效。"""
    if pool_id is not None and rec.get("colab_pool") != pool_id:
        return False, ""
    st = rec.get("state")
    if provider_stopped:
        if pool_id is None:
            return False, ""
        if st in ("online", "down"):
            return True, "已停止"
    elif not rec.get("managed_release"):
        return False, ""
    if st != "releasing":
        return False, ""
    return _drain_evidence(rec, force_undrained)


def _drain_evidence(rec, force_undrained):
    drained = bool(rec.get("drained"))
    if not drained and not force_undrained:
        return False, ""
    return True, "已停止" if drained else "已停止（部分日志未完全同步）"


def manual_release_reason(hid, rec, rec_inst, confirm_released):
    if not confirm_released:
        raise EphemeralError(
            409,
            f"临时主机 {hid}（实例 {rec_inst}）释卡未确认，请先核实已停止实例，再执行 "
            f"`labmon colab cleanup {hid} --confirm-released --instance-id {rec_inst}` 确认清理",
        )
    if rec.get("managed_release") and rec.get("drained"):
        raise EphemeralError(409, f"临时主机 {hid} 为已排空的托管释放实例，须由供给侧按实例确认停止，不支持人工跳过确认")
    return "人工核实已停止实例" if not rec.get("managed_release") else "人工核实已停止实例（托管排空失败恢复）"


def instance_release_in_grace(rec: Mapping[str, Any], now: float) -> bool:
    pid, down = rec.get("colab_pool"), rec.get("down_at")
    if rec.get("state") != "releasing" or not pid or not rec.get("managed_release") or down is None:
        return False
    with DB.colab_read_conn() as conn:
        row = conn.execute("SELECT provider_state FROM colab_pools WHERE pool_id=?", (pid,)).fetchone() if conn else None
    grab = _json_loads_dict(row[0]).get("grab", {}) if row else {}
    for card in managed_unconfirmed_cards(grab, pool_id=pid):
        if card.get("host_id") == rec["host_id"] and card.get("instance_id") == rec["instance_id"]:
            return release_in_grace(dict(card, releasing_since=min(down, card.get("releasing_since", down))), now=now)
    return False


def guard_view(pid: str, grab: Mapping[str, Any], health: ProviderHealth, *, now: float, is_owner: bool) -> dict[str, Any]:
    block = dispatch_block_reason({}, health)
    reason = None if block == "reconciling" and health.quiet_session_failure else block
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
