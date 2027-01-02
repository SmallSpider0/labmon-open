"""供给侧会话同步、热卡巡检与分配对账。"""
from __future__ import annotations

import secrets
import sqlite3
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .. import colab_cli as CC
from .. import lease as LS
from .. import store as DB
from ..state import load_json

from .card_lifecycle import allows_evidence, transition
from .grab_policy import record_retry
from .schedule import fresh_worker_status, _QueueRound, refine_adopted_birth, session_born_at
from .attempts import (
    current_release_permit_in_conn, record_stage,
    unstarted_job, settle_unstarted, start_excluded, _occupied_pool_slots_in_conn, _enter_releasing_in_tx, _next_queued_job_in_conn, stop_recovered,
)
from .leases import (
    inspect_recovery_cancel, recovery_allowed, _running_lease_matches, cancel_unsent_append, confirm_running, consume_terminals, _commit_launching_card_running_in_tx, _ephemeral_matches_launch_card,
    _mark_card_resetting_in_tx, _reserve_warm_card_launch_in_tx,
)
from .pools import _POOL_SELECT
from .model import (
    reset_web_guide, _launching_job_ids,
    effective_idle_release_s, card_slots, stop_kind,
    _pool_effective_targets, queued_targets,
    _cool_unavailable, _unavailable_key, GRAB_LAUNCH_GRACE_S, GRAB_TRANSIENT_TIER_COOL_S, GRAB_TRANSIENT_TIER_FAIL_THRESHOLD,
    _ACCEL_CANON, _clear_tier_transient_streak, _has_provider_baseline, _is_sample_after_provider_baseline,
    _is_sample_before_provider_baseline, _mapping_or_empty, _mark_session_stopped_in_tx, _new_host_id_for_session,
    _norm_provider_baseline, _persisted_provider_watermark, _queue_cancel_in_tx, _queue_cleanup_in_tx,
    _record_processed_op, _record_session_cap, _update_mem_watermark, colab_tier_key,
    conflicting_anonymous_sessions, manual_endpoint_short,
    missing_identity, session_key, session_index, unnamed_session_count, valid_endpoint, is_managed_session_name, is_pool_owned_session, task_targets,
)
from .guard import (
    CHANNEL_HOLDS, can_restart_idle, had_idle_agent, refresh_idle_agent, _card_matches_pool_lease_identity, _occupied_identities, _online_pool_agent_host, _vm_stopping,
    delivery_expired, enter_result_rescue, freeze_card, hold_expired_result, may_have_started,
    recover_cancelled_stops_in_tx, recover_idle_holds_in_tx, reset_requests_release, result_release_decision, supply_blocked,
)
from .provider import launch_conflict, pause_blocks_launch, queue_launch_probe, _ensure_lease_owner_checked_in_tx, _advance_sample_watermark_in_tx, _sample_fresh_for_destructive


@dataclass(frozen=True)
class _SessionSample:
    """原始采样时钟用于比较，归一化基线用于记录热卡诞生或停止。"""

    boot_id: str | None
    sample_seq: int | None
    observed_at: float | None
    reconciled: bool
    has_identity: bool
    baseline: dict[str, Any]


def _merge_live_sessions(
    sample: _SessionSample,
    grab: dict[str, Any],
    now: float,
    sessions: Sequence[Mapping[str, Any]],
    adopted_map: dict[str, Any],
    warm: dict[str, Any],
    pid: str,
    *, presence_only: bool,
) -> tuple[set[str], list[dict[str, Any]], bool]:
    """刷新受管热卡，按供给侧基线拦截停卡前的迟到快照。"""
    seen_names: set[str] = set()
    live_list: list[dict[str, Any]] = []
    changed = False
    for s in sessions:
        if not isinstance(s, Mapping):
            continue
        sname = session_key(s, grab["warm_cards"])
        if not sname or sname == "?":
            continue
        seen_names.add(sname)
        # 列表回执也能中断连续缺失，即使本地记录已没有对应热卡。
        if grab.get("missing_sessions", {}).pop(sname, None):
            changed = True
        owned = is_pool_owned_session(sname, grab, pool_id=pid)
        acc = _ACCEL_CANON.get(str(s.get("accel") or "CPU").strip().lower(), str(s.get("accel") or "CPU"))
        hm = bool(s.get("high_mem"))
        born = session_born_at(s, now)
        live_list.append({
            "born_at": born,
            "name": sname,
            "endpoint": str(s.get("endpoint") or ""),
            "accel": acc,
            "high_mem": hm,
            "managed": is_managed_session_name(sname),
            "adopted": sname in adopted_map,
            "owned": owned,
            "host_id": s.get("host_id"),
            "instance_id": s.get("instance_id"),
            "status": str(s.get("status") or "ACTIVE"),
        })
        if not owned or not sample.has_identity:
            continue
        cur = warm.get(sname)
        if isinstance(cur, dict):
            if cur.get("missing_count") or cur.get("missing_since") is not None:
                cur.pop("missing_identity", None)
                cur.pop("missing_count", None)
                cur.pop("missing_since", None)
                changed = True
            cur["last_seen"] = round(now, 3)
            if presence_only:
                continue
            changed |= refine_adopted_birth(cur, born)
            ep_s = str(s.get("endpoint") or cur.get("endpoint") or "")
            if cur.get("endpoint") != ep_s or cur.get("accel") != acc or bool(cur.get("high_mem")) != hm:
                cur["endpoint"], cur["accel"], cur["high_mem"] = ep_s, acc, hm
                changed = True
            if s.get("host_id") and not cur.get("host_id"):
                cur["host_id"] = str(s["host_id"])
                changed = True
            if s.get("instance_id") and not cur.get("instance_id"):
                cur["instance_id"] = str(s["instance_id"])
                changed = True
    return seen_names, live_list, changed


def _can_confirm_missing(card, grab, sample, provider_epoch, conn, pid, now):
    if card.get("launch_cancel"):
        from .. import ephemeral as EP
        from .provider import _reservation_clear
        if _ephemeral_matches_launch_card(load_json(EP._file(card["host_id"]), None), card):
            return False
        if (not conn or grab.get("lease_frozen") or grab.get("lease_owner") != LS.ident()
                or card.get("identity_conflict") or card.get("result_state") != "unknown"
                or not _reservation_clear(conn, pid, card, now, check_plan=False)):
            return False
    baseline = card.get("created_prov_base")
    return not isinstance(baseline, Mapping) or not _is_sample_before_provider_baseline(
        baseline, provider_epoch=provider_epoch, boot_id=sample.boot_id, sample_seq=sample.sample_seq,
        observed_at=sample.observed_at)


def _collect_missing_cards(
    sample: _SessionSample,
    pid: str | None,
    grab: dict[str, Any],
    now: float,
    warm: dict[str, Any],
    seen_names: set[str],
    adopted_map: dict[str, Any],
    gone_cards: list[dict[str, Any]],
    provider_epoch: int, conn=None,
) -> bool:
    """只处理可信的新快照。释放中要求严格晚于停卡基线，其余会话等缺失确认。"""
    changed = False
    for gone in [k for k in list(warm.keys()) if k not in seen_names]:
        c = warm[gone]
        if not isinstance(c, dict):
            warm.pop(gone, None)
            changed = True
            continue
        if not _can_confirm_missing(c, grab, sample, provider_epoch, conn, pid, now):
            continue
        if c.get("state") == "releasing":
            # 铁律 1 + P1-2：releasing 热卡仅在严格晚于停卡供给侧同源基线 release_prov_base 的有效空快照才允许确认消失释放容量
            rel_base = c.get("release_prov_base") if isinstance(c.get("release_prov_base"), Mapping) else None
            if _has_provider_baseline(rel_base):
                if not _is_sample_after_provider_baseline(
                    rel_base, provider_epoch=provider_epoch,
                    boot_id=sample.boot_id,
                    sample_seq=sample.sample_seq,
                    observed_at=sample.observed_at,
                    reconciled=sample.reconciled,
                ):
                    continue
        else:
            identity = missing_identity(c, provider_epoch)
            if not c.get("missing_count") or c.get("missing_identity") != identity:
                c.update(missing_count=1, missing_since=round(now, 3), missing_identity=identity)
                changed = True
                continue
        popped = warm.pop(gone, None)
        adopted_map.pop(gone, None)
        _mark_session_stopped_in_tx(grab, gone, now, pid=pid, stop_base=sample.baseline if _has_provider_baseline(sample.baseline) else None)
        if isinstance(popped, dict):
            _queue_cleanup_in_tx(grab, popped.get("host_id"), popped.get("instance_id"), now)
            gone_cards.append(popped)
        changed = True
    return changed


def confirm_missing_sessions(grab, heartbeat, requested):
    """只确认连续两份已接受清单都缺失的原身份。热卡未结案时不发，丢回包时可再发。"""
    live = session_index(heartbeat["sessions"], grab["warm_cards"])
    if live is None:
        return {}, False
    previous = grab["missing_sessions"]
    pending = {}
    if isinstance(requested, dict):
        for name, proof in requested.items():
            if (isinstance(name, str) and 0 < len(name) <= 80 and name not in live
                    and isinstance(proof, str) and len(proof) == 64):
                # 列表回执可能比新注册的首帧心跳更早推进水位，证据单独记代次。
                pending[name] = {"provider_epoch": heartbeat["provider_epoch"], "proof": proof}
                if len(pending) == 64:
                    break
    confirmed = {name: evidence["proof"] for name, evidence in pending.items()
                 if name not in grab["warm_cards"] and previous.get(name) == evidence}
    grab["missing_sessions"] = pending
    return confirmed, pending != previous


def _discard_conflicting_proofs(warm, sessions):
    changed = False
    for card in warm.values():
        if (card.get("launch_probe_pending") or card.get("launch_probe_prior")) and launch_conflict(card, sessions):
            card.pop("launch_probe_pending", None)
            if card.pop("launch_probe_prior", None):
                card["launch_unverified"] = True
            changed = True
    return changed


def _sync_warm_cards_from_sessions(
    grab: dict[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    now: float,
    *,
    pid: str | None = None,
    sessions_ok: bool = True,
    sessions_ambiguous: bool = False,
    provider_epoch: int | None = None,
    snapshot_seq: int | None = None,
    sample_key: str | None = None,
    sample_seq: int | None = None,
    provider_id: str | None = None,
    boot_id: str | None = None,
    observed_at: float | None = None,
    has_sample_identity: bool | None = None,
    from_reconciled: bool = True,
    defer_watermark: bool = False,
    conn: sqlite3.Connection | None = None,
    orphan_context: tuple[frozenset[str], list[dict[str, Any]]] | None = None,
    events: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """根据 Provider 上报的真实 sessions 列表同步 warm_cards（铁律 1 零旁路守门 + 供给侧同源因果 + 稳定在线零 SQLite 写盘，P0-Q01/P0-Q03/P1-2/P2-V01）：
    - 仅带有效 sample_id + observed_at 且不早于单调水位线的新采样才允许累计 missing_count 或删除 releasing 卡；
    - releasing 热卡、新建热卡诞生界与 recently_stopped 墓碑全部采用供给侧同源基线 (provider_epoch, boot_id, sample_seq, observed_at)，绝不与看板墙钟跨机比较；
    - 稳定在线心跳无卡片变化时仅更新进程内水位线缓存，绝不强制写库。"""
    if not sessions_ok:
        return [], False, []
    prov_wm = _persisted_provider_watermark(pid)
    if provider_epoch is None:
        provider_epoch = int(prov_wm.get("provider_epoch", grab.get("provider_epoch")) or 0)
    skey = str(sample_key or "").strip()
    eff_has_id = bool(has_sample_identity is not False and skey and observed_at is not None)
    cur_sample_base = _norm_provider_baseline({
        "provider_epoch": provider_epoch,
        "boot_id": boot_id,
        "sample_seq": sample_seq,
        "observed_at": observed_at,
    })
    sample = _SessionSample(boot_id, sample_seq, observed_at, from_reconciled, eff_has_id, cur_sample_base)
    warm = grab.setdefault("warm_cards", {})
    adopted_map = grab.setdefault("adopted_sessions", {})
    gone_cards: list[dict[str, Any]] = []
    fresh_dest, _dest_why = _sample_fresh_for_destructive(
        grab,
        pid=pid,
        sessions_ok=sessions_ok,
        sessions=sessions,
        sessions_ambiguous=sessions_ambiguous,
        sample_key=skey or None,
        snapshot_seq=snapshot_seq, provider_epoch=provider_epoch, prov_wm=prov_wm,
        sample_seq=sample_seq,
        provider_id=provider_id,
        boot_id=boot_id,
        observed_at=observed_at,
        has_sample_identity=eff_has_id,
    )
    if not fresh_dest and _dest_why != "ambiguous_orphan_sessions":
        return [], False, []
    # 有在途操作和未认领端点时，只允许新采样确认原卡仍在线，不据此补身份或推断消失。
    visible = warm if fresh_dest else {}
    if _dest_why == "ambiguous_orphan_sessions" and unnamed_session_count(sessions, warm):
        indexed = session_index(sessions, warm) or {}
        visible = {k: c for k, c in warm.items() if valid_endpoint(c.get("endpoint"))
                   and indexed.get(k, {}).get("endpoint") == c["endpoint"]}
    seen_names, live_list, changed = _merge_live_sessions(
        sample, grab, now, sessions, adopted_map, visible, pid or "", presence_only=not fresh_dest)
    changed |= _discard_conflicting_proofs(warm, sessions)
    if orphan_context:
        events = orphan_context[1]
    if fresh_dest:
        if unnamed_session_count(sessions, warm):
            seen_names.update(k for k, c in warm.items() if c.get("state") == "releasing")
        elif conn is not None and orphan_context and pid and from_reconciled:
            changed |= _reconcile_orphans(conn, pid, grab, sessions, sample, now, *orphan_context)
        if _collect_missing_cards(sample, pid, grab, now, warm, seen_names, adopted_map, gone_cards, provider_epoch, conn):
            changed = True
            if conn is not None:
                from .sync import record_lost
                for lost in gone_cards:
                    record_lost(conn, lost, now, grab=grab, pid=pid)
                    if events is not None:
                        stop_recovered(pid, lost, events)
    # 仅在已有实质变更时将水位线随事务落盘；稳定在线心跳零变化时仅更新进程内水位线缓存，零 SQLite 写盘
    if not defer_watermark and eff_has_id:
        if changed:
            _advance_sample_watermark_in_tx(
                grab,
                pid=pid,
                provider_epoch=provider_epoch, snapshot_seq=snapshot_seq,
                sample_key=skey or None,
                sample_seq=sample_seq,
                provider_id=provider_id,
                boot_id=boot_id,
                observed_at=observed_at,
                has_sample_identity=True,
            )
        else:
            _update_mem_watermark(
                pid,
                provider_epoch=provider_epoch, snapshot_seq=snapshot_seq,
                observed_at=observed_at,
                sample_seq=sample_seq,
                provider_id=provider_id,
                boot_id=boot_id,
            )
    return live_list, changed, gone_cards


def _enqueue_reset_retry(
    pid: str,
    card: dict[str, Any],
    pending_lease_resets: list[dict[str, Any]],
    hid: str,
    iid: str | None,
    draining: bool,
) -> None:
    if card.get("reset_accepted_gen") and card["reset_accepted_gen"] == card.get("reset_gen"):
        return
    pending_lease_resets.append({
        "host_id": hid, "instance_id": iid,
        "payload": {
            "pool_id": pid,
            "instance_id": iid,
            "lease_id": str(card.get("reset_lease_id") or card.get("lease_id") or f"lease-{hid}"),
            "attempt_id": str(card.get("reset_attempt_id") or card.get("attempt_id") or ""),
            "gen": int(card.get("reset_gen") or card.get("lease_gen") or 1),
            "release": reset_requests_release(card),
            "reason": str(card.get("release_reason") or "手动释卡") if draining else "保卡重置",
            "who": "scheduler",
        },
    })


@dataclass(frozen=True)
class _Inspection:
    """同一轮池巡检共享的状态和事务提交后待处理的动作。"""

    pid: str
    owner: str
    idle_release_s: int
    grab: dict[str, Any]
    now: float
    can_release: bool
    events: list[dict[str, Any]]
    context: _QueueRound
    board_jobs: Mapping | None
    history: Any
    occupied: set
    pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] | None
    pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] | None
    pending_lease_starts: list[dict[str, Any]] | None
    pending_lease_resets: list[dict[str, Any]] | None


def _inspect_recovery_in_tx(conn, check, card, online):
    from . import recovery
    if card.get("recovery") or not online or card.get("state") != "reconcile_hold":
        return False
    return recovery_allowed(conn, check.pid, check.grab, card, check.now) and recovery.begin(card, check.now)


def _inspect_result_in_tx(conn, card, now):
    """交付截止优先于排空、重置超时和离线恢复。只结转本次交付，不改计算结果。"""
    if hold_expired_result(card, now=now):
        record_stage(conn, card, now)
        return True
    if card.get("sync_failed") and card.get("rescue_started_at") is None and not delivery_expired(card, now=now):
        return enter_result_rescue(card, now=now, reason="result_unconfirmed")
    return False


def _cancel_expired_stop(conn, check, card):
    """撤回升级前已经登记的交付止损，保留其他释放原因供对账。"""
    kind = stop_kind(card)
    if kind == "manual":
        return False
    if card.get("slot_states"):
        if kind != "delivery_expired" and not any(delivery_expired(s, now=check.now) for s in card_slots(card)):
            return False
        # 下方按槽巡检。仍有运行中的邻槽时保留整机忙碌状态。
        card["state"] = "busy"
    elif hold_expired_result(card, now=check.now):
        record_stage(conn, card, check.now)
    else:
        return False
    if op := card.pop("stop_op_id", None):
        _queue_cancel_in_tx(check.grab, op)
    if kind == "delivery_expired":
        card.pop("release_reason", None)
    for key in ("releasing_since", "releasing_at", "release_prov_base", "stop_delivered", "next_stop_retry_at", "abnormal_release"):
        card.pop(key, None)
    return True


def _inspect_draining_in_tx(
    check: _Inspection,
    sname: str,
    card: dict[str, Any],
    hid: str,
    iid: str | None,
) -> bool:
    from .. import ephemeral as EP
    changed = False
    if stop_kind(card) != "manual":
        card["reset_release"] = False
        card.pop("release_reason", None)
        return freeze_card(card, "reset_timeout", "排空缺少整机释卡许可，待核对清理")
    dl_rel = float(card.get("release_deadline") or 0)
    ep_rec = load_json(EP._file(hid), None) if hid else None
    pl_dr = ep_rec.get("pool_lease") if isinstance(ep_rec, Mapping) and isinstance(ep_rec.get("pool_lease"), Mapping) else None
    ep_drained = False
    if isinstance(ep_rec, Mapping) and pl_dr is not None and bool(ep_rec.get("drained") or pl_dr.get("drained")):
        pl_g_dr = pl_dr.get("lease_gen")
        ep_drained = _card_matches_pool_lease_identity(
            card,
            hid=hid,
            iid=str(ep_rec.get("instance_id") or "") or None,
            pl_aid=str(pl_dr.get("attempt_id") or ""),
            pl_lid=str(pl_dr.get("lease_id") or ""),
            pl_gen=int(pl_g_dr) if isinstance(pl_g_dr, int) and not isinstance(pl_g_dr, bool) else None,
        )
    ep_online = bool(hid and _online_pool_agent_host(hid, iid, t=check.now) is not None)
    if ep_drained:
        card["agent_drained"] = True
        card["abnormal_release"] = False
        if check.can_release:
            _enter_releasing_in_tx(
                check.pid, check.owner, sname, card, check.grab, check.now,
                reason=str(card.get("release_reason") or "任务完成，正在停止"),
                events=check.events,
            )
        changed = True
    elif result_release_decision(card, now=check.now) != "hold" and ((dl_rel and check.now >= dl_rel) or not ep_online):
        why_rel = str(card.get("release_reason") or "收尾释放")
        why_abn = f"{why_rel}（Agent 未确认排空或已离线，按异常释放强制停卡止损）"
        card["agent_drained"] = False
        card["abnormal_release"] = True
        card["abnormal_release_at"] = round(check.now, 3)
        if check.can_release:
            _enter_releasing_in_tx(check.pid, check.owner, sname, card, check.grab, check.now, reason=why_abn, events=check.events)
        check.events.append({"kind": "release_abnormal", "host": check.pid, "project": str(card.get("project") or ""), "msg": f"Colab 池 {check.pid} 热卡 {sname} 异常强制释放：{why_abn}"})
        changed = True
    elif ep_online and check.pending_lease_resets is not None and (card.get("sync_mode") == "auto" or not card.get("sync_failed")):
        _enqueue_reset_retry(check.pid, card, check.pending_lease_resets, hid, iid, draining=True)
    return changed


def _slot_clear(card, status):
    """独占卡须整机空闲，共享槽须能逐行排除本尝试。"""
    rows = status.get("running")
    return isinstance(rows, list) and all(
        card.get("shared_slot") and isinstance(j, Mapping) and j.get("attempt_id")
        and j["attempt_id"] != card["attempt_id"] for j in rows)


def _reset_timed_out(card, now):
    if (card.get("state") != "resetting" or card.get("reset_since") is None
            or now - card["reset_since"] < 90.0 or result_release_decision(card, now=now) != "allow"):
        return False
    if card.get("reset_idle_only"):
        sample = fresh_worker_status(card, now)
        if sample and not _slot_clear(card, sample[0]):
            return False
    return True


def _inspect_resetting_in_tx(
    check: _Inspection,
    sname: str,
    card: dict[str, Any],
    hid: str,
    iid: str | None,
) -> bool:
    if _reset_timed_out(card, check.now):
        return freeze_card(card, "reset_timeout", "热卡清理超时，待 Agent 核对")
    elif check.pending_lease_resets is not None and hid and _online_pool_agent_host(hid, iid, t=check.now) is not None:
        _enqueue_reset_retry(check.pid, card, check.pending_lease_resets, hid, iid, draining=False)
    return False


def _inspect_pending_start_in_tx(
    conn: sqlite3.Connection,
    check: _Inspection,
    sname: str,
    card: dict[str, Any],
    hid: str,
    iid: str | None,
) -> bool:
    from .. import ephemeral as EP
    if check.grab.get("lease_frozen"):
        return False
    changed = False
    ep_rec = load_json(EP._file(hid), None) if hid else None
    cur_gen = int(card.get("lease_gen") or 0)
    if _running_lease_matches(ep_rec, card, hid, iid) and confirm_running(card):
        if not card.get("shared_slot") and check.pending_bindings is not None:
            check.pending_bindings.append((hid, iid, card.get("job_id"), card.get("attempt_id"), card.get("job_name")))
        return True
    dl_sp = float(card.get("start_deadline") or 0)
    sop = card.get("start_op_payload") if isinstance(card.get("start_op_payload"), Mapping) else None
    if dl_sp and check.now >= dl_sp:
        if start_excluded(card) and card.get("shared_slot"):
            # 本轮末尾统一撤回，避免先发出结果未明的隔离告警。
            return False
        if settle_unstarted(conn, card, card, check.now):
            return True
        freeze_card(card, "start_timeout", "热卡启动对账超时且结果未明，已隔离热卡与任务防重复执行（待 Agent 明确回报或实例停机确认）")
        card.pop("start_op_payload", None)
        check.events.append({"kind": "reconcile_hold", "host": check.pid, "project": str(card.get("project") or ""), "msg": f"Colab 池 {check.pid} 热卡 {sname} 启动超时未确认，已隔离对账防重复执行"})
        changed = True
    elif (
        card.get("drive_stage") != "preparing" and card.get("start_accepted_at") is None
        and check.pending_lease_starts is not None
        and sop is not None
        and hid
        and _online_pool_agent_host(hid, iid, t=check.now) is not None
    ):
        check.pending_lease_starts.append({
            "bound": True, "warm_reuse": True, "pool_id": check.pid, "host_id": hid, "instance_id": iid,
            "lease_id": str(card.get("lease_id") or ""), "attempt_id": str(card.get("attempt_id") or ""),
            "job_id": int(card.get("job_id") or 0), "project": str(card.get("project") or ""),
            "job_name": str(card.get("job_name") or ""), "gen": cur_gen, "payload": dict(sop),
        })
    return changed


def _inspect_held_card_in_tx(
    check: _Inspection,
    sname: str,
    card: dict[str, Any],
    hid: str,
    iid: str | None,
) -> bool:
    from .. import ephemeral as EP
    changed = False
    hf = str(card.get("hold_from") or "")
    if (hid and card.get("reset_gen") and not check.grab.get("lease_frozen")
            and check.pending_lease_resets is not None and _online_pool_agent_host(hid, iid, t=check.now) is not None
            and result_release_decision(card, now=check.now) == "allow"):
        decision = transition(card, "reset_retry", evidence={"ready": True})
        if not decision.allowed:
            return False
        card.update(state=decision.state, reset_since=check.now)
        card.pop("reset_accepted_gen", None)
        card.pop("hold_from", None)
        card.pop("reconcile_reason", None)
        _enqueue_reset_retry(check.pid, card, check.pending_lease_resets, hid, iid, False)
        changed = True
    elif may_have_started(card) and card.get("attempt_id") and hid and not check.grab.get("lease_frozen"):
        ep_rec = load_json(EP._file(hid), None)
        if (_running_lease_matches(ep_rec, card, hid, iid) and (hf not in CHANNEL_HOLDS
                or _online_pool_agent_host(hid, iid, t=check.now) is not None) and confirm_running(card)):
            if not card.get("shared_slot") and check.pending_bindings is not None:
                check.pending_bindings.append((hid, iid, card.get("job_id"), card.get("attempt_id"), card.get("job_name")))
            changed = True
    return changed


def _inspect_launching_in_tx(
    conn: sqlite3.Connection,
    check: _Inspection,
    sname: str,
    card: dict[str, Any],
    hid: str,
    iid: str | None,
) -> bool:
    from .. import ephemeral as EP
    changed = False
    if check.grab.get("lease_frozen"):
        return changed
    ep_rec = load_json(EP._file(hid), None) if hid else None
    if _ephemeral_matches_launch_card(ep_rec, card):
        lop = str(card.get("launch_op_id") or f"sync-{hid}")
        com = _commit_launching_card_running_in_tx(conn, check.pid, check.owner, sname, card, check.grab, lop, check.now, ep_rec)
        if com.get("launched"):
            if check.pending_bindings is not None:
                check.pending_bindings.append((hid, iid, com.get("job_id"), com.get("attempt_id"), com.get("job_name")))
            if check.pending_finish_recs is not None and isinstance(ep_rec, dict) and ep_rec.get("jobs"):
                check.pending_finish_recs.append((hid, iid, dict(ep_rec)))
        return True
    if pause_blocks_launch(conn, check.pid, card, check.now) and card["state"] == "warm_idle":
        return True
    dl = float(card.get("launch_deadline") or 0)
    if card.get("state") == "launching" and dl and check.now >= dl:
        changed = freeze_card(card, "launch_timeout", "启动超时，待核对实例和任务", now=check.now)
    return queue_launch_probe(check.pid, check.grab, card, check.now) or changed


def _deadline_sample(card, rec, now):
    """只认本代租约的单任务清单。等待行缺尝试编号时由槽位工作目录定位。"""
    aid = card.get("attempt_id")
    if (not aid or not card.get("job_id") or not card.get("assigned_at") or rec.get("state") != "online"
            or _vm_stopping(card, rec, dispatch=False) or card.get("identity_conflict") or card.get("compute_state") == "ended"
            or card.get("drive_stage") in ("finishing", "finalizing", "rescuing")
            or card.get("rescue_started_at") or card.get("delivery_until") or card.get("sync_failed")
            or not _running_lease_matches(rec, card, card["host_id"], card.get("instance_id"))):
        return None
    sample = fresh_worker_status(card, now)
    if not sample:
        return None
    status, stamp = sample
    if (stamp < card["assigned_at"] + 30 or stamp > now + 1 or not _slot_clear(card, status)
            or any(j.get("status") in ("running", "done", "failed", "killed")
                   and j.get("attempt_id") in (None, aid) for j in rec.get("jobs") or [])):
        return None
    for w in status.get("waiting") or []:
        if (isinstance(w, Mapping) and w.get("held") == "deadline" and w.get("project") == card.get("project")
                and w.get("name") == card.get("job_name")
                and (w.get("attempt_id") == aid if w.get("attempt_id") else
                     str(w.get("root") or "").rstrip("/").endswith(f"/{aid}/work"))):
            return status["t"]
    return None


def _inspect_deadline_in_tx(conn, check, card, rec):
    """连续两份独立快照确认后只登记停止意图。等同代 Agent 排空或清理回执才回排。"""
    from .queue import _StopTarget, _mark_stopping_in_tx
    if check.grab.get("lease_frozen"):
        return False
    stamp = _deadline_sample(card, rec, check.now)
    if stamp is None:
        return card.pop("deadline_sample", None) is not None
    aid = card["attempt_id"]
    prev = card.get("deadline_sample") or {}
    if prev.get("aid") != aid:
        card["deadline_sample"] = dict(aid=aid, t=stamp)
        return True
    if stamp <= prev["t"]:
        return False
    row = unstarted_job(conn, card)
    if not row or row[0] != "running":
        return False
    hid, iid = card["host_id"], card["instance_id"]
    target = _StopTarget(check.pid, card["job_id"], aid, hid, iid, "scheduler", card["job_name"])
    _, _, lid, _ = _mark_stopping_in_tx(conn, target, check.now, True, False, row[0])
    _mark_card_resetting_in_tx(conn, card, hid=hid, now=check.now, lid=lid)
    card["reset_idle_only"] = True
    if check.pending_lease_resets is not None and not card.get("shared_slot"):
        _enqueue_reset_retry(check.pid, card, check.pending_lease_resets, hid, iid, False)
    return True


def _channel_failed(check, card, hid, rec):
    from .. import agent
    if rec.get("want_stop") or rec.get("state") == "releasing":
        return True
    if rec.get("state") == "down" and not rec.get("released"):
        if card["state"] != "warm_idle":
            return True
        provider = agent.provider_status(check.pid, t=check.now)
        return not can_restart_idle(check.pid, check.grab, card, provider, check.occupied, check.now)
    assigned = float(card.get("assigned_at") or card.get("created_at") or 0)
    return (card["state"] == "busy" and (not assigned or check.now - assigned >= GRAB_LAUNCH_GRACE_S)
            and agent.token_info(hid) is None)


def _inspect_busy_or_idle_in_tx(
    conn: sqlite3.Connection,
    check: _Inspection,
    sname: str,
    card: dict[str, Any],
    hid: str,
    iid: str | None,
    st: str,
) -> bool:
    from .. import ephemeral as EP
    changed = False
    # 已在停止或已达终态的尝试优先按身份重置，隔离槽不能凭旧运行快照重新启动。
    if may_have_started(card) and card.get("attempt_id"):
        ar = conn.execute(
            "SELECT status FROM colab_attempts WHERE attempt_id = ?",
            (str(card["attempt_id"]),),
        ).fetchone()
        # 修复过期已落库但槽位仍为 busy 的中断状态，不覆盖已进入重置的代次。
        if ar is not None and str(ar[0]) in ("done", "failed", "killed", "unknown", "stopping"):
            _mark_card_resetting_in_tx(conn, card, hid=hid, now=check.now)
            if check.pending_lease_resets is not None and hid and _online_pool_agent_host(hid, iid, t=check.now) is not None:
                _enqueue_reset_retry(check.pid, card, check.pending_lease_resets, hid, iid, False)
            return True
    if st == "reconcile_hold":
        return _inspect_held_card_in_tx(check, sname, card, hid, iid)
    if st == "warm_idle" and had_idle_agent(card):
        changed = refresh_idle_agent(card, check.now)
        if card.get("recovery_keep"):
            return changed
    # 2) 检测 401 失联空卡、busy 卡缺失 ephemeral 关联自愈补写及终态补交
    if hid:
        ep_rec = load_json(EP._file(hid), None)
        if isinstance(ep_rec, dict) and (not iid or ep_rec.get("instance_id") == iid):
            if st == "busy":
                if not card.get("shared_slot") and check.pending_bindings is not None and (not ep_rec.get("pool_job_id") or not ep_rec.get("attempt_id")):
                    if card.get("job_id") and card.get("attempt_id"):
                        check.pending_bindings.append((hid, iid, card.get("job_id"), card.get("attempt_id"), ep_rec.get("materialized_job")))
                # busy 卡若 ephemeral 中已有 done/failed/killed 终态（如之前回调写盘后瞬断未回收），巡检自动补交终态
                if check.pending_finish_recs is not None and any(
                    isinstance(j, Mapping) and str(j.get("status") or "") in ("done", "failed", "killed")
                    for j in (ep_rec.get("jobs") or [])
                ):
                    check.pending_finish_recs.append((hid, iid, dict(ep_rec)))
            if _channel_failed(check, card, hid, ep_rec):
                return freeze_card(card, "agent_offline", "Agent 通道异常，待核对实例", now=check.now)
            if st == "busy":
                changed |= _inspect_deadline_in_tx(conn, check, card, ep_rec)

    if st == "warm_idle" and check.can_release:
        kind = current_release_permit_in_conn(
            conn, check.pid, check.grab, card, check.now, check.idle_release_s,
            check.board_jobs, check.history, check.context, check.occupied)
        if kind:
            limit = effective_idle_release_s(card, check.idle_release_s)
            reason = "已到物理寿命上限" if kind == "lifetime" else f"空闲满 {limit} 秒且无兼容任务"
            changed |= bool(_enter_releasing_in_tx(check.pid, check.owner, sname, card, check.grab, check.now,
                                                   reason=reason, events=check.events, idle_s=check.idle_release_s))
    return changed


def _inspect_shared_in_tx(conn, check, name, vm, hid, iid):
    """仅在整机满足交付判定时登记一次停止。普通重置继续按各自代次推进。"""
    from .sync import inspect_delivery
    changed = False
    for slot in vm["slot_states"]:
        changed |= inspect_delivery(conn, check.pid, slot, check.now, vm=vm)
        if slot not in vm.get("slot_states", ()):
            return True
        changed |= _inspect_result_in_tx(conn, slot, check.now)
        if slot.get("sync_failed") or delivery_expired(slot, now=check.now):
            continue
        if may_have_started(slot):
            changed |= _inspect_busy_or_idle_in_tx(conn, check, name, slot, hid, iid, slot["state"])
            if slot["state"] == "start_pending":
                changed |= _inspect_pending_start_in_tx(conn, check, name, slot, hid, iid)
    if not check.grab.get("lease_frozen") and cancel_unsent_append(conn, vm, check.now):
        if not vm.get("slot_states"):
            if vm["state"] == "resetting":
                _inspect_resetting_in_tx(check, name, vm, hid, iid)
            return True
        changed = True
    changed |= hold_expired_result(vm, now=check.now)
    for slot in vm["slot_states"]:
        if slot["state"] == "resetting" and not slot.get("sync_failed"):
            changed |= _inspect_resetting_in_tx(check, name, slot, hid, iid)
        elif allows_evidence(slot, "reset_retry"):
            changed |= _inspect_held_card_in_tx(check, name, slot, hid, iid)
    return changed


def _inspect_orphaned_and_idle_cards_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    idle_release_s: int,
    grab: dict[str, Any],
    now: float,
    *,
    prov_online: bool = True,
    allow_release: bool = True,
    events: list[dict[str, Any]],
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    history=None,
    context: _QueueRound | None = None,
    pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] | None = None,
    pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] | None = None,
    pending_lease_starts: list[dict[str, Any]] | None = None,
    pending_lease_resets: list[dict[str, Any]] | None = None,
) -> bool:
    """巡检 releasing 失败重试（P1-05）、draining_release / resetting / start_pending / reconcile_hold 收敛（#1171，独立于 Provider 在线状态执行）、
    launching 强凭证补交与超时收敛、401 失联空卡与空闲超时托管热卡。"""

    from .sync import inspect_delivery
    warm = grab.get("warm_cards") or {}
    changed, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
    changed |= bool(consume_terminals(conn, pid, grab, now, events=events))
    before = conn.total_changes, _launching_job_ids(grab)
    cancelled = []
    can_release = prov_online and allow_release
    occupied = _occupied_identities(conn, pid) if any(
        c.get("state") in ("warm_idle", "releasing") for c in warm.values()) else set()
    check = _Inspection(
        pid, owner, idle_release_s, grab, now, can_release, events, context or _QueueRound(), board_jobs, history, occupied,
        pending_bindings, pending_finish_recs, pending_lease_starts, pending_lease_resets,
    )
    for sname, card in list(warm.items()):
        if not isinstance(card, dict) or not is_pool_owned_session(sname, grab, pool_id=pid):
            continue
        hid = str(card.get("host_id") or "")
        iid = str(card.get("instance_id") or "") or None
        st = str(card.get("state") or "")

        changed |= inspect_recovery_cancel(conn, pid, grab, card, now, events)
        if st == "releasing" and _cancel_expired_stop(conn, check, card):
            changed = True
            st = card["state"]
        if card.get("slot_states") and st != "releasing":
            changed |= _inspect_shared_in_tx(conn, check, sname, card, hid, iid)
            continue
        if st != "releasing" and inspect_delivery(conn, pid, card, now):
            changed = True
            if card.get("drive_stage") != "expired" and (card.get("state") == "warm_idle" or card.get("hold_from") == "cancel_prepare"):
                events.append(dict(kind="grab", host=pid, project=card["project"], msg=card["last_launch_error"]))
                continue
        if st != "releasing":
            changed |= _inspect_result_in_tx(conn, card, now)
            changed |= _inspect_recovery_in_tx(conn, check, card, prov_online)
            if card.get("recovery") or delivery_expired(card, now=now) or (card.get("sync_failed") and card.get("sync_mode") != "auto"):
                continue
        # 重派前重验许可。已投递的旧指令可能已获 VM 释放锁，禁止直接恢复复用。
        if st == "releasing":
            if not current_release_permit_in_conn(
                    conn, pid, grab, card, now, idle_release_s, board_jobs, history, check.context, occupied):
                # 已确认的取消卡保持禁止派单，等原实例补齐新的核验证据。
                if grab.get("lease_frozen") or card.get("cancel_release"):
                    continue
                cancelled.append((sname, card))
                continue
            if can_release:
                nxt_retry = float(card.get("next_stop_retry_at") or 0)
                if now >= nxt_retry:
                    changed |= bool(_enter_releasing_in_tx(
                        pid, owner, sname, card, grab, now,
                        reason=str(card.get("release_reason") or "确认停止中"), idle_s=idle_release_s,
                        events=events,
                    ))
            continue

        # 排空只延续明确的手动释卡，旧意图冻结后按原租约复核。
        if st == "draining_release":
            if _inspect_draining_in_tx(check, sname, card, hid, iid):
                changed = True
            continue

        # resetting 状态：若尚未收到 Agent cleaned，持续幂等重派 pool_lease_reset；清理超时 90s 冻结复核
        if st == "resetting":
            if _inspect_resetting_in_tx(check, sname, card, hid, iid):
                changed = True
            continue

        # start_pending 状态：严格受控对账：
        # - 严禁依据旧代次 warm_idle 快照回排 queued；
        # - 切主冻结态严禁继续重派；
        # - 超过 start_deadline 仍无 running 或明确 start_failed_safe 证据时，进入 reconcile_hold 隔离对账防重复执行！
        if st == "start_pending":
            if _inspect_pending_start_in_tx(conn, check, sname, card, hid, iid):
                changed = True
            continue

        # 冷启隔离后仍可凭同一实例的首次同步补交，切主冻结期间继续等待。
        if DB.launch_reserved(card):
            if prov_online and _inspect_launching_in_tx(conn, check, sname, card, hid, iid):
                changed = True
            continue

        # 其他 reconcile_hold 状态按 hold_from 恢复收敛：
        # - reset_timeout 在 Agent 恢复在线后按原代次重查清理；
        # - start_timeout / start_uncertain 若快照中已出现四元组匹配的 busy/running 则恢复运行态。
        if st == "reconcile_hold":
            if can_release and allows_evidence(card, "cancelled_idle") and card.get("cancelled_stop_op_id"):
                cancelled.append((sname, card))
                continue
            if _inspect_busy_or_idle_in_tx(conn, check, sname, card, hid, iid, st):
                changed = True
            continue

        if not prov_online:
            continue

        if _inspect_busy_or_idle_in_tx(conn, check, sname, card, hid, iid, st):
            changed = True
    from .sync import reconcile_cancellations
    changed |= reconcile_cancellations(conn, pid, grab, now, events)
    changed |= recover_cancelled_stops_in_tx(conn, pid, grab, now, events, cancelled)
    # 恢复的空卡先参加本轮选单，下一轮沿用原空闲时钟核对释卡。
    if can_release:
        changed |= recover_idle_holds_in_tx(conn, pid, grab, now, events)
    # 巡检可能结案、回排或解除冷启预占，此时吸收必须以变更后的队列为准。
    if context is not None and before != (conn.total_changes, _launching_job_ids(grab)):
        context.invalidate()
    return changed


def _record_reconcile_tier_failure(
    task: dict[str, Any],
    grab: dict[str, Any],
    att: dict[str, Any],
    allowed: Sequence[dict[str, Any]],
    tk: str,
    ts: int,
) -> tuple[bool, str | None]:
    """对账确认未开出会话后累计同档位超时/瞬态失败；HTTP 503 单次即暂避，其余连续 2 次触发短冷却。"""
    fail_kind = str(att.get("failure_kind") or "").strip().lower()
    if not fail_kind:
        lr = str(task.get("last_reason") or "").strip().lower()
        if lr.startswith("reconcile_"):
            fail_kind = lr[len("reconcile_"):]
    if not tk or fail_kind not in ("timeout", "transient", "unavailable"):
        return False, None
    code = CC.extract_http_code(str(att.get("failure_summary") or ""), http_code=att.get("failure_http_code"))
    if code == "503" or (not code and fail_kind == "unavailable"):
        delay = _cool_unavailable(grab, att, tk, ts)
        task["last_reason"] = "unavailable"
        return True, f"档位 {tk} 暂不可用（HTTP 503），该档 {delay} 秒后重试"
    streaks = grab.setdefault("tier_transient_streak", {})
    streaks.pop(_unavailable_key(tk), None)
    streaks[tk] = int(streaks.get(tk) or 0) + 1
    if streaks[tk] < GRAB_TRANSIENT_TIER_FAIL_THRESHOLD:
        return False, None
    _clear_tier_transient_streak(grab, tk)
    choices = task_targets(task, allowed)
    inelig = _mapping_or_empty(grab.get("ineligible_tiers"))
    cool = _mapping_or_empty(grab.get("tier_cool"))
    other_eligible = [
        t for t in choices
        if colab_tier_key(t) != tk and colab_tier_key(t) not in inelig
    ]
    cool_s = GRAB_TRANSIENT_TIER_COOL_S
    grab.setdefault("tier_cool", {})[tk] = ts + cool_s
    reason = str(att.get("failure_summary") or "").strip() or ("申请超时" if fail_kind == "timeout" else "连接抖动")
    if not other_eligible:
        return True, f"档位 {tk} 连续超时/网络异常（{reason}），已暂避 {cool_s} 秒后重试"
    has_ready_other = any(
        not (isinstance(cool.get(colab_tier_key(t)), (int, float)) and ts < float(cool[colab_tier_key(t)]))
        for t in other_eligible
    )
    tail = "并顺延下一档" if has_ready_other else "，等待其余可用档位解冷后重试"
    return True, f"档位 {tk} 连续超时/网络异常（{reason}），已暂避该档位 {cool_s} 秒{tail}"


def _clear_create_conflict(task, att):
    if "manual_endpoint" in att:
        task["last_reason"] = None
        del att["manual_endpoint"]
        att.pop("manual_accel", None)


def _resolve_create(grab, task, ts, action):
    """撤销原指令并保留去重结论，迟到的创建回执不能再登记第二张卡。"""
    cur_att_op = (task.get("attempt") or {}).get("op_id")
    if cur_att_op:
        _queue_cancel_in_tx(grab, cur_att_op)
        # 先对账、后收到原回执时也要去重。任务换轮后仍能补发原操作的结论。
        if cur_att_op not in grab["processed_ops"]:
            _record_processed_op(grab, cur_att_op, "new", dict(action=action, task_id=task["id"]), ts)
        if processed := grab["processed_ops"].get(cur_att_op):
            processed["resolved"] = True


def confirm_web_adoption(grab, task, now):
    """池主明确认领唯一疑点后，由收编卡接替占用。既不判申请失败，也不伪造创建凭证。"""
    ts = round(now)
    _resolve_create(grab, task, ts, "adopted")
    _clear_create_conflict(task, task["attempt"])
    _queue_cancel_in_tx(grab, task.pop("reconcile_op_id", None))
    task.pop("reconcile_warned", None)
    task["attempt"].update(stage="adopted", reconciled_at=ts)
    task.update(status="done", done_at=ts, updated_at=ts, rev=task["rev"] + 1, last_note="池主已收编网页实例")


def _restore_waiting(conn, pid, task, grab, att, ts) -> bool:
    """确认未开卡后，用当前池配置替换旧申请的档位快照；同档连续超时/瞬态时短冷却该档。"""
    att_target = att if (isinstance(att, Mapping) and att.get("accel")) else task.get("matched_target")
    tk = colab_tier_key(att_target) if isinstance(att_target, Mapping) and att_target.get("accel") else ""
    task["status"] = "waiting"
    task.update(matched_target=None, next_retry_at=None)
    pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    allowed = _pool_effective_targets(pool, grab)
    if isinstance(task.get("job_id"), int):
        queued_targets(conn, pid, task["job_id"], allowed, task=task)
    else:
        task["targets"] = allowed
    tier_cooled, cool_note = _record_reconcile_tier_failure(task, grab, att, allowed, tk, ts)
    task.pop("reconcile_op_id", None)
    task.pop("reconcile_warned", None)
    task.pop("cancel_requested", None)
    task.pop("cancel_op_id", None)
    task.pop("absorbed_by_session", None)
    task["rev"] = int(task.get("rev") or 0) + 1
    task["updated_at"] = ts
    task["last_err"] = None
    reason = att.get("failure_summary")
    task["last_note"] = cool_note or ((f"上次{reason}，" if reason else "") + "已确认未开卡，将自动重试")
    if task.get("target_block_reason"):
        task["last_note"] = task["target_block_reason"]
    if isinstance(att, dict):
        att["submit_sent"] = False
        att["refused"] = True
        _clear_create_conflict(task, att)
        att["reconciled_at"] = ts
        att["reconcile_found"] = False
    record_retry(task, ts)
    return tier_cooled


def _manual_create_conflict(task, reason, ts, endpoint=None, accel=None):
    """保留占槽与预算，只在冲突变化时改写任务，供池主按端点核对。"""
    att = task["attempt"]
    if reason == "identity_conflict":
        note = "同名实例缺少本次申请凭证，无法自动认领。请池主核实归属后点「重新核对」"
    else:
        target = _ACCEL_CANON.get(str(att.get("accel") or "").strip().lower())
        short = manual_endpoint_short(endpoint)
        label = " · ".join(x for x in (accel, short) if x)
        detail = f"（{label}）" if label else ""
        action = "（收编或停掉）" if short else ""
        note = (f"申请 {target or '实例'} 期间新出现未命名的网页实例{detail}，无法确认是本次申请的还是池主手动开的。"
                f"请池主确认归属{action}，系统会自动核对。也可点「重新核对」")
    changed = (task.get("last_reason"), att.get("manual_endpoint"), att.get("manual_accel"), task.get("last_note")) != (
        reason, endpoint, accel, note)
    if changed:
        att.update(manual_endpoint=endpoint, manual_accel=accel, stage="needs_reconcile")
        att.setdefault("reconcile_at", ts)
        task.update(status="needs_reconcile", last_note=note, last_err=None, last_reason=reason,
                    updated_at=ts, rev=task["rev"] + 1)
    return dict(action="kept_reconcile", task_id=task["id"], reason=reason, changed=changed)


def _keep_pending_reconcile(task: dict[str, Any], reason: str, now: float) -> dict[str, Any]:
    """未找到会话时，只有开卡在途或列表不可用才更新任务，过期采样不改状态。"""
    if reason in ("still_inflight", "sessions_query_failed", "ambiguous_orphan_sessions"):
        if task.get("status") != "needs_reconcile":
            task.pop("reconcile_warned", None)
            task.setdefault("attempt", {}).setdefault("reconcile_at", round(now, 3))
        if reason == "still_inflight":
            note = "仍在等待本次开卡结果，暂不重复申请"
        else:
            why = "暂无法查询运行实例列表" if reason == "sessions_query_failed" else "实例列表不完整，暂无法确认"
            note = f"暂未确认开卡结果（{why}），暂不重复申请"
        if task.get("status") != "needs_reconcile" or task.get("last_note") != note:
            task.update(status="needs_reconcile", updated_at=round(now), rev=int(task.get("rev") or 0) + 1, last_note=note)
            return dict(action="kept_reconcile", task_id=task["id"], found=False, reason=reason, changed=True)
    return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": reason}


def _reconcile_task_with_sessions_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    task: dict[str, Any],
    grab: dict[str, Any],
    sessions: Sequence[Mapping[str, Any]],
    now: float,
    *,
    sessions_ok: bool = True,
    sessions_ambiguous: bool = False,
    provider_epoch: int = 0,
    reconcile_op_id: str | None = None,
    attempt_op_id: str | None = None,
    inflight_ops: frozenset[str] | set[str] = frozenset(),
    sample_key: str | None = None,
    sample_seq: int | None = None,
    provider_id: str | None = None,
    boot_id: str | None = None,
    observed_at: float | None = None,
    has_sample_identity: bool = True,
    from_reconciled: bool = True,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """根据只读 sessions 列表按代次、在途 op、统一采样守门与供给侧同源基线核对单条 needs_reconcile / submitting 任务，绝不重复开卡（P0-03/P0-N02/P0-V03/P1-2）。"""
    from .. import agent as AG
    ts = round(now)
    raw_attempt = task.get("attempt")
    att = raw_attempt if isinstance(raw_attempt, dict) else {}
    cur_att_op = str(att.get("op_id") or "").strip()
    sname = str(att.get("session_name") or "").strip()
    exp_rec_op = str(task.get("reconcile_op_id") or "").strip()

    # 校验对账回执绑定当前尝试代次：拒绝旧尝试/旧 reconcile_op_id 的迟到回执
    if attempt_op_id and cur_att_op and str(attempt_op_id) != cur_att_op:
        return {"action": "ignored_stale_reconcile", "task_id": task["id"], "found": False, "reason": "attempt_op_mismatch"}
    if reconcile_op_id and exp_rec_op and str(reconcile_op_id) != exp_rec_op:
        return {"action": "ignored_stale_reconcile", "task_id": task["id"], "found": False, "reason": "reconcile_op_mismatch"}

    fresh_ok, fresh_why = _sample_fresh_for_destructive(
        grab, pid=pid, sessions_ok=sessions_ok, sessions=sessions, sessions_ambiguous=sessions_ambiguous,
        sample_key=sample_key, sample_seq=sample_seq, provider_id=provider_id, boot_id=boot_id, provider_epoch=provider_epoch,
        observed_at=observed_at, has_sample_identity=has_sample_identity,
    )
    found = next(
        (s for s in sessions if isinstance(s, Mapping) and str(s.get("name") or "").strip() == sname),
        None,
    ) if (sessions_ok and sname) else None
    if found is not None:
        if not fresh_ok or not cur_att_op or cur_att_op in inflight_ops:
            return {"action": "kept_reconcile", "reason": fresh_why if not fresh_ok else "still_inflight"}
        ep = found.get("endpoint")
        if (found.get("origin_op_id") != cur_att_op or not valid_endpoint(ep)
                or any(c.get("endpoint") == ep for c in grab["warm_cards"].values()) or sname in grab["warm_cards"]):
            return _manual_create_conflict(
                task, "identity_conflict", ts, endpoint=ep if valid_endpoint(ep) and not found.get("origin_op_id") else None,
                accel=_ACCEL_CANON.get(str(found.get("accel") or "").strip().lower()))
        acc = _ACCEL_CANON.get(str(found.get("accel") or "CPU").strip().lower(), str(found.get("accel") or "CPU"))
        hm = bool(found.get("high_mem"))
        cur_base = _norm_provider_baseline({"provider_epoch": provider_epoch, "boot_id": boot_id, "sample_seq": sample_seq, "observed_at": observed_at})
        card_init: dict[str, Any] = {
            "session_name": sname,
            "host_id": _new_host_id_for_session(sname),
            "instance_id": f"inst-{secrets.token_hex(5)}",
            "endpoint": str(found.get("endpoint") or ""),
            "accel": acc,
            "high_mem": hm,
            "state": "warm_idle",
            "adopted": False,
            "born_at": att.get("first_delivered_at") or att.get("submit_at") or round(now, 3),
            "created_at": round(now, 3),
            "first_idle_at": round(now, 3),
            "idle_since": round(now, 3),
            "last_seen": round(now, 3),
        }
        if _has_provider_baseline(cur_base):
            card_init["created_prov_base"] = cur_base
        card = grab["warm_cards"][sname] = card_init
        task.pop("reconcile_op_id", None)
        task.pop("reconcile_warned", None)
        return _converge_allocated_session_in_tx(
            conn, pid, owner, task, grab, card, now, board_jobs=board_jobs, events=events, reconciled=True,
        )

    # 开卡仍在途时，即使列表为空也不能解冻。
    if cur_att_op and cur_att_op in inflight_ops:
        return _keep_pending_reconcile(task, "still_inflight", now)
    if not fresh_ok:
        return _keep_pending_reconcile(task, fresh_why, now)

    # 彻底消除跨机墙钟比较！全量基于供给侧同源逻辑基线 (boot_id, sample_seq, observed_at) 与精准 reconcile_op_id 确权
    prov_base = att.get("prov_base") if isinstance(att.get("prov_base"), Mapping) else None
    has_base = _has_provider_baseline(prov_base)
    matched_rec_op = bool(reconcile_op_id and exp_rec_op and str(reconcile_op_id) == exp_rec_op)
    was_deliv = bool(
        att.get("last_delivered_at")
        or att.get("first_delivered_at")
        or (cur_att_op and AG.provider_op_was_delivered(pid, cur_att_op))
    )
    if has_base:
        if not _is_sample_after_provider_baseline(
            prov_base, provider_epoch=provider_epoch,
            boot_id=boot_id,
            sample_seq=sample_seq,
            observed_at=observed_at,
            reconciled=from_reconciled,
        ):
            return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": "stale_snapshot_before_submit_or_delivery"}
    elif was_deliv and not matched_rec_op:
        # 已投递但缺失供给侧基线：拒绝普通心跳解冻，等待精准 reconcile_op_id 现采回执或供给侧建立新基线
        return {"action": "kept_reconcile", "task_id": task["id"], "found": False, "reason": "stale_snapshot_before_submit_or_delivery"}

    for endpoint, accel in conflicting_anonymous_sessions(
        sessions, grab["warm_cards"], target_accel=att.get("accel"), baseline_endpoints=att.get("baseline_endpoints"),
    ):
        return _manual_create_conflict(task, "anonymous_endpoint", ts, endpoint=endpoint, accel=accel)

    _resolve_create(grab, task, ts, "reset_waiting")
    was_warned = bool(task.get("reconcile_warned"))
    reported = att.pop("reported_loss", False)
    tier_cooled = _restore_waiting(conn, pid, task, grab, att, ts)
    # 例行瞬态/超时对账确认未开卡不再刷 events；仅滞留告警过、回执丢失或提交超时恢复保留审计日志
    if was_warned or reported:
        events.append({
            "kind": "grab",
            "host": pid,
            "who": owner,
            "msg": f"Colab 池 {pid} 抢卡任务 {task['id']} 对账完成：未发现已开会话，已安全重置回守候",
        })
    return {"action": "reset_waiting", "task_id": task["id"], "found": False, **({"tier_cooled": True} if tier_cooled else {})}


def _converge_allocated_session_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    task: dict[str, Any],
    grab: dict[str, Any],
    card: dict[str, Any],
    now: float,
    *,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    events: list[dict[str, Any]],
    reconciled: bool = False,
) -> dict[str, Any]:
    """分配成功或对账发现已开卡后的统一收敛（切主冻结拦截 / 正常绑定 / 迟到分配转交或保卡，P1-N06/P2-N01）。"""
    ts = round(now)
    sname = str(card["session_name"])
    reset_web_guide(grab, now)
    task.update(err_count=0, last_err=None, next_retry_at=None)
    grab["error_streak"] = 0
    # 直接回执与对账发现走同一入口，先确认探测成功再按新上限签租，并清理对应档位瞬态失败计数。
    attempt = task.get("attempt") or {}
    if card.get("accel"):
        _clear_tier_transient_streak(grab, colab_tier_key(card))
    if isinstance(attempt, Mapping) and attempt.get("accel"):
        _clear_tier_transient_streak(grab, colab_tier_key(attempt))
    _clear_create_conflict(task, attempt)
    card["origin_op_id"] = attempt.get("op_id")
    probe = attempt.get("probe_from")
    if probe is not None and probe == grab.get("detected_cap") and not attempt.get("cap_reset"):
        # 申请期间原有卡可能已经释放，只有并发确实增加时才上调。
        if _occupied_pool_slots_in_conn(conn, pid, grab, now, include_inflight_grabs=False) >= probe:
            _record_session_cap(grab, probe + 1, now)
    # 切主整池冻结态下，即使迟到分配或对账发现已开实例，也绝不自动生成新 launch_worker
    if grab.get("lease_frozen"):
        task["status"] = "paused"
        task["updated_at"] = ts
        task["rev"] = int(task.get("rev") or 0) + 1
        task["last_note"] = f"主备切换已冻结整池，已登记会话 {sname} 等待池主核实解冻后再启动或释卡"
        events.append({
            "kind": "grab", "host": str(card.get("host_id") or pid), "who": owner,
            "msg": f"Colab 池 {pid} 处于切主冻结态，已暂存分配会话 {sname} 暂不自动拉起 worker",
        })
        return {"action": "frozen_held", "task_id": task["id"], "session_name": sname}

    if supply_blocked(pid, now):
        task.update(status="done", updated_at=ts, done_at=ts, last_note="正在确认本机连接，已保留分到的实例")
        return {"action": "frozen_held", "task_id": task["id"], "session_name": sname}
    orig_jid = task.get("job_id")
    cancel_req = bool(task.get("cancel_requested"))
    tid = str(task.get("id") or "")
    # 抢卡期间队列可能重排，分配到卡后按同一规则选当前首个兼容任务。
    selected = _next_queued_job_in_conn(
        conn, pid, grab=grab, exclude_task_id=tid, board_jobs=board_jobs, card=card, now=now, fresh=True,
        exclude_job_ids={orig_jid} if cancel_req and isinstance(orig_jid, int) else set(),
    )
    if selected is not None:
        bound = _reserve_warm_card_launch_in_tx(conn, pid, card, selected, grab, now, exclude_task_ids={tid}, fresh=True)
        if bound.get("bound"):
            reassigned = selected["job_id"] != orig_jid
            task.update(status="done", done_at=ts, updated_at=ts, rev=int(task.get("rev") or 0) + 1)
            prefix = "对账确认已分配" if reconciled else "抢卡成功"
            # 抢卡意图仍属原提交者，转交时不要把新任务的名称写回原意图。
            task["last_note"] = (f"会话 {sname} 已转交下一兼容任务" if reassigned else
                                 f"{prefix}：会话 {sname}（{card.get('accel')}）已预约启动任务 {selected['job_name']}")
            events.append({
                "kind": "grab", "host": str(card.get("host_id") or pid), "who": selected["submitted_by"],
                "msg": f"Colab 池 {pid} {prefix} {sname}（{card.get('accel')}），正在启动任务 {selected['project']}/{selected['job_name']}",
            })
            return {"action": "reassigned" if reassigned else "launched", "task_id": task["id"],
                    "session_name": sname, "job_id": selected["job_id"], **bound}

    # 迟到分配仍是本池热卡。结清本次抢卡，统一由空闲巡检决定何时释放。
    task.update(status="cancelled", done_at=ts, updated_at=ts, rev=int(task.get("rev") or 0) + 1,
                last_note=f"暂时没有可派任务，保留热卡 {sname}")
    return {"action": "held", "task_id": task["id"], "session_name": sname}


def _reconcile_orphans(conn, pid, grab, sessions, sample, now, inflight, events):
    """仅完整新心跳可推进两次复核。候选不进入排位，也不作为可用热卡。"""
    from .model import colab_pool_owner
    old = grab["orphan_candidates"]
    current = {}
    reserved = {(task.get("attempt") or {}).get("session_name") for task in grab["tasks"]
                if task.get("status") in ("submitting", "running", "needs_reconcile")}
    occupied = None
    for session in sessions:
        name = session_key(session, grab["warm_cards"])
        if (inflight or grab["lease_frozen"] or name in reserved or name in grab["warm_cards"]
                or name in grab["adopted_sessions"] or name in grab["recently_stopped"]
                or session.get("local_busy") is not False or not session.get("endpoint")
                or session.get("guard_state", "") not in ("idle", "") or not session.get("origin_op_id")
                or not is_pool_owned_session(name, grab, pool_id=pid, origin_op_id=session["origin_op_id"])):
            continue
        if occupied is None:
            occupied = _occupied_identities(conn, pid)
        if session.get("instance_id") in occupied or session.get("host_id") in occupied:
            continue
        identity = {k: session.get(k) for k in ("origin_op_id", "endpoint", "instance_id", "host_id", "attempt_id", "lease_gen")}
        last = old.get(name, {})
        if last.get("identity") != identity:
            current[name] = {"identity": identity, "since": now, "base": sample.baseline}
        elif now - last["since"] < 60 or not _is_sample_after_provider_baseline(
                last["base"], provider_epoch=sample.baseline["provider_epoch"], boot_id=sample.boot_id, sample_seq=sample.sample_seq,
                observed_at=sample.observed_at, reconciled=sample.reconciled):
            current[name] = last
        else:
            card = dict(identity, session_name=name, orphan=True, created_prov_base=sample.baseline)
            grab["warm_cards"][name] = card
            _enter_releasing_in_tx(pid, colab_pool_owner(pid), name, card, grab, now,
                                   reason="本池遗留会话连续两次核对无租约", events=events, release_base=sample.baseline)
    grab["orphan_candidates"] = current
    return current != old
