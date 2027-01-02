"""抢卡节拍、心跳与回执处理、手工收编及抢卡控制。"""
from __future__ import annotations

import copy
import math
import random
import secrets
import sqlite3
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from ..i18n import notice
from .. import colab_cli as CC
from .. import fleetgrab as FG
from .. import lease as LS
from .. import store as DB
from .. import util
from ..config import project_pauses
from ..records import log_events
from ..state import load_json

from . import budgets, dispatch_queue, recovery, reservations as R
from .grab_policy import (
    Change, HARD_REASONS, _limited_streak, _try_count, account_blocked, allocate, backoff_stage,
    needs_shorter_retry, new_failure_kind, record_retry, recoverable_trip, schedule_retry, web_inflight_block,
)
from .schedule import _QueueRound, _ordered_intents, packing_history
from .attempts import (
    _enter_releasing_in_tx, stop_recovered, _expire_stale_leases_in_tx, _queue_plan_in_conn,
    _next_queued_job_in_conn, _warm_jobs_in_conn, _occupied_pool_slots_in_conn, _online_pool_agent_host,
    _prefetch_board_deps_for_pool, _check_pool_capacity_in_tx,
)
from .billing import _effective_job_limits, _pool_defaults_in_conn, _pstate_balance_hwm_t, _reserve_cu_check_in_conn
from .budgets import check_cu_budgets
from .leases import (
    cancel_launch_in_tx, launch_write_tx, settle_unstarted_launch, inspect_recovery_cancel, recovery_allowed, reserve_packed_in_tx, _commit_launching_card_running_in_tx, _dispatch_reserved_pool_lease_start, _ephemeral_matches_launch_card,
    _reconcile_ephemeral_terminal_jobs, _reserve_online_warm_card_reuse_in_tx, _reserve_warm_card_launch_in_tx,
)
from .model import (
    GRAB_TERMINAL, LIVE_SESSION_STATUSES, ColabPoolError, DEFAULT_IDLE_RELEASE_S, GRAB_429_BASE_S, GRAB_429_CAP_S, GRAB_DEFAULT_SETTINGS,
    GRAB_RECONCILE_ATTENTION_GRACE_S, GRAB_STOP_ALERT_STREAK, GRAB_STOP_RETRY_BASE_S, GRAB_STOP_RETRY_CAP_S, GRAB_SUBMIT_TIMEOUT_S, _ACCEL_CANON,
    tier_eligible, grab_web_guide_state, manual_stoppable, pending_manual_stop, manual_stop_conflict,
    anonymous_baseline, CREATE_CONFLICTS, is_quiet_reconciling_task, session_index, web_session_key, web_binding, adopted_binding, web_candidate, web_adoption_blocked, web_replacement_task, valid_endpoint, session_changes_blocked,
    web_sample_ready,
    _pending_submission, _probe_delay, effective_cap, _record_session_cap, _ack_provider_baseline, _actor_name, _clean_str,
    _clear_tier_transient_streak, _cool_unavailable, _unavailable_key, _has_provider_baseline, _json_loads_dict,
    _mapping_or_empty, _mark_session_stopped_in_tx, _merge_provider_baseline, _new_host_id_for_session,
    _new_managed_session_name, _norm_colab_grab, _norm_provider_baseline, _notify_colab_grab,
    _pool_effective_targets, _provider_row, _provider_sample_baseline, _queue_cancel_in_tx,
    _queue_cleanup_in_tx, _queue_outbox_in_tx, _record_processed_op, _refresh_unsubmitted_task_targets,
    slot_items, _save_grab_in_tx, _write_provider_state_in_tx, _session_matches_targets, _update_mem_watermark, canonical_pool_id, colab_pool_owner,
    colab_tier_key, is_managed_session_name, is_pool_owned_session, next_colab_check_at,
    _grab_already_delivered, queued_job, queued_targets, task_targets, normalize_colab_targets, validate_colab_grab_settings, _sessions_snapshot_trustworthy,
)
from .pools import (
    _POOL_SELECT, _ensure_pool_row_in_tx, _pool_grab, _require_member_in_tx, ensure_migrated, get_pool,
    need_pool_owner, need_card_release, save_drive_summary,
)
from .provider import (
    launch_not_sent, launch_proved, unstarted_ready, public_assignment, launch_action, launch_probe_allowed, launch_probe_delay, launch_retry_at, _sample_order,
    _advance_sample_watermark_in_tx, _ensure_lease_owner_checked_in_tx, flush_pool_side_effects,
    is_pool_dispatch_frozen, is_pool_lease_frozen,
)
from .guard import cancel_environment, verified_cancel, freeze_card, had_idle_agent, supply_blocked
from .sessions import (
    confirm_missing_sessions, confirm_web_adoption, _converge_allocated_session_in_tx, _inspect_orphaned_and_idle_cards_in_tx,
    _reconcile_task_with_sessions_in_tx, _sync_warm_cards_from_sessions,
)

if TYPE_CHECKING:
    from ..config import Actor


def _select_next_colab_tier(
    targets: Sequence[dict[str, Any]],
    grab: Mapping[str, Any],
    now: float,
    *,
    resume_after: str | None = None,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """按原档号循环选取可用顺位。普通 503 或同档连续断连后优先试下一档。"""
    cool = _mapping_or_empty(grab.get("tier_cool"))
    eligible_exists = False
    earliest_cool: float | None = None
    ordered = list(enumerate(targets, 1))
    if resume_after:
        # 慢请求可能耗尽前一档的冷却时间，不能每次都从首档开始。
        start = next((i for i, t in ordered if colab_tier_key(t) == resume_after), 0)
        ordered = ordered[start:] + ordered[:start]
    for idx, t in ordered:
        tk = colab_tier_key(t)
        if not tier_eligible(grab, tk):
            continue
        eligible_exists = True
        until = cool.get(tk)
        if isinstance(until, (int, float)) and now < float(until):
            if earliest_cool is None or float(until) < earliest_cool:
                earliest_cool = float(until)
            continue
        return idx, dict(t), None
    if not eligible_exists:
        return None, None, "all_ineligible"
    return None, None, f"cooling_until:{round(earliest_cool or now)}"


def _parse_cooling_until(skip_why: str | None) -> float | None:
    """解析 _select_next_colab_tier 返回的 cooling_until:<ts> 到期时刻。"""
    if isinstance(skip_why, str) and skip_why.startswith("cooling_until:"):
        try:
            return float(skip_why.split(":", 1)[1])
        except ValueError:
            return None
    return None


def _schedule_colab_next_check(
    grab: dict[str, Any],
    pool_targets: Sequence[dict[str, Any]],
    now: float,
    *,
    force_recalc: bool = False,
    immediate_if_ready: bool = False,
) -> int | None:
    """各任务取自身退避与可用档位的较晚时刻，池取最早机会并尊重账号限流。"""
    nxt = grab.get("next_check_at")
    if force_recalc or not isinstance(nxt, (int, float)):
        nxt = next_colab_check_at(now, grab.get("settings") or GRAB_DEFAULT_SETTINGS)
    times = []
    for task in _waiting_intents(grab, now):
        tier, _, why = _select_next_colab_tier(task_targets(task, pool_targets), grab, now)
        cool = _parse_cooling_until(why)
        retry = task.get("next_retry_at") or 0
        if cool or retry > now:
            times.append(max(cool or 0, retry))
        elif tier is not None:
            times.append(round(now) if immediate_if_ready else nxt)
    scheduled = max(min(times), grab.get("rate_limit_until") or 0) if times and not account_blocked(grab) else None
    grab["next_check_at"] = scheduled
    return scheduled


def _mark_refused_grab(att: dict[str, Any], task: dict[str, Any], ts: int) -> None:
    att["submit_sent"] = False
    att["refused"] = True
    task["status"] = "cancelled" if task.get("cancel_requested") else "waiting"
    if task["status"] == "cancelled":
        task["done_at"] = ts
    task["matched_target"] = None


@dataclass(frozen=True)
class _GrabReply:
    """抢卡回执关联的池、任务和本次响应。"""

    pid: str
    owner: str
    op_id: str
    now: float
    grab: dict[str, Any]
    task: dict[str, Any]
    out: dict[str, Any]
    events: list[dict[str, Any]]
    assign_ms: object = None


def _handle_session_cap(conn: sqlite3.Connection, reply: _GrabReply, att: dict[str, Any], ts: int) -> None:
    """只统计已经占用的卡，撤回未投递申请。已投递和待对账的尝试继续占槽。"""
    grab, task = reply.grab, reply.task
    _mark_refused_grab(att, task, ts)
    task.update(last_reason="session_cap", updated_at=ts, rev=task["rev"] + 1,
                last_note="账号并发会话已满，等待空位")
    reply.out.update(action="session_cap")
    if att.get("cap_reset"):
        return
    count = _occupied_pool_slots_in_conn(conn, reply.pid, grab, reply.now, include_inflight_grabs=False)
    _record_session_cap(grab, count, reply.now)
    if not count:
        task["last_note"] = "账号并发会话已满，池外会话可能占用了名额，稍后重试"
    grab["next_check_at"] = ts
    _defer_unpolled_grabs(reply, ts)


def _defer_unpolled_grabs(reply: _GrabReply, ts: int) -> None:
    """账号级拒绝后连未领取的发件箱也要退回，不能只拦下一轮节拍。"""
    from .. import agent as AG
    grab, task = reply.grab, reply.task
    inflight = frozenset(AG.provider_status(reply.pid, t=reply.now).get("inflight_ops") or ())
    for other in grab["tasks"]:
        if other.get("status") != "submitting" or _grab_already_delivered(reply.pid, other, inflight):
            continue
        old = other["attempt"]
        _queue_cancel_in_tx(grab, old["op_id"])
        _mark_refused_grab(old, other, ts)
        # 未投递的申请只共享池级等待，不能把自己的历史失败算成限流。
        other.update(attempt=None, try_count=max(0, _try_count(other) - 1), limited_streak=_limited_streak(other),
                     last_reason=task["last_reason"], last_note=task["last_note"], updated_at=ts, rev=other["rev"] + 1)


def _handle_tier_refusal(reply, att, tk, pool_targets, ts, *, unavailable, rng):
    """412 和快查未发现新卡的 503 都只暂避当前档，其他可用顺位可立即申请。"""
    grab, task = reply.grab, reply.task
    if unavailable and tk:
        delay = _cool_unavailable(grab, att, tk, ts, assign_ms=reply.assign_ms, rng=rng)
    else:
        delay = next_colab_check_at(ts, grab["settings"]) - ts
        if tk:
            grab.setdefault("tier_cool", {})[tk] = ts + delay
    _mark_refused_grab(att, task, ts)
    reason = "暂不可用（HTTP 503）" if unavailable else "满卡（412）"
    task.update(last_note=f"档位 {tk or '目标'} {reason}，该档 {delay} 秒后重试",
                last_err=None, updated_at=ts, rev=int(task.get("rev") or 0) + 1)
    record_retry(task, ts, reason="unavailable" if unavailable else "capacity_412")
    choices = task_targets(task, pool_targets)
    next_tier, _, _ = _select_next_colab_tier(choices, grab, reply.now, resume_after=att.get("resume_after"))
    _schedule_colab_next_check(grab, pool_targets, reply.now, force_recalc=True,
                               immediate_if_ready=task["status"] == "waiting")
    reply.out.update(action="cooled_503" if unavailable else "cooled_412", next_tier=next_tier)


def _apply_grab_failure(
    conn: sqlite3.Connection,
    reply: _GrabReply,
    err_kind: str,
    tk: str,
    ts: int,
    att: dict[str, Any],
    row: tuple[Any, ...],
    rng: random.Random | None,
    detail: str,
    *,
    http_code: object = None,
) -> tuple[str, str] | None:
    """区分档位拒绝、待对账与连续异常。"""
    notify_msg = None
    if err_kind in ("capacity", "unavailable", "ineligible", "limited") and "probe_due" in att and not att.get("cap_reset"):
        # 机型和限流均未给出并发证据，保留原探测窗口，仍按各自冷却处理。
        reply.grab["next_probe_at"] = att["probe_due"]
    pool_targets = _pool_effective_targets(row, reply.grab)
    jid = reply.task.get("job_id")
    if isinstance(jid, int) and CC.new_refused(err_kind):
        # 在途期间可能调整过池或移过队列。仅在确认拒绝后替换本次申请快照。
        queued_targets(conn, reply.pid, jid, pool_targets, task=reply.task)
    if err_kind in ("session_cap", "capacity", "ineligible", "limited") and tk:
        _clear_tier_transient_streak(reply.grab, tk)
    if err_kind == "session_cap":
        _handle_session_cap(conn, reply, att, ts)
    elif err_kind in ("capacity", "unavailable"):
        _handle_tier_refusal(reply, att, tk, pool_targets, ts, unavailable=err_kind == "unavailable", rng=rng)
    elif err_kind == "limited":
        streak = int(reply.grab.get("rate_limit_streak") or 0) + 1
        reply.grab["rate_limit_streak"] = streak
        delay = FG.backoff_with_jitter(streak, base_s=GRAB_429_BASE_S, cap_s=GRAB_429_CAP_S, rng=rng)
        until = max(reply.grab.get("rate_limit_until") or 0, ts + delay)
        reply.grab["rate_limit_until"] = until
        reply.grab["next_check_at"] = until
        _mark_refused_grab(att, reply.task, ts)
        reply.task["next_retry_at"] = until
        reply.task["last_note"] = f"触发 Colab 限流（429），指数退避 {until - ts} 秒后重试（第 {streak} 次）"
        reply.task["updated_at"] = ts
        reply.task["rev"] = int(reply.task.get("rev") or 0) + 1
        record_retry(reply.task, ts, reason="limited_429")
        _defer_unpolled_grabs(reply, ts)
        _schedule_colab_next_check(reply.grab, pool_targets, reply.now)
        reply.out.update(action="backoff_429", delay_s=delay, streak=streak)
    elif err_kind == "ineligible":
        if tk:
            reply.grab.setdefault("ineligible_tiers", {})[tk] = {"at": ts, "reason": detail or "账号无该加速器订阅资格（400）"}
        att["submit_sent"] = False
        att["refused"] = True
        choices = task_targets(reply.task, pool_targets)
        next_tier, _, skip_why = _select_next_colab_tier(choices, reply.grab, reply.now)
        reply.task["matched_target"] = None
        reply.task["last_reason"] = "ineligible_400"
        if reply.task.get("cancel_requested"):
            reply.task["status"] = "cancelled"
            reply.task["done_at"] = ts
        elif choices and skip_why == "all_ineligible":
            reply.task["status"] = "paused"
            reply.task["last_note"] = f"全部配置档位均无订阅资格（400，最后档位 {tk}），已暂停"
        else:
            reply.task["status"] = "waiting"
            reply.task["last_note"] = (
                f"档位 {tk} 无订阅资格（400），已跳过顺延下一档（第 {next_tier} 档）"
                if next_tier is not None
                else f"档位 {tk} 无订阅资格（400），其余可用档位冷却中，等待解冷后重试"
            )
        _schedule_colab_next_check(
            reply.grab, pool_targets, reply.now,
            force_recalc=False,
            immediate_if_ready=(reply.task["status"] == "waiting"),
        )
        reply.task["updated_at"] = ts
        reply.task["rev"] = int(reply.task.get("rev") or 0) + 1
        reply.out.update(action="skipped_400", skipped_tier=tk, next_tier=next_tier)
    elif not CC.new_refused(err_kind):
        reply.task["status"] = "needs_reconcile"
        repeated = reply.task.get("last_reason") == f"reconcile_{err_kind}" and reply.task.get("err_count")
        reply.task["last_reason"] = f"reconcile_{err_kind}"
        att["failure_kind"] = err_kind
        norm_http_code = CC.extract_http_code(detail, http_code=http_code)
        if norm_http_code:
            att["failure_http_code"] = norm_http_code
        else:
            att.pop("failure_http_code", None)
        att["failure_summary"] = CC.failure_summary(detail, err_kind, command="new", http_code=norm_http_code or None)
        att["reconcile_at"] = round(reply.now, 3)
        reply.task.pop("reconcile_warned", None)
        reply.task["last_err"] = None
        summary = str(att["failure_summary"] or "").strip()
        reply.task["last_note"] = f"{summary}，正在确认是否已开卡" if summary else "未收到开卡结果，正在确认"
        reply.task["updated_at"] = ts
        reply.task["rev"] = int(reply.task.get("rev") or 0) + 1
        att["stage"] = "needs_reconcile"
        rec_op = f"rec-{secrets.token_hex(6)}"
        reply.task["reconcile_op_id"] = rec_op
        reply.grab["control_gen"] = int(reply.grab.get("control_gen") or 0) + 1
        _queue_outbox_in_tx(
            reply.grab, "sessions",
            {"pool_id": reply.pid, "reason": "reconcile", "task_id": reply.task["id"], "attempt_op_id": reply.op_id},
            rec_op, reply.now,
        )
        # 例行瞬态/超时对账不再每轮刷 events；仅回执丢失异常保留审计日志
        if err_kind == "lost" and not repeated:
            att["reported_loss"] = True
            reply.events.append({
                "kind": "grab", "host": reply.pid, "who": reply.owner,
                "msg": f"Colab 池 {reply.pid} 抢卡任务 {reply.task['id']} 回执丢失，已冻结为 needs_reconcile 等待只读对账",
            })
        reply.out.update(action="needs_reconcile", reconcile_op_id=rec_op)
    else:
        notify_msg = _handle_refused_error(reply, att, err_kind, detail, pool_targets, ts)
    return notify_msg


def _handle_refused_error(reply, att, err_kind, detail, pool_targets, ts):
    """沿用共享计数和硬故障通知，预检失败改按本池节拍等待。"""
    att["submit_sent"] = False
    att["refused"] = True
    tripped, err_cnt = FG.apply_task_error_streak(
        reply.task,
        HARD_REASONS.get(err_kind) or CC.failure_summary(detail, err_kind, command="new"),
        reply.now,
        max_streak=1 if err_kind in HARD_REASONS else FG.MAX_ERR_STREAK,
        last_reason=err_kind or "other",
        on_reset=lambda x: x.__setitem__("matched_target", None),
    )
    if (tripped or reply.task["status"] == "waiting") and recoverable_trip(reply.task):
        schedule_retry(reply.task, ts, next_colab_check_at(ts, reply.grab["settings"]))
        tripped = False
    if tripped and account_blocked(reply.grab):
        _defer_unpolled_grabs(reply, ts)
    _schedule_colab_next_check(reply.grab, pool_targets, reply.now)
    reply.grab["error_streak"] = int(reply.grab.get("error_streak") or 0) + 1
    reply.out.update(action="tripped" if tripped else "error_retry", err_count=err_cnt, tripped=tripped)
    if tripped:
        msg = notice("grab", severity="urgent", pool=reply.pid, count=err_cnt, reason=reply.task["last_err"])
        reply.events.append({"kind": "grab", "host": reply.pid, "who": reply.owner, "msg": msg})
        return reply.owner, msg
    return None


def handle_grab_new_result(
    pool_id: str,
    op_id: str,
    result: Mapping[str, Any],
    *,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """处理供给侧对 `new` 抢卡指令的执行回执（幂等响应一致 + 事务化发件箱补刷 + 412/429/400/timeout/成功/迟到收敛/tripped 熔断，P0-02/P1-N04/P2-N01）。"""
    LS.need("处理 Colab 池抢卡回执")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    ts = round(now)
    board_jobs = _prefetch_board_deps_for_pool(pid, now)
    events: list[dict[str, Any]] = []
    notify_msg: tuple[str, str] | None = None
    out: dict[str, Any] = {"ok": True, "pool_id": pid, "op_id": op_id}
    replayed_resp: dict[str, Any] | None = None

    with DB.colab_write_tx("处理 Colab 池抢卡回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
        owner = str(row[1])
        pstate, grab = _pool_grab(row)
        # 前置切主检测：新主即使首次 tick 尚未运行，收到迟到 new 回执也先冻结整池
        _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            replayed_resp = {**cached, "ok": True, "pool_id": pid, "op_id": op_id, "idempotent_replay": True}
        else:
            task = next(
                (
                    x for x in grab["tasks"]
                    if isinstance(x.get("attempt"), Mapping) and str(x["attempt"].get("op_id") or "") == str(op_id)
                ),
                None,
            )
            if task is None:
                return {"ok": True, "pool_id": pid, "op_id": op_id, "ignored": True}
            if task.get("status") in GRAB_TERMINAL:
                res = {"ok": True, "pool_id": pid, "op_id": op_id, "ignored": True, "idempotent_replay": True}
                _record_processed_op(grab, op_id, "new", res, ts)
                _save_grab_in_tx(conn, pid, pstate, grab, now)
                replayed_resp = res
            else:
                att = task.setdefault("attempt", {})
                ok = bool(result.get("ok"))
                http_code = result.get("http_code")
                err_kind = str(result.get("error_kind") or "")
                detail = str(result.get("error") or result.get("detail") or "").strip()
                mt = _mapping_or_empty(task.get("matched_target"))
                tk = colab_tier_key(mt) if mt else ""

                if ok:
                    sname = str(result.get("session_name") or att.get("session_name") or "").strip()
                    if sname != att.get("session_name") or not is_managed_session_name(sname, owner=owner):
                        raise ColabPoolError(409, "分配会话与原申请身份不匹配")
                    acc = _ACCEL_CANON.get(str(result.get("accel") or mt.get("accel") or "CPU").strip().lower(), str(mt.get("accel") or "CPU"))
                    hm = bool(result.get("high_mem", mt.get("high_mem", False)))
                    card_base = _ack_provider_baseline(pid, grab, result)
                    card: dict[str, Any] = {
                        "session_name": sname, "origin_op_id": op_id,
                        "host_id": _new_host_id_for_session(sname),
                        "instance_id": f"inst-{secrets.token_hex(5)}",
                        "endpoint": str(result.get("endpoint") or ""),
                        "accel": acc,
                        "high_mem": hm,
                        "state": "warm_idle",
                        "adopted": False,
                        "created_at": round(now, 3),
                        "first_idle_at": round(now, 3),
                        "idle_since": round(now, 3),
                        "last_seen": round(now, 3),
                    }
                    if _has_provider_baseline(card_base):
                        card["created_prov_base"] = card_base
                    grab.setdefault("warm_cards", {})[sname] = card
                    grab.get("recently_stopped", {}).pop(sname, None)
                    if (grab.get("rate_limit_until") or 0) <= now:
                        grab["rate_limit_streak"] = 0
                        grab["rate_limit_until"] = None
                    conv = _converge_allocated_session_in_tx(
                        conn, pid, owner, task, grab, card, now, board_jobs=board_jobs, events=events,
                    )
                    out.update(conv)
                    out["op_id"] = op_id  # 保持顶层 op_id 与重放契约严格一致（P2-N01）
                else:
                    reply = _GrabReply(pid, owner, op_id, now, grab, task, out, events, result.get("assign_ms"))
                    err_kind = new_failure_kind(detail, http_code, err_kind, outcome=result.get("outcome"))
                    if not CC.new_refused(err_kind) and result.get("provider_observed_at"):
                        # 迟到的开卡前空列表不能证明本次申请落空。
                        att["prov_base"] = _merge_provider_baseline(att.get("prov_base"), _ack_provider_baseline(pid, grab, result))
                    notify_msg = _apply_grab_failure(conn, reply, err_kind, tk, ts, att, row, rng, detail, http_code=http_code)

                _record_processed_op(grab, op_id, "new", out, ts)
                _save_grab_in_tx(conn, pid, pstate, grab, now)

    # 无论首次还是重放，一律补刷事务化发件箱与收尾补偿（彻底封堵业务提交后 outbox 丢单窗口）
    flush_pool_side_effects(pid, t=now)
    if replayed_resp is not None:
        return replayed_resp
    if events:
        log_events(events, now)
    if notify_msg is not None:
        _notify_colab_grab(notify_msg[0], notify_msg[1])
    FG.notify_grab_wake()
    return out


def _job_inactive(conn, pid, task):
    jid = task.get("job_id")
    return type(jid) is int and queued_job(conn, pid, jid) is None


def _stale_retries(grab, now):
    """倒计时和写事务共用判定，切主冻结及提交未决期间不动申请。"""
    if grab.get("lease_frozen"):
        return
    next_check = next_colab_check_at(now, grab["settings"])
    for task in grab["tasks"]:
        if needs_shorter_retry(task, next_check) and not _pending_submission(task) and not FG.is_expired(task, now):
            yield task, next_check


def _align_tier_retry(grab, task, targets, next_check):
    """收敛存量长等待时，若全档均需等更久，先放开上次尝试的档位。"""
    choices = task_targets(task, targets)
    keys = [colab_tier_key(t) for t in choices]
    eligible = [key for key in keys if tier_eligible(grab, key)]
    cool = grab["tier_cool"]
    if _select_next_colab_tier(choices, grab, next_check)[0] is not None:
        return
    attempt = task.get("attempt") or {}
    key = colab_tier_key(attempt) if attempt.get("accel") else next(iter(eligible), None)
    if key and _unavailable_key(key) in grab.get("tier_transient_streak", {}):
        return
    if key in eligible and key in cool and cool[key] != next_check:
        cool[key] = next_check
        task["last_note"] = "已确认未开卡，按巡检间隔重试"


def _settle_retries(conn, pid, grab, now, targets):
    ts = round(now)
    changed = False
    for task, next_check in _stale_retries(grab, now):
        schedule_retry(task, ts, next_check)
        _align_tier_retry(grab, task, targets, next_check)
        task.update(updated_at=ts, rev=int(task.get("rev") or 0) + 1)
        changed = True
    changed |= _settle_tripped(conn, pid, grab, now, targets)
    if changed:
        _schedule_colab_next_check(grab, targets, now)
    return changed


def _settle_tripped(conn, pid, grab, now, targets):
    """只看本事务的队列记录。目标为空也可能只是暂时没有匹配档位。"""
    changed = False
    ts = round(now)
    for task in grab["tasks"]:
        if task.get("status") != "tripped" or type(task.get("job_id")) is not int or _pending_submission(task):
            continue
        if _job_inactive(conn, pid, task):
            Change(task, "job_inactive", False, {}).apply(ts)
        elif (not grab.get("lease_frozen") and not FG.is_expired(task, now)
              and recoverable_trip(task) and (choices := queued_targets(conn, pid, task["job_id"], targets))):
            task.update(targets=choices, target_block_reason=None)
            schedule_retry(task, ts, next_colab_check_at(now, grab["settings"]))
            task.update(updated_at=ts, rev=int(task.get("rev") or 0) + 1)
        else:
            continue
        changed = True
    return changed


def _expire_pending_grabs(
    pid: str,
    grab: dict[str, Any],
    now: float,
    ts: int,
    prov_online: bool,
    *,
    events: list[dict[str, Any]] | None = None,
    owner: str = "",
) -> bool:
    changed = False
    for gt in grab["tasks"]:
        if gt.get("status") == "submitting":
            att = _mapping_or_empty(gt.get("attempt"))
            sub_at = att.get("submit_at")
            if isinstance(sub_at, (int, float)) and (now - float(sub_at)) >= GRAB_SUBMIT_TIMEOUT_S:
                gt["status"] = "needs_reconcile"
                repeated = gt.get("last_reason") == "submit_timeout" and gt.get("err_count")
                gt["last_reason"] = "submit_timeout"
                gt["last_note"] = "开卡响应超时，正在确认是否已开卡"
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt.pop("reconcile_warned", None)
                att_d = gt["attempt"] if isinstance(gt.get("attempt"), dict) else gt.setdefault("attempt", {})
                att_d["stage"] = "needs_reconcile"
                att_d["reconcile_at"] = round(now, 3)
                changed = True
                if events is not None and not repeated:
                    att_d["reported_loss"] = True
                    events.append({
                        "kind": "grab", "host": pid, "who": owner,
                        "msg": f"Colab 池 {pid} 抢卡任务 {gt['id']} 等待分配回执超时，已冻结为 needs_reconcile 等待只读核对",
                    })
                if prov_online:
                    rec_op = f"rec-{secrets.token_hex(6)}"
                    gt["reconcile_op_id"] = rec_op
                    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
                    _queue_outbox_in_tx(
                        grab, "sessions",
                        {"pool_id": pid, "reason": "timeout_reconcile", "task_id": gt["id"], "attempt_op_id": att.get("op_id")},
                        rec_op, now,
                    )
        elif gt.get("status") == "needs_reconcile":
            # 切主时已记录整池冻结事件，不再逐条重复提醒。
            if gt.get("reconcile_warned") or grab.get("lease_frozen") or is_quiet_reconciling_task(
                gt, now=now, provider_online=prov_online,
            ):
                continue
            gt["reconcile_warned"] = True
            changed = True
            if events is not None:
                if gt.get("last_reason") in CREATE_CONFLICTS:
                    why = "有实例需要池主确认归属"
                elif not prov_online:
                    why = "供给端离线或尚未就绪，暂时无法确认是否已开卡"
                else:
                    why = f"等待核对已满 {GRAB_RECONCILE_ATTENTION_GRACE_S} 秒，请池主确认是否已开卡"
                events.append({"kind": "grab", "host": pid, "who": owner,
                               "msg": f"Colab 池 {pid} 抢卡任务 {gt['id']} {why}"})
        elif gt.get("status") in FG.EDITABLE_STATUSES and FG.is_expired(gt, now):
            # 队列会自动补单，不能让过期重建绕过暂停或未处理的硬故障。
            if gt["status"] != "waiting" and type(gt.get("job_id")) is int and not (
                    gt["status"] == "tripped" and recoverable_trip(gt)):
                continue
            if not _pending_submission(gt):
                gt["status"] = "expired"
                gt["done_at"] = ts
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["last_note"] = "守候到期，自动结束"
                changed = True

    return changed


def _absorb_waiting_jobs_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    grab: dict[str, Any],
    now: float,
    prov_online: bool,
    targets: list[dict[str, Any]],
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    pending_lease_starts: list[dict[str, Any]] | None,
    pool_res: dict[str, Any],
    history=((), ()),
    context: _QueueRound | None = None,
) -> tuple[set[int], bool]:
    context = context or _QueueRound()
    changed = False
    bound_jids: set[int] = set()
    if prov_online and not grab.get("lease_frozen"):
        from .. import ephemeral as EP
        # 先试全部在跑 VM，每次成功追加后扣减清单名额，物理并发满了也能拼。
        if history is not None and pending_lease_starts is not None and grab["pack_policy"] != "off":
            for name, vm in grab["warm_cards"].items():
                if (vm.get("state") != "busy" or not _session_matches_targets(vm, targets, pool=True)
                        or not is_pool_owned_session(name, grab, pool_id=pid)):
                    continue
                bound = reserve_packed_in_tx(conn, pid, grab, vm, now, board_jobs, history, context=context)
                if bound:
                    pending_lease_starts.append(bound)
                    bound_jids.add(bound["job_id"])
                    pool_res.setdefault("absorbed", []).append(dict(job_id=bound["job_id"], session_name=name, append_slot=True))
                    changed = True
        for sname, card in list((grab.get("warm_cards") or {}).items()):
            if not isinstance(card, dict) or card.get("state") != "warm_idle":
                continue
            if not is_pool_owned_session(sname, grab, pool_id=pid) or not _session_matches_targets(card, targets, pool=True):
                continue
            # card 预约成功后立即进入 launching 或 start_pending；异构卡不兼容时必须 continue 继续匹配后续热卡
            qjob = next(_warm_jobs_in_conn(conn, pid, grab, card, now, board_jobs, history, context), None)
            if qjob is None:
                continue
            c_hid = str(card.get("host_id") or "").strip()
            c_iid = str(card.get("instance_id") or "").strip() or None
            ep_h = _online_pool_agent_host(c_hid, c_iid, t=now) if c_hid else None
            ep_rec = load_json(EP._file(c_hid), None) if (ep_h is not None and c_hid) else None
            has_warm_exec = bool(
                ep_h is not None
                and pending_lease_starts is not None
                and (
                    card.get("warm_agent_ready")
                    or (isinstance(ep_rec, Mapping) and isinstance(ep_rec.get("pool_lease"), Mapping))
                )
            )
            if has_warm_exec:
                # 在线热卡直接复用同一物理 VM 与 instance_id，走事务内原子预约 + 事务外 pool_lease_start
                res_b = _reserve_online_warm_card_reuse_in_tx(
                    conn, pid, card, qjob, grab, now, ep_host=ep_h, board_jobs=board_jobs, history=history, context=context,
                )
                if res_b.get("bound"):
                    assert pending_lease_starts is not None
                    pending_lease_starts.append(res_b)
                    pool_res.setdefault("absorbed", []).append({"job_id": qjob["job_id"], "session_name": sname, "warm_reuse": True})
            elif ep_h is not None and had_idle_agent(card):
                # 已在线但本轮无法派发复用指令，不能另起一个 Agent。
                continue
            else:
                res_b = _reserve_warm_card_launch_in_tx(
                    conn, pid, card, qjob, grab, now, context=context, board_jobs=board_jobs, history=history)
                if res_b.get("bound"):
                    pool_res.setdefault("absorbed", []).append({"job_id": qjob["job_id"], "session_name": sname})
            if res_b.get("bound"):
                bound_jids.add(qjob["job_id"])
                changed = True
            elif res_b.get("capacity_full"):
                break
    return bound_jids, changed


def _tick_pool_timeouts_and_absorb_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    max_c: int,
    idle_s: int,
    targets: list[dict[str, Any]],
    grab: dict[str, Any],
    pstat: Mapping[str, Any],
    now: float,
    *,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    events: list[dict[str, Any]],
    pool_res: dict[str, Any],
    context: _QueueRound | None = None,
    pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] | None = None,
    pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] | None = None,
    pending_lease_starts: list[dict[str, Any]] | None = None,
    pending_lease_resets: list[dict[str, Any]] | None = None,
    history=((), ()),
) -> tuple[bool, int | None]:
    """单池抢卡节拍前半段：唯一消费快照、超时 submitting 冻结、止损巡检、热卡 Absorb（零双算容量）与公平选单建抢卡意图。"""
    ts = round(now)
    prov_online = bool(pstat["online"] and pstat["reconciled"])
    changed = False
    if pstat["online"]:
        _, sync_changed, _gone = _sync_warm_cards_from_sessions(
            grab,
            pstat.get("sessions") or [],
            now,
            pid=pid,
            sessions_ok=bool(pstat.get("sessions_ok", True)),
            sessions_ambiguous=bool(pstat.get("sessions_ambiguous", False)),
            snapshot_seq=int(pstat.get("snapshot_seq") or 0) or None,
            sample_key=str(pstat.get("sample_key") or "") or None,
            sample_seq=int(pstat.get("sample_seq") or 0) or None,
            provider_id=str(pstat.get("provider_id") or "") or None,
            boot_id=str(pstat.get("boot_id") or "") or None,
            observed_at=pstat.get("observed_at"),
            has_sample_identity=bool(pstat.get("has_sample_identity")),
            from_reconciled=bool(pstat.get("reconciled", True)), conn=conn, events=events,
        )
        if sync_changed:
            changed = True
    changed |= _settle_retries(conn, pid, grab, now, targets)
    if _expire_pending_grabs(pid, grab, now, ts, prov_online, events=events, owner=owner):
        changed = True
    if _expire_stale_leases_in_tx(conn, pid, now, grab=grab):
        changed = True
    context = context or _QueueRound()
    if _inspect_orphaned_and_idle_cards_in_tx(
        conn, pid, owner, idle_s, grab, now,
        prov_online=prov_online, allow_release=not session_changes_blocked(pstat, grab, pid),
        events=events, board_jobs=board_jobs, history=history, context=context,
        pending_bindings=pending_bindings,
        pending_finish_recs=pending_finish_recs,
        pending_lease_starts=pending_lease_starts,
        pending_lease_resets=pending_lease_resets,
    ):
        changed = True

    bound_jids, absorbed = _absorb_waiting_jobs_in_tx(conn, pid, grab, now, prov_online, targets, board_jobs, pending_lease_starts, pool_res, history, context)
    if absorbed:
        changed = True
    # 清理已不在 queued 状态的 suppressed_jobs
    sup_map = grab.get("suppressed_jobs") or {}
    if sup_map:
        q_jids = context.jobs.keys() if context.loaded else {
            int(r[0]) for r in conn.execute("SELECT job_id FROM colab_jobs WHERE pool_id = ? AND status = 'queued'", (pid,)).fetchall()
        }
        for k in list(sup_map.keys()):
            if not k.isdigit() or int(k) not in q_jids:
                sup_map.pop(k, None)
                changed = True
    occupied = _new_occupancy(conn, pid, grab, now, pstat)
    next_job, changes = _plan_enqueue(conn, pid, grab, targets, now, occupied, max_c, board_jobs, context,
                                        bound_jids, online=prov_online)
    for change in changes:
        change.apply(ts)
        changed = True
    if next_job is not None:
        wait_h = (grab.get("settings") or {}).get("default_wait_h", GRAB_DEFAULT_SETTINGS["default_wait_h"])
        exp_at = (ts + int(wait_h) * 3600) if wait_h else None
        grab["tasks"].append({
            "id": f"cg_{secrets.token_hex(4)}",
            "rev": 1,
            "status": "waiting",
            "priority": 50,
            "job_id": int(next_job["job_id"]),
            "project": next_job["project"],
            "jobs_name": next_job["jobs_name"],
            "job_name": next_job["job_name"],
            "submitted_by": next_job["submitted_by"],
            "targets": next_job["targets"],
            "matched_target": None,
            "created_at": ts,
            "updated_at": ts,
            "expires_at": exp_at,
            "try_count": 0,
            "err_count": 0,
            "next_retry_at": None,
            "last_reason": None,
            "last_note": "队列有待跑任务且无匹配热卡，已自动挂起抢卡",
            "last_err": None,
            "attempt": None,
        })
        changed = True
    if changes and next_job is None and not _waiting_intents(grab, now):
        grab["next_check_at"] = None
    return changed, occupied


def _pending_probe(grab, occupied, now):
    if occupied == grab.get("detected_cap") and grab["next_probe_at"] > now:
        return max(grab["next_probe_at"], grab.get("rate_limit_until") or 0)
    return None


def _retry_due(grab, occupied, now):
    return (grab.get("next_check_at") or 0) <= now or occupied == grab.get("detected_cap")


def _waiting_intents_with_expiry(grab):
    return (t for t in grab["tasks"] if t.get("status") == "waiting" and t.get("expires_at") and not _pending_submission(t))


def _waiting_intents(grab, now):
    return [t for t in grab.get("tasks") or () if t.get("status") == "waiting" and not FG.is_expired(t, now)]


def _plan_enqueue(conn, pid, grab, targets, now, occupied, max_c, board_jobs, context, bound=(), *, plan=None, online=True):
    """守候只占建单名额。按可用档位和公平顺序保留前排，至多补一单。"""
    tasks = grab["tasks"]
    if (occupied is None or grab.get("lease_frozen") or account_blocked(grab)
            or any(t.get("status") == "needs_reconcile" for t in tasks)):
        return None, ()
    waiting = _waiting_intents(grab, now)
    slots = max(0, max_c - occupied)
    can_replace = online and (grab.get("rate_limit_until") or 0) <= now
    reserved = DB.launching_job_ids(grab).union(bound)
    # 手工和提交未决各留一个名额，热卡预留已计入实占。
    automatic, protected = [], 0
    for task in waiting:
        if isinstance(task.get("job_id"), int) and not _pending_submission(task):
            automatic.append(task)
        elif task.get("job_id") not in reserved:
            protected += 1
    keep = max(0, slots - protected)
    invalid = reserved.union(int(k) for k in grab.get("suppressed_jobs", {}) if k.isdigit())
    excluded = invalid.union(t.get("job_id") for t in tasks if t.get("status") not in GRAB_TERMINAL)
    if not automatic and not keep:
        return None, ()
    if plan is None:
        plan = _queue_plan_in_conn(conn, pid, grab=grab, targets=targets, context=context, board_jobs=board_jobs,
                                   now=now, include_blocked=True)

    def ready(job):
        return _select_next_colab_tier(job["targets"], grab, now)[0] is not None

    return allocate(_ordered_intents(automatic, plan), plan, excluded, invalid, ready, max_c=max_c, occupied=occupied, keep=keep,
                    can_replace=can_replace, due=_retry_due(grab, occupied, now), now=now)


@dataclass
class _NewPlan:
    """派发与倒计时共享同一份只读决策，只有节拍会执行状态变更。"""

    next_check: float | None
    skip: bool = False
    first_only: bool = False
    pause: list[dict[str, Any]] = field(default_factory=list)
    choices: list[dict[str, Any]] = field(default_factory=list)
    choice: tuple[dict[str, Any], int, dict[str, Any], float | None, float] | None = None


def _ready_intents(waiting, plan):
    paused = {j["job_id"] for j in plan if j.get("pause_reason")}
    return [t for t in waiting if not _pending_submission(t) and t.get("job_id") not in paused]


def _plan_new(
    conn: sqlite3.Connection, pid: str, grab: Mapping[str, Any], targets: list[dict[str, Any]], now: float,
    *, prov_online: bool, occupied: int | None, max_c: int,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    context: _QueueRound | None = None,
    preview_enqueue: bool = False,
) -> _NewPlan:
    nxt = grab.get("next_check_at")
    waiting = _waiting_intents(grab, now)
    if not waiting and not preview_enqueue:
        return _NewPlan(None, skip=True)
    if (occupied is None or not prov_online or grab.get("lease_frozen") or account_blocked(grab)
            or any(t.get("status") == "needs_reconcile" for t in grab["tasks"])):
        return _NewPlan(None, skip=True)
    blocked_until = grab.get("rate_limit_until") or 0
    if occupied >= max_c:
        return _NewPlan(_pending_probe(grab, occupied, now), skip=True)
    if blocked_until > now:
        floor = _schedule_colab_next_check(dict(grab), targets, now, immediate_if_ready=True)
        return _NewPlan(floor or blocked_until, skip=True)
    due = _retry_due(grab, occupied, now)
    if board_jobs is None:
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
    plan = _queue_plan_in_conn(conn, pid, grab=grab, board_jobs=board_jobs, now=now, include_blocked=True, targets=targets, context=context)
    if preview_enqueue:
        # 只读预演同一轮的补位，后续与真实派发共用档位、预算和重试判定。
        candidate, changes = _plan_enqueue(conn, pid, grab, targets, now, occupied, max_c, board_jobs, context, plan=plan)
        if changes:
            edits = {c.task["id"]: c for c in changes}
            waiting = [dict(t, parked=edit.parked) if edit else t for t in waiting
                       if not (edit := edits.get(t["id"])) or not edit.cancel]
        if candidate:
            waiting.append({"job_id": candidate["job_id"]})
    waiting = _ready_intents(waiting, plan)
    if not waiting:
        # 仅剩在途申请且池有空位，巡检到点后不重复唤醒。
        inflight = any(t.get("status") == "submitting" for t in grab["tasks"])
        return _NewPlan(nxt if inflight else None, skip=True)
    if not due:
        # 只放行首枪，不能借新意图提前重试排在前面的旧任务。
        waiting = [t for t in waiting if not _try_count(t)]
        if not waiting:
            return _NewPlan(nxt, skip=True)
    by_id = {j["job_id"]: j for j in plan}
    decision = _NewPlan(nxt, first_only=not due)
    cool_untils: list[float] = []
    for cand in _ordered_intents(waiting, plan):
        if (cand.get("next_retry_at") or 0) > now:
            cool_untils.append(cand["next_retry_at"])
            continue
        jid = cand.get("job_id")
        job = by_id.get(jid)
        if isinstance(jid, int) and job is None:
            continue
        if job and not job["eligible"]:
            continue
        # 队列移动或池配置变化后，以当前交集为准，不能信任旧意图的快照。
        choices = job["targets"] if job else [t for t in task_targets(cand, targets) if t in targets]
        if not choices:
            continue
        resume_after = _mapping_or_empty(cand.get("attempt")).get("resume_after")
        tier, chosen, why = _select_next_colab_tier(choices, grab, now, resume_after=resume_after)
        if chosen is None or tier is None:
            if why == "all_ineligible":
                decision.pause.append(cand)
            elif (until := _parse_cooling_until(why)) is not None:
                cool_untils.append(until)
            continue
        if cand.get("parked"):
            continue
        # 队列计划已批量核算准入，最终只为选中的档位复核预留。
        def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
        _, max_cu = _effective_job_limits(job["hints"] if job else {}, default_timeout_min=def_tm, default_max_cu=def_cu)
        ok, reserved, _ = _reserve_cu_check_in_conn(
            conn, pid, max_cu, now, grab=grab, budget=context.budget if context else None,
            submitted_by=(job or cand).get("submitted_by") or colab_pool_owner(pid) or "",
        )
        if ok:
            decision.choices = choices
            decision.choice = cand, tier, chosen, max_cu, reserved
            decision.next_check = now
            return decision
    if cool_untils:
        if not due and nxt is not None:
            cool_untils.append(nxt)
        decision.next_check = min(cool_untils)
    return decision


def _new_occupancy(conn, pid, grab, now, pstat=None):
    """无法确认全部端点时暂停申请，已有热卡另按原租约复核。"""
    if pstat is None:
        from .. import agent as AG
        pstat = AG.provider_status(pid, t=now)
    if session_changes_blocked(pstat, grab, pid):
        return None
    return _occupied_pool_slots_in_conn(conn, pid, grab, now)


def _has_grab_demand(conn, pid, grab, waiting, now):
    """旧意图可能还在退避。没有未暂停的需求时不显示重试或探测倒计时。"""
    pauses = project_pauses(now)
    if any(not pauses.reason(pid, task.get("project")) for task in waiting):
        return True
    blocked = {t.get("job_id") for t in grab["tasks"] if t.get("status") in ("paused", "tripped")}
    queued = conn.execute("SELECT job_id, project FROM colab_jobs WHERE pool_id=? AND status='queued'", (pid,))
    return any(jid not in blocked and not pauses.reason(pid, project) for jid, project in queued)


def _visible_next_check(conn: sqlite3.Connection | None, pid: str, grab: Mapping[str, Any],
                        targets: list[dict[str, Any]], now: float, configured: int, online: bool, *, pstat=None) -> float | None:
    if not online or grab.get("lease_frozen") or account_blocked(grab):
        return None
    waiting = _waiting_intents(grab, now)
    if conn is None:
        return grab.get("next_check_at") if waiting else None
    if not _has_grab_demand(conn, pid, grab, waiting, now):
        return None
    occupied = _new_occupancy(conn, pid, grab, now, pstat)
    if occupied is None or occupied >= configured:
        return None
    plan = _plan_new(conn, pid, grab, targets, now, prov_online=online, board_jobs=None, preview_enqueue=True,
                     occupied=occupied,
                     max_c=effective_cap(configured, grab, new_at=now))
    if plan.choice is None and plan.next_check is not None and plan.next_check <= now:
        return None
    if plan.next_check and waiting and all(t.get("expires_at") and t["expires_at"] <= plan.next_check for t in waiting):
        return None
    return plan.next_check


def next_colab_grab_due_at(now: float | None = None) -> float | None:
    """只读计算全部 Colab 池自动抢卡最早需要唤醒的绝对时间戳（复用 _visible_next_check，零写锁零空转）。"""
    cur = util.now() if now is None else float(now)
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        rows = conn.execute(f"{_POOL_SELECT} ORDER BY pool_id ASC").fetchall()
        if not rows:
            return None
        from .. import agent as AG
        due_list: list[float] = []
        for row in rows:
            pid = str(row[0])
            _, grab = _pool_grab(row)
            due_list.extend(dispatch_queue.cancel_deadlines(grab, cur))
            pstat = AG.provider_status(pid, t=cur)
            if not (pstat["online"] and pstat["reconciled"]):
                continue
            if grab.get("lease_frozen") or supply_blocked(pid, cur):
                continue
            if dispatch_queue.pending(grab, slot_items(grab)) or any(_stale_retries(grab, cur)):
                due_list.append(cur)
            targets = _pool_effective_targets(row, grab)
            due_list.extend(max(cur, float(t["expires_at"])) for t in _waiting_intents_with_expiry(grab))
            nxt = _visible_next_check(conn, pid, grab, targets, cur, int(row[3]), True, pstat=pstat)
            if nxt is not None:
                due_list.append(float(nxt))
        return min(due_list) if due_list else None


def _tick_pool_dispatch_new_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    max_c: int,
    targets: list[dict[str, Any]],
    grab: dict[str, Any],
    *,
    pstat: Mapping[str, Any],
    prov_online: bool,
    occupied: int | None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None,
    now: float,
    pool_res: dict[str, Any],
    context: _QueueRound | None = None,
) -> bool:
    """单池抢卡节拍后半段：按当前公平排位派发，落库 submitting + op_id 并事务化登记 `new`（P1-08/P1-N07）。"""
    ts = round(now)
    decision = _plan_new(conn, pid, grab, targets, now, prov_online=prov_online, occupied=occupied,
                         max_c=max_c, board_jobs=board_jobs, context=context)
    prev = grab.get("next_check_at")
    if decision.skip:
        waiting = _waiting_intents(grab, now)
        if not waiting and not any(t.get("status") == "submitting" for t in grab["tasks"]):
            grab["next_check_at"] = None
        elif not grab.get("lease_frozen") and waiting:
            _schedule_colab_next_check(grab, targets, now)
        return prev != grab.get("next_check_at")
    for cand in decision.pause:
        cand.update(status="paused", last_reason="ineligible_400", updated_at=ts, rev=cand["rev"] + 1,
                    last_note="全部配置档位均无订阅资格（400），已自动暂停")
    if not decision.choice:
        # 首枪的解冷时刻只用于显示，不能提前唤醒其他任务的随机重试。
        if not _waiting_intents(grab, now):
            grab["next_check_at"] = None
        elif not decision.first_only:
            grab["next_check_at"] = decision.next_check
        return bool(decision.pause or prev != grab.get("next_check_at"))
    cand, tier_i, chosen, eff_max_cu, res_cu = decision.choice
    op_id = f"new-{secrets.token_hex(6)}"
    sname = _new_managed_session_name(owner)
    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
    cand["targets"] = decision.choices
    cand["status"] = "submitting"
    cand["next_retry_at"] = None
    cand["try_count"] = int(cand.get("try_count") or 0) + 1
    # 发起全新尝试前清理旧尝试遗留的取消/收编标记，防止永久拦截新派单
    cand.pop("cancel_requested", None)
    cand.pop("cancel_op_id", None)
    cand.pop("absorbed_by_session", None)
    cand["matched_target"] = {"accel": chosen["accel"], "high_mem": bool(chosen["high_mem"]), "tier": tier_i}
    init_prov_base = _provider_sample_baseline(pid, grab)
    cand["attempt"] = {
        "op_id": op_id,
        "session_name": sname,
        "tier": tier_i,
        "accel": chosen["accel"],
        "high_mem": bool(chosen["high_mem"]),
        "submit_sent": True,
        "submit_at": round(float(now), 6),
        "refused": False,
        "control_gen": grab["control_gen"],
        "stage": "submitting",
        **({"max_cu": eff_max_cu} if eff_max_cu is not None else {}),
        **({"reserved_cu": res_cu} if res_cu > 0.0 else {}),
    }
    baseline = anonymous_baseline(pstat, grab["warm_cards"])
    if baseline is not None:
        cand["attempt"]["baseline_endpoints"] = baseline
        if baseline:
            cand["attempt"]["baseline_at"] = pstat.get("last_reconciled_at")
    if occupied == grab.get("detected_cap"):
        cand["attempt"]["probe_from"] = occupied
        cand["attempt"]["probe_due"] = grab["next_probe_at"]
        # 超时、丢回执和未知异常也只能消耗一次试探机会。
        grab["next_probe_at"] = now + _probe_delay(occupied)
    if _has_provider_baseline(init_prov_base):
        cand["attempt"]["prov_base"] = init_prov_base
    cand["last_note"] = f"正在申请 {chosen['accel']}{' 高内存' if chosen['high_mem'] else ''}"
    cand["updated_at"] = ts
    cand["rev"] = int(cand.get("rev") or 0) + 1
    grab["last_check"] = {"t": ts, "dispatched": op_id, "tier": tier_i, "accel": chosen["accel"]}
    grab["next_check_at"] = next_colab_check_at(now, grab["settings"])
    if any(backoff_stage(t) for t in grab["tasks"]):
        _schedule_colab_next_check(grab, targets, now)
    _queue_outbox_in_tx(
        grab,
        "new",
        {
            "pool_id": pid,
            "task_id": cand["id"],
            "session_name": sname,
            "accel": chosen["accel"],
            "high_mem": bool(chosen["high_mem"]),
            "tier": tier_i,
        },
        op_id,
        now,
    )
    pool_res["dispatched"].append({"op_id": op_id, "task_id": cand["id"], "session_name": sname, "accel": chosen["accel"]})
    return True


def _web_guide(conn, pid, ps, grab, targets, limit, now, online, reconciled, frozen, manual):
    def can_apply():
        if conn is None or (isinstance(ps.get("balance"), (float, int)) and ps["balance"] <= 0):
            return False
        occupied = _occupied_pool_slots_in_conn(conn, pid, grab, now, include_inflight_grabs=False)
        if grab.get("detected_cap") == 0 or occupied >= effective_cap(limit, grab):
            return False
        return _reserve_cu_check_in_conn(conn, pid, None, now, grab=grab, ps=ps)[0]

    return grab_web_guide_state(grab, targets, now, provider_online=online, reconciled=reconciled,
                                provider_frozen=frozen, manual=manual, can_apply=can_apply)


def colab_grab_tick(
    pool_id: str | None = None,
    *,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """队列驱动透明自动抢卡主节拍（唯一实现，#1170）：
    严守主备租约（LS.primary + FG.apply_lease_owner_guard + 切主全链路冻结），事务前预取外部依赖，事务化刷出指令与补偿。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby", "pools": {}}
    ensure_migrated()
    owner_node = LS.ident()

    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"ok": True, "pools": {}}
        pids = [canonical_pool_id(pool_id)] if pool_id else [
            str(r[0]) for r in conn.execute("SELECT pool_id FROM colab_pools ORDER BY pool_id ASC").fetchall()
        ]

    from .. import agent as AG
    results: dict[str, Any] = {}
    for pid in pids:
        now = util.now() if t is None else float(t)
        pstat = AG.provider_status(pid, t=now)
        prov_online = bool(pstat["online"] and pstat["reconciled"])
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
        history = packing_history(pid, now)
        events: list[dict[str, Any]] = []
        pending_bindings: list[tuple[str, str | None, int | None, str | None, str | None]] = []
        pending_finish_recs: list[tuple[str, str | None, dict[str, Any]]] = []
        pending_lease_starts: list[dict[str, Any]] = []
        pending_lease_resets: list[dict[str, Any]] = []
        pool_res: dict[str, Any] = {"provider_online": prov_online, "dispatched": []}

        with DB.colab_write_tx("推进 Colab 池自动抢卡状态机") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is None:
                continue
            owner, idle_s = str(row[1]), int(row[8])
            pstate, grab = _pool_grab(row)
            max_c = effective_cap(int(row[3]), grab, new_at=now)
            targets = _pool_effective_targets(row, grab)
            changed = False

            prev_lo = grab.get("lease_owner")
            sw, affected = _ensure_lease_owner_checked_in_tx(
                grab, owner_node, now, pid=pid, owner=owner, events=events,
            )
            if sw:
                changed = True
                pool_res["lease_switched"] = max(len(affected), 1)
            elif grab.get("lease_owner") != prev_lo:
                changed = True

            context = _QueueRound()
            c1, occupied = _tick_pool_timeouts_and_absorb_in_tx(
                conn, pid, owner, max_c, idle_s, targets, grab, pstat, now,
                board_jobs=board_jobs, events=events, pool_res=pool_res, context=context,
                pending_bindings=pending_bindings, pending_finish_recs=pending_finish_recs,
                pending_lease_starts=pending_lease_starts, pending_lease_resets=pending_lease_resets, history=history,
            )
            c2 = _tick_pool_dispatch_new_in_tx(
                conn, pid, owner, max_c, targets, grab,
                pstat=pstat, prov_online=prov_online, occupied=occupied,
                board_jobs=board_jobs, now=now, pool_res=pool_res, context=context,
            )
            if changed or c1 or c2:
                _save_grab_in_tx(conn, pid, pstate, grab, now)

        _retry_unstarted_launches(pid, grab, t)
        if pending_bindings:
            from .. import ephemeral as EP
            for b_hid, b_iid, b_jid, b_aid, b_jn in pending_bindings:
                EP.sync_pool_attempt_binding(b_hid, b_iid, job_id=b_jid, attempt_id=b_aid, materialized_job=b_jn)
        if pending_finish_recs:
            for f_hid, f_iid, f_rec in pending_finish_recs:
                _reconcile_ephemeral_terminal_jobs(pid, f_hid, f_iid, f_rec, now)
        from . import leases, sharing
        started = dispatch_queue.drain(
            pid, pending_lease_resets, pending_lease_starts, clock=util.now if t is None else lambda: now,
            flush=flush_pool_side_effects, reset=leases.dispatch_pool_lease_reset,
            start=_dispatch_reserved_pool_lease_start, sharing=sharing, status=pstat,
        )
        if started:
            pool_res["warm_lease_starts"] = started
        if events:
            log_events(events, now)
        budget_res = check_cu_budgets(pid, t=now)
        if budget_res.get("stopped"):
            pool_res["budget_stopped"] = budget_res["stopped"]
        results[pid] = pool_res
    return {"ok": True, "pools": results}


def _extract_usage_sampled_at(body: Mapping[str, Any], raw_usage: Mapping[str, Any]) -> float | None:
    """提取 usage 样本不可变原始采样时间（优先 usage.updated，其次 sampled_at / usage_sampled_at / observed_at / provider_observed_at）。"""
    for raw in (
        raw_usage.get("updated"),
        body.get("sampled_at"),
        body.get("usage_sampled_at"),
        body.get("observed_at"),
        body.get("provider_observed_at"),
    ):
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            val = float(raw)
            if math.isfinite(val) and val > 0.0:
                return round(val, 3)
    return None


def _save_heartbeat_metrics(
    pid: str,
    owner: str,
    now: float,
    body: Mapping[str, Any],
) -> tuple[bool | None, bool | None]:
    usage_saved: bool | None = None
    drive_saved: bool | None = None
    raw_usage = body.get("usage")
    has_drive_sum = isinstance(body.get("drive_summary"), Mapping)
    has_drive = isinstance(body.get("drive"), Mapping)
    if has_drive or (isinstance(raw_usage, Mapping) and raw_usage):
        raw_usage = raw_usage if isinstance(raw_usage, Mapping) else {}
        usage_patch = dict(raw_usage)
        sampled_at = _extract_usage_sampled_at(body, raw_usage)
        if raw_usage and sampled_at is not None:
            usage_patch["updated"] = sampled_at
        if isinstance(body.get("drive"), Mapping):
            usage_patch["drive"] = dict(body["drive"])
        if has_drive_sum:
            usage_patch["drive_summary"] = dict(body["drive_summary"])
        try:
            budgets.save_colab(owner, usage_patch, t=now)
            usage_saved = True if raw_usage else None
            if has_drive_sum or has_drive:
                drive_saved = True
        except Exception as exc:  # noqa: BLE001 — 守护保留缓存，下轮重发
            dispatch_queue.failed(pid, "metrics", exc)
            usage_saved = False if raw_usage else None
            if has_drive_sum or has_drive:
                drive_saved = False
    elif has_drive_sum:
        try:
            save_drive_summary(pid, body["drive_summary"], who=owner, t=now)
            drive_saved = True
        except Exception as exc:  # noqa: BLE001
            dispatch_queue.failed(pid, "drive", exc)
            drive_saved = False
    return usage_saved, drive_saved


def _consume_guard_events(grab, body, events, pid):
    accepted = []
    seen = grab["guard_event_ids"]
    changed = False
    raw = body.get("guard_events")
    for event in (raw[:16] if isinstance(raw, list) else []):
        if not isinstance(event, Mapping) or event.get("kind") not in ("autonomous_stop", "runtime_limit"):
            continue
        oid = event.get("event_id")
        if not isinstance(oid, str) or not oid or len(oid) > 80:
            continue
        accepted.append(oid)
        if oid in seen:
            continue
        seen.append(oid)
        changed = True
        status = "已复核消失" if event.get("confirmed") is True else "等待复核"
        message = "供给端持续失联，已请求本代计算止损并保护结果" if event["kind"] == "runtime_limit" else f"供给端失联期间自主停卡，{status}"
        events.append({"kind": "grab", "host": pid, "msg": message})
    grab["guard_event_ids"] = seen[-128:]
    return accepted, changed


def _repeat_heartbeat_reply(pid: str, owner: str, now: float, hb_rec: Mapping[str, Any]) -> dict[str, Any]:
    pool_dup = get_pool(pid, default_if_missing=True)
    return {
        "ok": True,
        "pool_id": pid,
        "server_t": round(now, 3),
        "usage_saved": None,
        "drive_saved": None,
        "sync_exchange_ok": False,
        "duplicate_sample": bool(hb_rec.get("duplicate_sample")),
        "stale_sample": bool(hb_rec.get("stale_sample")),
        "reconciled": [],
        "reconcile_accepted": False,
        "confirmed_gone": {},
        **({"provider_epoch": hb_rec["provider_epoch"]} if "provider_epoch" in hb_rec else {}),
        "tick": None,
        "pool_members": list(pool_dup["members"]) if pool_dup else [owner],
        "idle_release_s": int(pool_dup["idle_release_s"]) if pool_dup else DEFAULT_IDLE_RELEASE_S,
    }


def _guard_bindings(pid, grab, sessions):
    """收编端点只供识别。物理看门狗身份还须有 Agent 上线证明。"""
    bindings, adopted = [], {}
    cards = grab["warm_cards"]
    live = session_index(sessions, cards)
    if live is None:
        return bindings, adopted
    for name, card in cards.items():
        if not valid_endpoint(card.get("endpoint")) or not is_pool_owned_session(name, grab, pool_id=pid):
            continue
        if adopted_binding(name, card):
            adopted[name] = dict(endpoint=card["endpoint"], adopted=True, attach_by=card.get("attach_by", "name"))
        if (live.get(name, {}).get("endpoint") == card["endpoint"] and card.get("guard_version") == 1
                and card.get("agent_launched") and card.get("vm_launch_op_id") and card.get("instance_id")):
            bindings.append(dict(session_name=name, **{k: card.get(k) for k in (
                "endpoint", "origin_op_id", "host_id", "instance_id", "vm_launch_op_id", "guard_version")}))
    return bindings, adopted


def _reconcile_changed(result):
    return result.get("changed") or result.get("action") not in ("kept_reconcile", "ignored_stale_reconcile")


def _reschedule_after_reconcile(
    grab: dict[str, Any], row: tuple[Any, ...], reconciled: Sequence[Mapping[str, Any]], now: float,
) -> None:
    """心跳和只读回执共用排期。旧版 503 沿用档位冷却，连续断连按池周期重试。"""
    restored = [r for r in reconciled if r.get("action") == "reset_waiting"]
    if not restored:
        return
    cooled = {r["task_id"] for r in restored if r.get("tier_cooled")}
    next_check = next_colab_check_at(now, grab["settings"])
    immediate = False
    for task in grab["tasks"]:
        if task["id"] not in cooled:
            continue
        if task.get("last_reason") == "unavailable":
            immediate = True
            continue
        att = task["attempt"]
        key = colab_tier_key(att)
        att["resume_after"] = key
        grab["tier_cool"][key] = next_check
        task["next_retry_at"] = next_check
        task["last_note"] = task.get("target_block_reason") or "已确认未开卡，按巡检间隔重试"
    _schedule_colab_next_check(grab, _pool_effective_targets(row, grab), now, force_recalc=True, immediate_if_ready=immediate)


def _resolved_create_ids(grab, pending):
    """只确认看板已有结论的原申请，不能把未收回执、切主缺记录当作结案。"""
    tasks = {(t.get("attempt") or {}).get("op_id"): t for t in grab["tasks"]}
    created = {card.get("origin_op_id") for card in grab["warm_cards"].values()}
    resolved = []
    for oid in pending:
        if not isinstance(oid, str) or not oid:
            continue
        task = tasks.get(oid)
        if task and (task["status"] in GRAB_TERMINAL or task["attempt"].get("refused")):
            resolved.append(oid)
        elif oid in created:
            resolved.append(oid)
        elif not task and grab["processed_ops"].get(oid, {}).get("resolved"):
            resolved.append(oid)
    return resolved


def _save_reconciled_sample_in_tx(
    conn, pid, pstate, grab, now, *, changed, has_sample_identity, provider_id,
    provider_epoch, snapshot_seq, sample_key, sample_seq, boot_id, observed_at, persist=False,
):
    """心跳和列表回执完成对账后，有变更才落盘，否则只更新内存水位。"""
    if changed or persist or (has_sample_identity and provider_epoch > grab["provider_epoch"]):
        if has_sample_identity:
            _advance_sample_watermark_in_tx(
                grab, pid=pid, provider_epoch=provider_epoch, snapshot_seq=snapshot_seq, sample_key=sample_key, sample_seq=sample_seq,
                provider_id=provider_id, boot_id=boot_id, observed_at=observed_at, has_sample_identity=True,
            )
        if changed:
            _save_grab_in_tx(conn, pid, pstate, grab, now)
        else:
            # 在途操作基线与去重回执必须持久化，但不改变队列和配置版本。
            _write_provider_state_in_tx(conn, pid, dict(pstate, grab=grab))
    elif has_sample_identity:
        _update_mem_watermark(pid, provider_epoch=provider_epoch, snapshot_seq=snapshot_seq, observed_at=observed_at, sample_seq=sample_seq,
                              provider_id=provider_id, boot_id=boot_id)


def _merge_inflight_baselines(grab, inflight, heartbeat):
    """已核对的采样仍有在途申请，后续须用更新的列表证明申请落空。"""
    if not inflight:
        return False
    baseline = _norm_provider_baseline(heartbeat)
    changed = False
    for task in grab["tasks"]:
        attempt = task.get("attempt")
        if not isinstance(attempt, dict) or attempt.get("op_id") not in inflight:
            continue
        merged = _merge_provider_baseline(attempt.get("prov_base"), baseline)
        if _has_provider_baseline(merged) and merged != attempt.get("prov_base"):
            attempt["prov_base"] = merged
            changed = True
    return changed


def _issue_recovery(pid, request, now):
    from .. import ephemeral
    from .provider import _resolve_board_url_for_ephemeral
    return dict(board_url=_resolve_board_url_for_ephemeral(), recovery_token=ephemeral.issue_recovery(pid, request, now))


def handle_provider_heartbeat(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    provider_id: str,
    t: float | None = None,
    rng: random.Random | None = None,
    wakeup: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """接收供给侧心跳：更新 Provider 状态、显式回报 usage_saved/drive_saved、按单调 snapshot_seq 唯一消费且稳定心跳零写库（P0-N01/P2-01/P2-07）。"""
    LS.need("接收 Colab 供给侧心跳")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)

    from .. import agent as AG
    hb_rec = AG.provider_record_heartbeat(pid, body, provider_id=provider_id, t=now)

    # 重复或迟到采样立即幂等返回，绝不进入热卡同步、对账或覆盖任何在途状态
    if hb_rec.get("duplicate_sample") or hb_rec.get("stale_sample"):
        return _repeat_heartbeat_reply(pid, owner, now, hb_rec)

    from . import drive_plan
    usage_saved, drive_saved = _save_heartbeat_metrics(pid, owner, now, body)

    assignments: list[dict[str, Any]] = []
    deferred: set[str] = set()
    acknowledged: list[int] = []
    recovery_exchange = recovery.Exchange(body, issue=_issue_recovery, eligible=recovery_allowed, index=session_index,
                                          statuses=LIVE_SESSION_STATUSES, inspect=inspect_recovery_cancel, environment=cancel_environment)
    exchange_changed = None
    accepted: list[str] = []
    reconciled_results: list[dict[str, Any]] = []
    resolved_creates: list[str] = []
    confirmed_gone = {}
    legacy_missing = False
    sessions_ok = bool(hb_rec.get("sessions_ok", True))
    sessions_ambiguous = bool(hb_rec.get("sessions_ambiguous", False))
    hb_inflight = frozenset(str(x) for x in (hb_rec.get("inflight_ops") or []) if x)
    if hb_rec.get("reconciled") and sessions_ok and hb_rec.get("has_sample_identity"):
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
        events: list[dict[str, Any]] = []
        with DB.colab_write_tx("同步 Colab 供给侧会话与对账") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                pstate, grab = _pool_grab(row)
                hb_snap_seq = int(hb_rec.get("snapshot_seq") or 0) or None
                hb_skey = str(hb_rec.get("sample_key") or "") or None
                hb_sseq = int(hb_rec.get("sample_seq") or 0) or None
                hb_boot = str(hb_rec.get("boot_id") or "") or None
                hb_obs = hb_rec.get("observed_at")
                hb_has_id = bool(hb_rec.get("has_sample_identity"))
                fresh, _ = _sample_order(grab, pid, hb_skey, hb_sseq, provider_id, hb_boot, hb_obs, hb_has_id,
                                         provider_epoch=hb_rec["provider_epoch"], snapshot_seq=hb_snap_seq)
            if row is not None and fresh:
                # 心跳处理前先执行统一切主检测，彻底堵死新主首次心跳先于 tick 完成对账放行
                sw_hb, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=str(row[1]), events=events)
                _, sync_changed, _gone = _sync_warm_cards_from_sessions(
                    grab, hb_rec.get("sessions") or [], now,
                    pid=pid,
                    sessions_ok=sessions_ok,
                    sessions_ambiguous=sessions_ambiguous,
                    provider_epoch=hb_rec["provider_epoch"], snapshot_seq=hb_snap_seq,
                    sample_key=hb_skey,
                    sample_seq=hb_sseq,
                    provider_id=str(provider_id),
                    boot_id=hb_boot,
                    observed_at=hb_obs,
                    has_sample_identity=hb_has_id,
                    from_reconciled=bool(hb_rec.get("reconciled", True)),
                    defer_watermark=True, conn=conn, orphan_context=(hb_inflight, events),
                )
                accepted, rec_changed = _consume_guard_events(grab, body, events, pid)
                from . import sync
                exchange_changed = sync.exchange(conn, pid, grab, hb_rec, body, now, assignments, events, deferred=deferred, acknowledged=acknowledged)
                rec_changed |= sync.cancel_exchange_result(exchange_changed, conn, pid, grab, now, events, hb_rec)
                rec_changed |= recovery_exchange.apply(conn, pid, grab, hb_rec, now, events)
                baseline_changed = _merge_inflight_baselines(grab, hb_inflight, hb_rec)
                for gt in grab["tasks"]:
                    if gt.get("status") == "needs_reconcile":
                        r_out = _reconcile_task_with_sessions_in_tx(
                            conn, pid, str(row[1]), gt, grab, hb_rec.get("sessions") or [], now,
                            sessions_ok=sessions_ok,
                            sessions_ambiguous=sessions_ambiguous,
                            inflight_ops=hb_inflight, provider_epoch=hb_rec["provider_epoch"],
                            sample_key=hb_skey,
                            sample_seq=hb_sseq,
                            provider_id=str(provider_id),
                            boot_id=hb_boot,
                            observed_at=hb_obs,
                            has_sample_identity=hb_has_id,
                            from_reconciled=bool(hb_rec.get("reconciled", True)),
                            board_jobs=board_jobs,
                            events=events,
                        )
                        reconciled_results.append(r_out)
                        if _reconcile_changed(r_out):
                            rec_changed = True
                pending = body.get("pending_create_ids")
                if isinstance(pending, list) and pending:
                    resolved_creates = _resolved_create_ids(grab, pending)
                confirmed_gone, missing_changed = confirm_missing_sessions(grab, hb_rec, body.get("missing_sessions"))
                rec_changed |= missing_changed
                # 旧宿主机会把接受快照当成清理许可。疑似缺失时暂缓该许可。
                legacy_missing = hb_rec.get("guard_version") == 1 and "missing_sessions" not in body and (
                    any(card.get("missing_count") for card in grab["warm_cards"].values())
                    or any(card.get("state") == "releasing" for card in _gone))
                _reschedule_after_reconcile(grab, row, reconciled_results, now)
                _save_reconciled_sample_in_tx(
                    conn, pid, pstate, grab, now, changed=sw_hb or sync_changed or rec_changed, persist=baseline_changed,
                    has_sample_identity=hb_has_id, provider_id=str(provider_id), provider_epoch=hb_rec["provider_epoch"], snapshot_seq=hb_snap_seq,
                    sample_key=hb_skey, sample_seq=hb_sseq, boot_id=hb_boot, observed_at=hb_obs,
                )
        if row is not None and not fresh:
            return _repeat_heartbeat_reply(pid, owner, now, dict(hb_rec, stale_sample=True))
        if events:
            log_events(events, now)

    pool = get_pool(pid, default_if_missing=True)
    bindings, adopted = [], {}
    if (pool and sessions_ok and hb_rec.get("has_sample_identity") and isinstance(body.get("sessions"), list)
            and len(hb_rec["sessions"]) == len(body["sessions"])):
        bindings, adopted = _guard_bindings(pid, _norm_colab_grab(pool["provider_state"].get("grab")), hb_rec["sessions"])
    if wakeup is not None:
        wakeup(pid)
    else:
        FG.notify_grab_wake()
    return {
        "ok": True,
        "pool_id": pid,
        "server_t": round(now, 3),
        "usage_saved": usage_saved,
        "drive_saved": drive_saved,
        "reconciled": reconciled_results,
        "provider_epoch": hb_rec["provider_epoch"],
        "resolved_create_ids": resolved_creates,
        "reconcile_accepted": bool(hb_rec.get("reconciled")) and not legacy_missing,
        "confirmed_gone": confirmed_gone,
        **recovery_exchange.reply(),
        "guard_bindings": bindings, "web_bindings": adopted,
        "accepted_guard_event_ids": accepted, "sync_assignments": assignments,
        "sync_ack_indices": acknowledged, "sync_exchange_ok": exchange_changed is not None, "sync_deferred": sorted(deferred),
        **public_assignment(pool, hb_rec),
        "tick": None, "provider_online": bool(hb_rec.get("reconciled")),
        "pool_members": list(pool["members"]) if pool else [owner],
        **({"drive_targets": drive_plan.scan_targets(pid, body.get("owner_folder_id"))}
           if body.get("want_drive_targets") is True and hb_rec.get("drive_share_ready") else {}),
        "idle_release_s": int(pool["idle_release_s"]) if pool else DEFAULT_IDLE_RELEASE_S,
    }


def _remove_warm_card(conn, grab, name, now):
    from .sync import record_lost
    card = grab.get("warm_cards", {}).pop(name, None)
    record_lost(conn, card, now)
    return card


def _reclaimed_but_live(pid, card, now):
    """旧守护可能只丢了本地名称，当前列表仍见原端点时保留租约等待复核。"""
    from .. import agent as AG

    endpoint = card.get("endpoint")
    if not valid_endpoint(endpoint):
        return False
    pstat = AG.provider_status(pid, t=now, strict_read=True)
    return any(s.get("endpoint") == endpoint for s in pstat.get("sessions") or ())


def _record_probe_error(card, detail, now, *, count=True):
    if count:
        card["probe_error_count"] = int(card.get("probe_error_count") or 0) + 1
    card["last_probe_error"] = detail or "probe_error"
    card["last_probe_error_at"] = round(now, 3)


def _launch_ack_card(grab, op_id, body):
    name = str(body.get("session_name") or "").strip()
    card = grab["warm_cards"].get(name)
    if (card and op_id and card.get("launch_op_id") == op_id and body.get("instance_id")
            and body["instance_id"] == card.get("instance_id")
            and all(not body.get(k) or body[k] == card.get(k) for k in ("endpoint", "host_id"))):
        return card
    return None


def _launch_evidence(body):
    if body.get("ok"):
        return "alive"
    kind = body.get("error_kind")
    if kind == "probe_error" and body.get("retryable") is True and launch_action(body) != "probe_retry":
        return "before_exec"
    return kind if kind in ("lost", "reclaimed", "probe_error") else "launch_failed"


def _launch_error_detail(body, code, out):
    detail = str(body.get("error") or body.get("detail") or "").strip()
    if code == "reclaimed":
        # 同端点仍在，不能把回收缓存当作消失证明。
        out["status"] = "probe_error"
        return dict(body, error_kind="probe_error", retryable=False), "probe_error"
    kind = "probe_error" if code == "before_exec" else code
    if not detail:
        return body, kind
    return body, CC.failure_summary(detail, "" if code == "launch_failed" else kind)


def _record_launch_failure(card, body, code, detail, now, action):
    fields = CC.probe_fields(body)
    if "launch_probe_first_error_at" not in card:
        card.update(launch_probe_first_stage=fields["probe_stage"], launch_probe_first_cause=fields["probe_cause"])
    card.setdefault("launch_probe_first_error_at", now)
    card.setdefault("launch_probe_first_error_code", code)
    if code == "lost":
        card["launch_lost_count"] = card.get("launch_lost_count", 0) + 1
        return
    card.update(fields)
    _record_probe_error(card, detail, now, count=action != "budget_wait")


def _retry_launch(card, body, now, out, proved, action):
    if (not body.get("can_retry_launch") or card["state"] != "launching"
            or card.get("process_started") or card.get("launch_unverified")):
        return False
    if action not in ("budget_wait", "launch_retry"):
        return False
    retry_at = launch_retry_at(body, action, now)
    if retry_at >= (card.get("launch_deadline") or 0):
        return False
    if action == "budget_wait" or proved:
        if card.get("launch_claimed") != card["launch_op_id"]:
            return False
        card["launch_probe_next_at"] = retry_at
        if proved:
            card["launch_probe_pending"] = _launch_proof(card, body)
    else:
        card.pop("launch_claimed", None)
        card.update(launch_retry=body.get("launch_retry", 0) + 1)
        card.pop("launch_probe_seq", None)
    out.update(action=action, retry_at=retry_at)
    return True


def _launch_failure(card, body, code, now, out, proved):
    """启动截止只撤回执行权限。隔离后仍接收原进程的只读证据。"""
    body, detail = _launch_error_detail(body, code, out)
    deadline = card.get("launch_deadline") or 0
    action = launch_action(body, proved=proved, card=card)
    _record_launch_failure(card, body, code, detail, now, action)
    if _retry_launch(card, body, now, out, proved, action):
        return
    if card["state"] == "launching" and now >= deadline:
        freeze_card(card, "launch_failed", "Agent 启动失败，待核对实例和任务", now=now)
    if action == "probe_retry":
        if not card.get("launch_claimed") and card["state"] == "launching":
            return
        delay = launch_probe_delay(card["launch_probe_seq"], body.get("probe_wait_s"))
        if launch_probe_allowed(card, now + delay):
            card["launch_probe_next_at"] = now + delay
            out.update(action=action, retry_at=now + delay)
            return
        card["launch_probe_next_at"] = None
    if card["state"] == "launching":
        freeze_card(card, "launch_failed", "Agent 启动失败，待核对实例和任务", now=now)
    out.update(action="held", error=detail)


def _apply_launch_evidence(conn, pid, grab, card, body, now, out, proved):
    name = card["session_name"]
    hid, iid = card["host_id"], card["instance_id"]
    code, seq = out["launch_probe_code"], out["launch_probe_seq"]
    card.setdefault("launch_retry", out["launch_retry"])
    card.setdefault("launch_probe_since", now)
    card.setdefault("launch_lost_count", 0)
    card.setdefault("probe_error_count", 0)
    card.update(launch_probe_at=now, launch_probe_seq=seq, launch_probe_code=code,
                launch_probe_count=card.get("launch_probe_count", 0) + 1)
    card.pop("launch_probe_next_at", None)
    if code == "alive":
        card["process_started"] = True
        if type(body.get("pid")) is int and body["pid"] > 1:
            card["remote_pid"] = body["pid"]
        out["awaiting_online"] = True
    elif code == "reclaimed" and not card.get("launch_cancel") and not _reclaimed_but_live(pid, card, now):
        _remove_warm_card(conn, grab, name, now)
        grab.get("adopted_sessions", {}).pop(name, None)
        _queue_cleanup_in_tx(grab, hid, iid, now)
        out["action"] = "reclaimed_cleaned"
    else:
        _launch_failure(card, body, code, now, out, proved)


def _launch_receipt(card, body, entry, proved):
    """同一轮可有不同结论。只记这轮已见的有限类别，不保存原始回执。"""
    cached = entry.get("result") or {}
    seq = body.get("launch_probe_seq", card.get("launch_probe_seq", 0))
    retry, code = body.get("launch_retry", 0), _launch_evidence(body)
    if type(retry) is not int or type(seq) is not int or min(seq, retry) < 0:
        return {"ignored": True}, ()
    same = (retry, seq) == (cached.get("launch_retry"), cached.get("launch_probe_seq"))
    seen = entry.get("evidence", []) if same else []
    evidence = "unstarted" if proved else code
    if evidence in seen:
        # 业务已提交但发件箱写失败，沿用原定时间补写，不再次推进轮次。
        if card.get("launch_cancel") and cached.get("action") in ("launch_retry", "budget_wait"):
            return dict(cached, action="held", idempotent_replay=True), ()
        return dict(cached, idempotent_replay=True), ()
    if retry != card.get("launch_retry", retry) or seq < card.get("launch_probe_seq", 0):
        return {"ignored": True}, ()
    if card.get("launch_probe_code") == "lost" and code not in ("alive", "reclaimed", "lost"):
        return {"ignored": True}, ()
    out = dict(launched=False, session_name=card["session_name"], host_id=card["host_id"],
               instance_id=card["instance_id"], launch_retry=retry, launch_probe_seq=seq, launch_probe_code=code)
    return out, [*seen, evidence]


def _retry_unstarted_launches(pid, grab, t):
    """巡检事务外再取临时机锁。锁内重读预约并核对候选证明。"""
    for name, card in grab["warm_cards"].items():
        pending = card.get("launch_probe_pending")
        if (card.get("launch_cancel") and not pending and LS.primary()
                and (not card.get("launch_claimed") or card.get("launch_not_sent"))):
            _retry_cancel(pid, name, card, util.now() if t is None else float(t))
        elif pending and card.get("state") == "reconcile_hold" and LS.primary():
            now = util.now() if t is None else float(t)
            _handle_launch_worker_ack(pid, pending["op_id"], pending, now, pending_name=name)


def _retry_cancel(pid, name, original, now):
    """准备中写入已结束或原轮明确未发送时，重验撤单。"""
    with launch_write_tx("复核未投递的撤单预约", now) as (conn, channels):
        pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
        if not pool:
            return
        state, grab = _pool_grab(pool)
        card = grab["warm_cards"].get(name)
        if not card or card.get("launch_cancel") != original["launch_cancel"]:
            return
        result = cancel_launch_in_tx(conn, pid, grab, card, now, channels, source="queue")
        if result in ("removed", "running_confirmed"):
            _save_grab_in_tx(conn, pid, state, grab, now)


def _launch_proof(card, body):
    """仅保存通过校验的原始身份和证明字段，不存整份回执或执行参数。"""
    keys = ("pool_id", "session_name", "endpoint", "host_id", "instance_id", "op_id", "control_gen",
            "launch_retry", "launch_probe_seq", "error_kind", "ok")
    proof = ("attempt_id", "lease_id", "lease_gen", "no_entry", "no_compute", "no_output")
    saved = dict(launch_deadline=card["launch_deadline"], job_id=card.get("job_id"))
    if launch_action(body) == "budget_wait":
        keys += ("retryable", "probe_stage", "probe_cause", "exec_state")
    else:
        keys += ("guard_missing", "reconciled")
        saved["unstarted"] = {k: body["unstarted"][k] for k in proof}
    return {**saved, **{k: body[k] for k in keys}}


def _cached_launch_result(entry, body):
    cached = entry.get("result") or {}
    if (cached and cached.get("action") not in ("launch_retry", "probe_retry", "budget_wait")
            and all(body.get(k) == cached.get(k) for k in ("session_name", "instance_id"))):
        return dict(cached, idempotent_replay=True)
    return {"ignored": True}


def _launch_result_in_tx(conn, pid, owner, grab, op_id, body, now, events, pending_name):
    from .. import ephemeral as EP
    entry = grab["processed_ops"].get(op_id) or {}
    card = _launch_ack_card(grab, op_id, body)
    proved = bool(card and launch_proved(pid, card, body, now))
    if pending_name:
        candidate = grab["warm_cards"].get(pending_name) or {}
        if candidate.get("launch_probe_pending") != body or not LS.primary():
            return {"ignored": True}
        if card is not candidate or not proved:
            candidate.pop("launch_probe_pending")
            return {"action": "held"}
    if not card or not DB.launch_reserved(card):
        return _cached_launch_result(entry, body)
    # 优先认原实例真实同步，即使此时收到的是失败回执或同一份旧回执。
    rec = load_json(EP._file(card["host_id"]), None)
    if not grab.get("lease_frozen") and _ephemeral_matches_launch_card(rec, card):
        return _commit_launching_card_running_in_tx(conn, pid, owner, card["session_name"], card, grab, op_id, now, rec)
    return _apply_launch_receipt(conn, pid, grab, card, rec, body, entry, now, events, proved)


def _proof_retry(conn, pid, grab, card, rec, body, now, proved):
    if not proved:
        card.pop("launch_probe_prior", None)
    elif body.get("can_retry_launch") and card["state"] == "launching":
        return dict(body, can_retry_launch=bool(unstarted_ready(conn, pid, grab, card, rec, now)))
    return body


def _apply_launch_receipt(conn, pid, grab, card, rec, body, entry, now, events, proved):
    pending = card.get("launch_probe_pending")
    if grab.get("lease_frozen"):
        # 冻结期间只收证明。原实例报活仍须撤销旧证明，不签发下一轮或提交运行。
        if not proved:
            if pending and body.get("ok"):
                card.pop("launch_probe_pending")
                return {"action": "held"}
            return {"ignored": True}
        body = dict(body, can_retry_launch=False)
    if pending and proved and card["state"] == "reconcile_hold" and pending["launch_probe_seq"] == body["launch_probe_seq"]:
        return _resume_launch_proof(conn, pid, grab, card, rec, now, events, body)
    oid = card["launch_op_id"]
    out, evidence = _launch_receipt(card, body, entry, proved)
    if evidence:
        card.pop("launch_probe_pending", None)
        body = _proof_retry(conn, pid, grab, card, rec, body, now, proved)
        unsent = launch_not_sent(pid, card, body, now)
        card.pop("launch_not_sent", None)
        _apply_launch_evidence(conn, pid, grab, card, body, now, out, proved)
        if unsent:
            card["launch_not_sent"] = R.identity(pid, card)
        if proved and out.get("action") == "held":
            _settle_launch_proof(conn, pid, grab, card, rec, now, events, body, out)
        _record_launch_result(grab, oid, out, evidence, now)
    return out


def _record_launch_result(grab, oid, out, evidence, now):
    _record_processed_op(grab, oid, "launch_worker", out, round(now))
    grab["processed_ops"][oid]["evidence"] = evidence


def _settle_launch_proof(conn, pid, grab, card, rec, now, events, body, out):
    cancel = bool(card.get("launch_cancel"))
    settled = settle_unstarted_launch(conn, pid, grab, card, rec, now, events, body, cancel=cancel)
    if settled is None:
        card["launch_probe_pending"] = _launch_proof(card, body)
    elif settled:
        out.update(action="removed" if cancel else "requeued", releasing=card["state"] == "releasing")


def _resume_launch_proof(conn, pid, grab, card, rec, now, events, body):
    """重验不推进探测轮次。即使去重记录已滚出，也只消费原预约上这一份证明。"""
    pending = card.pop("launch_probe_pending")
    if (pending != _launch_proof(card, body) or pending["launch_probe_seq"] != card.get("launch_probe_seq")
            or card.get("launch_probe_code") != _launch_evidence(pending) or not launch_proved(pid, card, pending, now)):
        return {"action": "held"}
    out, evidence = _launch_receipt(card, pending, {}, True)
    out["action"] = "held"
    _settle_launch_proof(conn, pid, grab, card, rec, now, events, pending, out)
    if card.get("launch_probe_pending"):
        return dict(out, idempotent_replay=True)
    if out["action"] in ("requeued", "removed"):
        _record_launch_result(grab, pending["op_id"], out, evidence, now)
    return out


def _handle_launch_worker_ack(pid, op_id, body, now, *, pending_name=None):
    """先提交实际决策，事务外按同一份结果补绑定、清理与销单。"""
    from .. import agent as AG
    from .. import ephemeral as EP

    events = []
    # 与首次同步同序加锁，事务提交后仍在临时机锁内退役预注册，杜绝旧通道补写。
    proving = body.get("unstarted") or launch_action(body) == "budget_wait"
    with EP._locked() if proving else nullcontext():
        out = _commit_launch_ack(pid, op_id, body, now, events, pending_name)
        if proving and out.get("action") in ("requeued", "removed") and not out.get("idempotent_replay"):
            EP.retire_unstarted_unlocked(out["host_id"], out["instance_id"], now)

    if out.get("launched") and out.get("host_id") and out.get("attempt_id"):
        EP.sync_pool_attempt_binding(out["host_id"], out.get("instance_id"), job_id=out.get("job_id"),
                                     attempt_id=out["attempt_id"], materialized_job=out.get("job_name"))
    if (out.get("aborted") or out.get("action") == "reclaimed_cleaned") and out.get("host_id"):
        AG.revoke_token(out["host_id"], instance_id=out.get("instance_id"))
    # 巡检由本轮 dispatch_queue.drain 统一刷出撤单和受管停卡。
    if not pending_name:
        flush_pool_side_effects(pid, t=now)
    if events:
        log_events(events, now)
    return out


def _commit_launch_ack(pid, op_id, body, now, events, pending_name):
    with DB.colab_write_tx("处理 Colab 池热卡启动回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None or body.get("pool_id", pid) != pid:
            return {"ignored": True}
        owner = str(row[1])
        pstate, grab = _pool_grab(row)
        switched, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
        out = _launch_result_in_tx(conn, pid, owner, grab, op_id, body, now, events, pending_name)
        if switched or not (out.get("ignored") or out.get("idempotent_replay")):
            _save_grab_in_tx(conn, pid, pstate, grab, now)
        if grab.get("lease_frozen"):
            return {"launched": False, "frozen_held": True, "session_name": body.get("session_name"), "op_id": op_id}
    return out


def _handle_stop_ack(
    pid: str,
    op_id: str,
    body: Mapping[str, Any],
    now: float,
    rng: random.Random | None,
) -> dict[str, Any]:
    """处理 stop 回执：确认则登记事务化收尾补偿并清理，失败则按退避重排并在连错 3 次时告警（P1-05/P1-N04）。"""
    ts = round(now)
    sname = str(body.get("session_name") or "").strip()
    hid = str(body.get("host_id") or "").strip()
    iid = str(body.get("instance_id") or "").strip() or None
    confirmed = bool(body.get("ok") and body.get("confirmed") is True)
    detail = str(body.get("error") or body.get("detail") or "").strip()
    notify_msg: tuple[str, str] | None = None
    events: list[dict[str, Any]] = []
    out: dict[str, Any] = {"confirmed": confirmed, "session_name": sname, "host_id": hid or None}

    with DB.colab_write_tx("处理 Colab 池热卡两阶段停卡回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return out
        owner = str(row[1])
        pstate, grab = _pool_grab(row)
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            return {**cached, "idempotent_replay": True}

        manual = grab.get("manual_stops", {}).pop(op_id, None)
        if manual:
            confirmed = confirmed and sname == manual["session_name"] and body.get("endpoint") == manual["endpoint"]
            if confirmed and manual.get("source") == "web":
                # 回执先封住旧列表上的操作。原申请仍保留占用，等完整新采样确认消失后再解冻。
                _mark_session_stopped_in_tx(grab, sname, now, pid=pid, stop_base=_ack_provider_baseline(pid, grab, body))
            out = dict(manual_stop=True, confirmed=confirmed, session_name=manual["session_name"])
        elif op_id.startswith("manual-stop-"):
            return {"ignored": True}
        elif confirmed:
            if sname:
                cur_card = (grab.get("warm_cards") or {}).get(sname)
                if isinstance(cur_card, Mapping):
                    cur_iid = str(cur_card.get("instance_id") or "").strip() or None
                    cur_st = str(cur_card.get("state") or "")
                    cur_stop_op = str(cur_card.get("stop_op_id") or "").strip()
                    # 铁律 4 + 点 7：stop 成功 ACK 仅作用于 releasing 卡；双方有 instance_id 须相等，任一方缺少 instance_id 必须精确匹配 cur_stop_op == op_id
                    if (
                        cur_st != "releasing"
                        or (iid and cur_iid and cur_iid != iid)
                        or ((not iid or not cur_iid) and (not cur_stop_op or not op_id or cur_stop_op != op_id))
                    ):
                        out["ignored_instance_mismatch"] = True
                    else:
                        stop_recovered(pid, cur_card, events)
                        card = _remove_warm_card(conn, grab, sname, now)
                        grab.get("adopted_sessions", {}).pop(sname, None)
                        _mark_session_stopped_in_tx(grab, sname, now, pid=pid, stop_base=_ack_provider_baseline(pid, grab, body))
                        if isinstance(card, Mapping):
                            hid = hid or str(card.get("host_id") or "")
                            iid = iid or (str(card.get("instance_id") or "") or None)
                            # 移除热卡时已结转全部槽，补偿只需完成外部收尾。
                            if cur_stop_op and cur_stop_op != op_id:
                                _queue_cancel_in_tx(grab, cur_stop_op)
                        if hid:
                            _queue_cleanup_in_tx(grab, hid, iid, now)
                elif hid:
                    _queue_cleanup_in_tx(grab, hid, iid, now)
            elif hid:
                _queue_cleanup_in_tx(grab, hid, iid, now)
        elif sname:
            card = (grab.get("warm_cards") or {}).get(sname)
            if isinstance(card, dict):
                cur_stop_op = str(card.get("stop_op_id") or "").strip()
                # 迟到的旧 stop 失败回执（与当前 stop_op_id 不符且未确认消失）直接忽略不污染重试节拍
                if card.get("state") != "releasing" or not cur_stop_op or cur_stop_op != op_id:
                    out["ignored_stale_stop"] = True
                else:
                    cnt = int(card.get("stop_fail_count") or 0) + 1
                    failures = cnt - int(card.get("stop_timeout_count") or 0)
                    delay = FG.backoff_with_jitter(failures, base_s=GRAB_STOP_RETRY_BASE_S, cap_s=GRAB_STOP_RETRY_CAP_S, rng=rng)
                    card["stop_fail_count"] = cnt
                    card["next_stop_retry_at"] = round(now + delay, 3)
                    card["last_stop_error"] = CC.failure_summary(detail, command="stop") if detail else "停卡未确认"
                    out["retry_in_s"] = delay
                    out["stop_fail_count"] = cnt
                    if failures >= GRAB_STOP_ALERT_STREAK and not card.get("release_alerted"):
                        card["release_alerted"] = True
                        notify_msg = (owner, notice("stop", count=failures))
        _record_processed_op(grab, op_id, "stop", out, ts)
        _save_grab_in_tx(conn, pid, pstate, grab, now)

    if manual:
        msg = "已停止未收编手工实例" if confirmed else "手工实例停卡未确认，请核对会话列表"
        events.append(dict(kind="grab", host=pid, who=owner, msg=msg))
    if events:
        log_events(events, now)
    flush_pool_side_effects(pid, t=now)
    if notify_msg is not None:
        _notify_colab_grab(notify_msg[0], notify_msg[1])
    FG.notify_grab_wake()
    return out


def _handle_keepalive_ack(pid: str, op_id: str, body: Mapping[str, Any], now: float) -> dict[str, Any]:
    """保活探测异常只记录并退避，进程死亡冻结复核，确认平台已回收才清理。"""
    ts = round(now)
    sname = str(body.get("session_name") or "").strip()
    if not sname:
        return {"alive": body.get("alive"), "session_name": None}

    raw_st = str(body.get("status") or "").strip().lower()
    err_kind = str(body.get("error_kind") or "").strip().lower()
    detail = str(body.get("error") or body.get("detail") or "").strip()
    if raw_st in ("alive", "probe_error", "process_dead", "reclaimed"):
        ka_status = raw_st
    elif err_kind == "reclaimed":
        ka_status = "reclaimed"
    elif bool(body.get("ok")) and body.get("alive") is True:
        ka_status = "alive"
    elif bool(body.get("ok")) and body.get("alive") is False:
        ka_status = "process_dead"
    else:
        ka_status = "probe_error"

    if ka_status == "alive":
        return {"alive": True, "status": "alive", "session_name": sname}

    events: list[dict[str, Any]] = []
    ack_iid = str(body.get("instance_id") or "").strip()
    ack_lop = str(body.get("launch_op_id") or "").strip()
    ack_aid = str(body.get("attempt_id") or "").strip()
    out: dict[str, Any] = {"alive": (None if ka_status == "probe_error" else False), "status": ka_status, "session_name": sname}

    with DB.colab_write_tx("处理 Colab 保活探测回执") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return out
        pstate, grab = _pool_grab(row)
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            return {**cached, "idempotent_replay": True}
        if not is_pool_owned_session(sname, grab, pool_id=pid):
            return {**out, "ignored": True}
        card = (grab.get("warm_cards") or {}).get(sname)
        if isinstance(card, dict):
            # 分开核对物理 VM 保活身份（instance_id + vm_launch_op_id/launch_op_id）与逻辑租约身份（attempt_id 或同物理 VM 原始 vm_init_attempt_id），
            # 既防止跨实例/缺凭据误杀新任务，又保证同一物理 VM 原地复用第 2/3 单后 Provider 保活回执持续生效！
            cur_iid = str(card.get("instance_id") or "").strip()
            cur_lop = str(card.get("vm_launch_op_id") or card.get("launch_op_id") or "").strip()
            cur_aid = str(card.get("attempt_id") or "").strip()
            vm_init_aid = str(card.get("vm_init_attempt_id") or "").strip()
            valid_aids = {a for a in (cur_aid, vm_init_aid) if a}
            id_mismatch = (
                (bool(cur_iid) and (not ack_iid or ack_iid != cur_iid))
                or (bool(cur_lop) and (not ack_lop or ack_lop != cur_lop))
                or (bool(valid_aids) and (not ack_aid or ack_aid not in valid_aids))
                or (bool(ack_lop) and not cur_lop)
                or (bool(ack_aid) and not valid_aids)
            )
            if id_mismatch:
                out["ignored_instance_mismatch"] = True
                out["action"] = "ignored_instance_mismatch"
            elif card.get("launch_cancel") and ka_status in ("reclaimed", "process_dead"):
                # 单次保活回执不能取代连续可信清单。
                out.update(action="held")
            elif ka_status == "probe_error" or (ka_status == "reclaimed" and _reclaimed_but_live(pid, card, now)):
                # 网络/代理/API 探测瞬断：绝不停掉正在训练的实例，仅记录观测与计数等待退避复核
                _record_probe_error(card, "probe_error" if ka_status == "reclaimed" else detail or err_kind, now)
                out.update(action="probe_retry", status="probe_error", alive=None)
            elif ka_status == "reclaimed":
                popped = _remove_warm_card(conn, grab, sname, now)
                grab.get("adopted_sessions", {}).pop(sname, None)
                _mark_session_stopped_in_tx(grab, sname, now, pid=pid, stop_base=_ack_provider_baseline(pid, grab, body))
                if isinstance(popped, dict):
                    _queue_cleanup_in_tx(grab, popped.get("host_id"), popped.get("instance_id"), now)
                out["action"] = "reclaimed_cleaned"
            elif ka_status == "process_dead" and card.get("state") != "releasing" and not card.get("recovery_keep"):
                freeze_card(card, "process_dead", "保活进程已退出，待核对实例", now=now)
                out["action"] = "held"
        _record_processed_op(grab, op_id, "keepalive", out, ts)
        _save_grab_in_tx(conn, pid, pstate, grab, now)

    flush_pool_side_effects(pid, t=now)
    if events:
        log_events(events, now)
    return out


def _usage_ack_skip(pstate, ok, usage, sampled, matched):
    if not ok or not usage:
        return {"ok": ok, "usage_saved": None}
    if sampled is None and not matched:
        return {"ok": True, "usage_saved": False, "ignored_unmatched": True}
    hwm = _pstate_balance_hwm_t(pstate)
    if sampled is not None and hwm is not None and sampled <= hwm:
        return {"ok": True, "usage_saved": False, "stale_sample": True, "sampled_at": sampled}
    return None


def _handle_usage_ack(pid, op_id, body, now, *, matched, provider_id):
    """账本按操作号去重。事务结束后再取心跳锁，统计按原采样时间合并。"""
    from .. import agent
    ts = round(now)
    ok = bool(body.get("ok"))
    usage = body.get("usage") if isinstance(body.get("usage"), Mapping) else {}
    sampled = _extract_usage_sampled_at(body, usage)
    eff_sampled = round(min(sampled, now + 60.0), 3) if sampled is not None else None
    with DB.colab_write_tx("核验 Colab usage 回执去重与高水位") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return {"ok": ok, "usage_saved": None, "ignored": True}
        owner = str(row[1])
        pstate, grab = _pool_grab(row)
        if op_id and op_id in grab["processed_ops"]:
            cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
            return {**cached, "idempotent_replay": True}
        detail = _usage_ack_skip(pstate, ok, usage, eff_sampled, matched)
        if detail:
            _record_processed_op(grab, op_id, "usage", detail, ts)
            _write_provider_state_in_tx(conn, pid, dict(pstate, grab=grab))

    if detail is None:
        detail = _save_usage_sample(pid, op_id, now, owner, usage, eff_sampled)
    saved = detail.get("usage_saved") is True and any(usage.get(k) is not None for k in ("balance", "rate", "active"))
    if matched and sampled and (not ok or saved):
        agent.provider_record_usage(pid, provider_id, body, now=now, sampled_at=sampled, ok=ok)
    return detail


def _save_usage_sample(pid, op_id, now, owner, raw_usage, eff_sampled):
    ts = round(now)
    assert isinstance(raw_usage, Mapping)
    usage_patch = dict(raw_usage)
    if eff_sampled is not None:
        usage_patch["updated"] = eff_sampled
    usage_saved, _ = _save_heartbeat_metrics(pid, owner, now, {"usage": usage_patch})

    detail: dict[str, Any] = {"ok": True, "usage_saved": usage_saved}
    if eff_sampled is not None:
        detail["sampled_at"] = eff_sampled

    with DB.colab_write_tx("记录 Colab usage 回执去重状态") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is not None:
            pstate, grab = _pool_grab(row)
            if usage_saved is True and eff_sampled is not None:
                latest_hwm_t = _pstate_balance_hwm_t(pstate)
                if latest_hwm_t is not None and eff_sampled < latest_hwm_t:
                    detail["usage_saved"] = False
                    detail["stale_sample"] = True
            if usage_saved is True or detail.get("stale_sample"):
                _record_processed_op(grab, op_id, "usage", detail, ts)
                _write_provider_state_in_tx(conn, pid, dict(pstate, grab=grab))
    return detail


def handle_provider_ack(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    provider_id: str,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """接收供给侧指令回执并驱动抢卡 / 启动确认 / 对账（幂等+代次校验）/ 两阶段释卡 / 保活三态收敛。"""
    LS.need("处理 Colab 供给侧指令回执")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)

    from .. import agent as AG
    from . import sharing
    op = str(body.get("op") or "").strip()
    op_id = str(body.get("op_id") or "").strip()
    if op in (*sharing.OPS, "sessions") and AG.provider_epoch(pid, provider_id, body) is None:
        raise ColabPoolError(403, "供给端身份已变更")
    # 通道锁内只预检，业务提交成功才消费发件箱。若落盘失败，重放仍按原操作号结算。
    ack_res = AG.provider_ack(pid, body, provider_id=provider_id, t=now, check_only=True)
    if ack_res.get("ignored"):
        return {**ack_res, "detail": {"ignored": True}}
    detail: dict[str, Any] = {}

    if op in sharing.OPS:
        sharing.apply_ack(pid, body, now)
    elif op == "drive_sync":
        # 上传回执只表示本次传输结束，最终交付由同代 VM 的同步标记确认。
        detail = {"matched": ack_res["matched"], "awaiting_confirmation": bool(ack_res["matched"] and body.get("ok"))}
    elif op == "new":
        if body.get("ok") and (not body.get("session_name") or not valid_endpoint(body.get("endpoint"))):
            body = dict(body, ok=False, error_kind="unverified")
        detail = handle_grab_new_result(pid, op_id, body, t=now, rng=rng)
    elif op == "launch_worker":
        evidence = dict(body, can_retry_launch=ack_res.get("can_retry_launch", False))
        detail = _handle_launch_worker_ack(pid, op_id, evidence, now)
    elif op == "sessions":
        ts = round(now)
        sessions_ok = bool(body.get("ok", True))
        raw_sessions = body.get("sessions") if sessions_ok else None
        sessions = raw_sessions if isinstance(raw_sessions, list) else []
        sessions_amb = bool(body.get("sessions_ambiguous")) or not isinstance(raw_sessions, list)
        target_tid = str(body.get("task_id") or "").strip()
        attempt_oid = str(body.get("attempt_op_id") or "").strip() or None
        # 严禁拿 op_id 顶替 sample_id 或拿服务端 now 顶替缺失 observed_at
        raw_ack_sid = str(body.get("sample_id") or "").strip()[:80]
        raw_ack_obs = body.get("observed_at")
        ack_obs_at = (float(raw_ack_obs) if isinstance(raw_ack_obs, (int, float))
                      and not isinstance(raw_ack_obs, bool) and float(raw_ack_obs) > 0 else None)
        ack_has_sid = bool(raw_ack_sid and ack_obs_at is not None)
        ack_sample_key = f"{provider_id}:{raw_ack_sid}" if ack_has_sid else None
        raw_ack_sseq = body.get("sample_seq")
        ack_sseq = int(raw_ack_sseq) if isinstance(raw_ack_sseq, int) and not isinstance(raw_ack_sseq, bool) and raw_ack_sseq > 0 else None
        ack_boot = str(body.get("boot_id") or "").strip()[:40] or None
        # 严格读取 Provider 状态文件获取 inflight_ops，文件损坏直接抛错绝不按空放行对账
        pstat_cur = AG.provider_status(pid, t=now, strict_read=True)
        cur_inflight = frozenset(str(x) for x in (pstat_cur.get("inflight_ops") or []) if x)
        board_jobs = _prefetch_board_deps_for_pool(pid, now)
        events: list[dict[str, Any]] = []
        reconciled: list[dict[str, Any]] = []
        replayed: dict[str, Any] | None = None
        with DB.colab_write_tx("按 sessions 回执对账 Colab 池抢卡任务") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                pstate, grab = _pool_grab(row)
                sw_ack, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=str(row[1]), events=events)
                if op_id and op_id in grab["processed_ops"]:
                    cached = dict((grab["processed_ops"][op_id] or {}).get("result") or {})
                    replayed = {**cached, "idempotent_replay": True}
                    if sw_ack:
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                else:
                    ack_epoch = AG.provider_epoch(pid, provider_id, body)
                    if ack_epoch is None:
                        raise ColabPoolError(403, "供给端身份已变更")
                    ack_fresh, _ = _sample_order(grab, pid, ack_sample_key, ack_sseq, provider_id, ack_boot,
                                                 ack_obs_at, ack_has_sid, provider_epoch=ack_epoch)
                    sessions_amb = not _sessions_snapshot_trustworthy(
                        sessions_ok, sessions, ambiguous=sessions_amb, grab=grab, inflight=pstat_cur.get("inflight_ops", []))[0]
                    _, sync_changed, _gone = _sync_warm_cards_from_sessions(
                        grab, sessions, now,
                        pid=pid, events=events,
                        sessions_ok=sessions_ok,
                        sessions_ambiguous=sessions_amb, provider_epoch=ack_epoch,
                        sample_key=ack_sample_key,
                        sample_seq=ack_sseq,
                        provider_id=str(provider_id),
                        boot_id=ack_boot,
                        observed_at=ack_obs_at,
                        has_sample_identity=ack_has_sid,
                        from_reconciled=bool(pstat_cur.get("reconciled", True)),
                        defer_watermark=True, conn=conn,
                    )
                    for gt in grab["tasks"]:
                        if gt.get("status") == "needs_reconcile" or (
                            target_tid and str(gt.get("id") or "") == target_tid and gt.get("status") == "submitting"
                        ):
                            reconciled.append(_reconcile_task_with_sessions_in_tx(
                                conn, pid, str(row[1]), gt, grab, sessions, now,
                                sessions_ok=sessions_ok,
                                sessions_ambiguous=sessions_amb,
                                reconcile_op_id=op_id or None,
                                attempt_op_id=attempt_oid,
                                inflight_ops=cur_inflight, provider_epoch=ack_epoch,
                                sample_key=ack_sample_key,
                                sample_seq=ack_sseq,
                                provider_id=str(provider_id),
                                boot_id=ack_boot,
                                observed_at=ack_obs_at,
                                has_sample_identity=ack_has_sid,
                                from_reconciled=bool(pstat_cur.get("reconciled", True)),
                                board_jobs=board_jobs,
                                events=events,
                            ))
                    _reschedule_after_reconcile(grab, row, reconciled, now)
                    detail = {"reconciled": reconciled, "sessions_ok": sessions_ok, "sessions_ambiguous": sessions_amb}
                    if attempt_oid:
                        detail["resolved_create_ids"] = _resolved_create_ids(grab, [attempt_oid])
                    _record_processed_op(grab, op_id, "sessions", detail, ts)
                    _save_reconciled_sample_in_tx(
                        conn, pid, pstate, grab, now, changed=sw_ack or sync_changed or any(map(_reconcile_changed, reconciled)), persist=bool(op_id),
                        has_sample_identity=ack_fresh, provider_id=str(provider_id), provider_epoch=ack_epoch, snapshot_seq=None,
                        sample_key=ack_sample_key, sample_seq=ack_sseq, boot_id=ack_boot, observed_at=ack_obs_at,
                    )
        flush_pool_side_effects(pid, t=now)
        if replayed is not None:
            detail = replayed
        elif events:
            log_events(events, now)
    elif op == "stop":
        detail = _handle_stop_ack(pid, op_id, body, now, rng)
    elif op == "keepalive":
        detail = _handle_keepalive_ack(pid, op_id, body, now)
    elif op == "usage":
        detail = _handle_usage_ack(pid, op_id, body, now, matched=bool(ack_res.get("matched")), provider_id=provider_id)
    result = AG.provider_ack(pid, body, provider_id=provider_id, t=now, launch_decision=detail)
    result["matched"] |= ack_res["matched"]
    return result if op in sharing.OPS else {**result, "detail": detail}


def _live_manual_target(pid, grab, requested, endpoint, now, *, stopping=False):
    """收编和停卡在写事务内重读最新心跳，按名称和端点核实同一实例。"""
    from .. import agent as AG
    status = AG.provider_status(pid, t=now, strict_read=True)
    return _manual_target(pid, grab, requested, endpoint, status, stopping=stopping)


def _manual_target(pid, grab, requested, endpoint, status, *, stopping=False):
    sessions = status.get("sessions") or []
    if not stopping and not requested and endpoint and web_session_key(endpoint) not in grab["warm_cards"]:
        reason = web_inflight_block(grab["tasks"], status.get("inflight_ops"), [endpoint])
        if reason:
            raise ColabPoolError(409, reason)
    if (not (status["online"] and status["reconciled"] and status.get("sessions_complete"))
            or status.get("provider_frozen") or grab.get("lease_frozen")):
        raise ColabPoolError(409, "供给侧离线、未完成对账或池已冻结")
    if not _sessions_snapshot_trustworthy(status["sessions_ok"], sessions, grab=grab, inflight=status["inflight_ops"])[0]:
        raise ColabPoolError(409, "供给侧会话身份有歧义，请重新核对")
    name = requested or web_session_key(endpoint)
    if stopping and manual_stop_conflict(grab, name, endpoint or ""):
        raise ColabPoolError(409, "托管或在途实例不能手工停止")
    field, value = ("name", requested) if requested else ("endpoint", endpoint)
    live = next((s for s in sessions if s.get(field) == value), None)
    if not live:
        raise ColabPoolError(404, "当前供给侧未找到该远端实例")
    if requested and endpoint and live.get("endpoint") != endpoint:
        raise ColabPoolError(409, "会话名和端点不匹配")
    cards = grab["warm_cards"]
    ep = live.get("endpoint")
    if not valid_endpoint(ep):
        raise ColabPoolError(409, "请先核对完整会话端点")
    if any(k != name and c.get("endpoint") == ep for k, c in cards.items()):
        raise ColabPoolError(409, "端点已被其他托管卡占用")
    existing = cards.get(name)
    if existing and existing.get("endpoint") != ep:
        raise ColabPoolError(409, "托管会话与当前实例端点不符")
    if not stopping and pending_manual_stop(grab, name, ep):
        raise ColabPoolError(409, "手工实例正在停止")
    if not requested:
        if not status.get("has_sample_identity") or not web_sample_ready(pid, grab, status):
            raise ColabPoolError(409, "网页实例需要完整的新鲜采样")
        if existing and web_binding(name, existing) and is_pool_owned_session(name, grab, pool_id=pid):
            return name, live, status
        if not web_candidate(live):
            raise ColabPoolError(409, "请选择在线的网页 GPU 实例")
        if not stopping and web_adoption_blocked(live, grab, status):
            raise ColabPoolError(409, "实例已有在途操作或身份冲突")
    if stopping and not pending_manual_stop(grab, name, ep) and not manual_stoppable(live, grab, status):
        raise ColabPoolError(409, "请核对实例端点、托管状态与在途操作")
    return name, live, status


def stop_manual_session(pool_id, session_name="", *, endpoint=None, who, t=None):
    """只接受当前池主指定的未收编实例，保留身份直到供给端回执。"""
    LS.need("停止未收编 Colab 实例")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not _actor_name(who):
        raise ColabPoolError(403, "仅池主可停止手工实例")
    requested = _clean_str(session_name, "session_name", 80)
    if endpoint is not None and not valid_endpoint(endpoint):
        raise ColabPoolError(400, "endpoint 格式无效")
    if requested == "?" or (not requested and not endpoint):
        raise ColabPoolError(400, "请提供 CLI 会话名或网页实例端点")
    now = util.now() if t is None else float(t)
    if is_pool_dispatch_frozen(pid, t=now):
        raise ColabPoolError(409, "供给侧未就绪或池已冻结")
    with DB.colab_write_tx("停止未收编 Colab 实例") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if not row:
            raise ColabPoolError(404, "未找到该池")
        ps, grab = _pool_grab(row)
        name, live, _ = _live_manual_target(pid, grab, requested, endpoint, now, stopping=True)
        ep = live.get("endpoint")
        oid = pending_manual_stop(grab, name, ep)
        repeated = bool(oid)
        if not oid:
            oid = f"manual-stop-{secrets.token_hex(12)}"
            payload = dict(pool_id=pid, session_name=name, endpoint=ep, manual_stop=True, release_kind="manual", source="cli" if requested else "web")
            grab.setdefault("manual_stops", {})[oid] = payload
            grab["control_gen"] += 1
            _queue_outbox_in_tx(grab, "stop", payload, oid, now)
            _save_grab_in_tx(conn, pid, ps, grab, now)
    flush_pool_side_effects(pid, t=now)
    return dict(ok=True, pool_id=pid, op_id=oid, pending=True, idempotent_replay=repeated, msg="正在停止手工实例")


def _need_unclaimed_session(grab, sname):
    # 严禁手工收编正在自动抢卡/对账中的在途会话
    inflight_snames = {
        str((t.get("attempt") or {}).get("session_name") or "").strip()
        for t in (grab.get("tasks") or [])
        if isinstance(t, Mapping) and t.get("status") in ("submitting", "running", "needs_reconcile")
    }
    if sname in inflight_snames:
        raise ColabPoolError(409, f"会话 {sname} 正在自动抢卡/对账流程中，不能手工收编")


def existing_adoption(pid, grab, sname, live_sess, web):
    _need_unclaimed_session(grab, sname)
    existing_card = (grab.get("warm_cards") or {}).get(sname)
    if isinstance(existing_card, dict) and is_pool_owned_session(sname, grab, pool_id=pid):
        if web and not web_binding(sname, existing_card):
            raise ColabPoolError(409, "端点已被其他托管卡占用")
        return existing_card
    if existing_card or manual_stop_conflict(grab, sname, live_sess["endpoint"]) or live_sess.get("local_busy"):
        raise ColabPoolError(409, "实例已有在途操作或身份冲突")
    return None


def need_free_attempt(conn, eff_hid, sname):
    open_att = conn.execute(
        "SELECT attempt_id, status FROM colab_attempts WHERE host_id = ? AND status IN ('running', 'stopping') LIMIT 1",
        (eff_hid,),
    ).fetchone()
    if open_att is not None:
        raise ColabPoolError(409, f"会话 {sname}（{eff_hid}）已有未结束执行尝试 {open_att[0]}，不能重复收编")


def adopt_manual_session(
    pool_id: str,
    session_name: str = "",
    *,
    endpoint: str | None = None,
    who: Actor | str | None,
    host_id: str | None = None,
    instance_id: str | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """将本账号已有的在线手工热卡一键收编为池 `warm_idle` 热卡（防抢在途实例、幂等防覆盖、严守 effective_cap，P1-01/P1-02/P1-03）。"""
    LS.need("收编手工 Colab 热卡")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    requested = _clean_str(session_name, "session_name", 80)
    if endpoint and not valid_endpoint(endpoint):
        raise ColabPoolError(400, "endpoint 格式无效")
    if requested == "?" or (not requested and not endpoint):
        raise ColabPoolError(400, "请提供 CLI 会话名或网页实例端点")
    if not requested and not _actor_name(who):
        raise ColabPoolError(403, "仅池主可收编网页实例")
    if not requested and (host_id or instance_id):
        raise ColabPoolError(400, "网页实例身份由看板分配")
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or (colab_pool_owner(pid) or "")

    # 收编手工热卡前先执行切主冻结检查并落库，已冻结时直接 409 拒绝生成新 launching 预留
    if is_pool_lease_frozen(pid, t=now):
        raise ColabPoolError(409, "主备切换已冻结本池，无法收编")

    history = packing_history(pid, now)
    board_jobs = _prefetch_board_deps_for_pool(pid, now)
    absorbed_job: dict[str, Any] | None = None
    already_adopted = False
    with DB.colab_write_tx("收编手工 Colab 热卡入池") as conn:
        owner = colab_pool_owner(pid)
        assert owner is not None
        _ensure_pool_row_in_tx(conn, owner, t=now)
        _require_member_in_tx(conn, pid, who)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        pstate, grab = _pool_grab(row)
        targets = _pool_effective_targets(row, grab)
        sname, live_sess, status = _live_manual_target(pid, grab, requested, endpoint, now)
        web = not requested

        existing_card = existing_adoption(pid, grab, sname, live_sess, web)
        if existing_card:
            already_adopted = True
            card = copy.deepcopy(existing_card)
        else:
            acc = _ACCEL_CANON.get(str(live_sess.get("accel") or "CPU").strip().lower(), str(live_sess.get("accel") or "CPU"))
            hm = bool(live_sess.get("high_mem"))
            eff_hid = _clean_str(host_id, "host_id", 64) if host_id else (str(live_sess.get("host_id") or "") or _new_host_id_for_session(sname))
            eff_iid = _clean_str(instance_id, "instance_id", 64) if instance_id else (str(live_sess.get("instance_id") or "") or f"inst-{secrets.token_hex(5)}")
            if web:
                # 仅池主明确收编才可接替原预留。容量检查或后续登记失败，整个事务回滚。
                replacement = web_replacement_task(grab, status, live_sess["endpoint"])
                if replacement:
                    confirm_web_adoption(grab, replacement, now)
                _check_pool_capacity_in_tx(conn, pid, eff_hid, now, grab=grab)
            need_free_attempt(conn, eff_hid, sname)
            identity = {
                "session_name": sname, "attach_by": "endpoint" if web else "name",
                "adopted_by": actor,
                "adopted_at": round(now, 3),
                "accel": acc,
                "high_mem": hm,
                "endpoint": str(live_sess.get("endpoint") or ""),
                "host_id": eff_hid,
                "instance_id": eff_iid,
            }
            grab.setdefault("adopted_sessions", {})[sname] = identity
            adopt_base = _provider_sample_baseline(pid, grab)
            card = {
                **identity,
                "state": "warm_idle",
                "adopted": True,
                "born_at": live_sess.get("born_at"),
                "created_at": round(now, 3),
                "first_idle_at": round(now, 3),
                "idle_since": round(now, 3),
                "last_seen": round(now, 3),
                "job_id": None,
                "attempt_id": None,
            }
            if _has_provider_baseline(adopt_base):
                card["created_prov_base"] = adopt_base
            grab.setdefault("warm_cards", {})[sname] = card
            grab.get("recently_stopped", {}).pop(sname, None)

            if _session_matches_targets(card, targets, pool=True) and not grab.get("lease_frozen"):
                qjob = _next_queued_job_in_conn(
                    conn, pid, grab=grab, include_inflight_grabs=False, board_jobs=board_jobs, card=card, now=now, history=history,
                )
                if qjob is not None:
                    res_b = _reserve_warm_card_launch_in_tx(conn, pid, card, qjob, grab, now)
                    if res_b.get("bound"):
                        absorbed_job = {"job_id": qjob["job_id"], "project": qjob["project"], "job_name": qjob["job_name"], **res_b}

            _save_grab_in_tx(conn, pid, pstate, grab, now)
            card = copy.deepcopy(card)

    if already_adopted:
        return {"ok": True, "pool_id": pid, "card": card, "absorbed": None, "already_adopted": True}

    flush_pool_side_effects(pid, t=now)
    log_events([{
        "kind": "pool",
        "host": pid,
        "who": actor,
        "msg": f"{actor} 将手工会话 {sname}（{card['accel']}）一键收编为 Colab 池 {pid} 热卡"
               + (f"，并预约接管任务 {absorbed_job['job_name']}" if absorbed_job else ""),
    }], now)
    return {"ok": True, "pool_id": pid, "card": card, "absorbed": absorbed_job}


def update_colab_grab_settings(
    pool_id: str,
    body: Mapping[str, Any],
    *,
    who: Actor | str | None,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """池主更新 Colab 池自动抢卡固定巡检间隔 interval_s、默认守候时长或有序 targets 档位。"""
    del rng
    LS.need("更新 Colab 池抢卡配置")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if not isinstance(body, Mapping):
        raise ColabPoolError(400, "请求体须为 JSON 对象")
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or owner

    with DB.colab_write_tx("更新 Colab 池抢卡配置") as conn:
        _ensure_pool_row_in_tx(conn, owner, t=now)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        assert row is not None
        pstate, grab = _pool_grab(row)
        if any(k in body for k in ("interval_s", "default_wait_h")):
            grab["settings"] = validate_colab_grab_settings(dict(body), grab.get("settings") or GRAB_DEFAULT_SETTINGS)
            grab["settings_rev"] = int(grab.get("settings_rev") or 0) + 1
            _schedule_colab_next_check(grab, _pool_effective_targets(row, grab), now, force_recalc=True)
        if "targets" in body:
            grab["targets"] = [] if body.get("targets") is None else normalize_colab_targets(body["targets"], strict=True)
            grab["ineligible_tiers"] = {}
            _clear_tier_transient_streak(grab)
            _refresh_unsubmitted_task_targets(conn, pid, grab, _pool_effective_targets(row, grab), round(now))
        if body.get("clear_ineligible"):
            grab["ineligible_tiers"] = {}
        unfroze = False
        cur_cgen = int(grab.get("control_gen") or 0)
        if body.get("unfreeze") is True:
            grab["lease_frozen"] = False
            grab["lease_owner"] = LS.ident()
            unfroze = True
            # unfreeze 仅解除切主冻结，绝不误清池主手工取消产生的 suppressed_jobs
        if body.get("clear_suppressed"):
            grab["suppressed_jobs"] = {}
        _save_grab_in_tx(conn, pid, pstate, grab, now)
        out = {
            "settings": copy.deepcopy(grab["settings"]),
            "targets": _pool_effective_targets(row, grab),
            "lease_frozen": bool(grab.get("lease_frozen")),
        }
    if unfroze:
        from .. import agent as AG
        p_cgen = int(AG.provider_status(pid).get("control_gen") or 0)
        new_max = AG.provider_refresh_deferred_gens(pid, max(cur_cgen, p_cgen))
        if new_max > cur_cgen:
            with DB.colab_write_tx("解冻后同步推进 Colab 池控制代次") as conn2:
                r2 = _provider_row(conn2, pid)
                if r2 is not None:
                    ps2 = _json_loads_dict(r2[0])
                    g2 = _norm_colab_grab(ps2.get("grab"))
                    if new_max > int(g2.get("control_gen") or 0):
                        g2["control_gen"] = new_max
                        _save_grab_in_tx(conn2, pid, ps2, g2, now)
    log_events([{"kind": "grab", "host": pid, "who": actor, "msg": f"{actor} 更新了 Colab 池 {pid} 的自动抢卡配置"}], now)
    FG.notify_grab_wake()
    return {"ok": True, "pool_id": pid, **out}


def need_try_now(grab, task, tid, st, sent, now, ready, *, paused=None):
    if paused:
        raise ColabPoolError(409, "项目已暂停，恢复后再试抢")
    if grab.get("lease_frozen"):
        raise ColabPoolError(409, "主备切换已冻结本池自动申请，请先核实已开会话并解除冻结")
    if not ready:
        raise ColabPoolError(409, "供给端尚未在线完成对账")
    if account_blocked(grab):
        raise ColabPoolError(409, "请池主先核对账号并恢复抢卡")
    if backoff_stage(task) and task["next_retry_at"] > now:
        raise ColabPoolError(409, "抢卡正在退避，到时会自动重试")
    if st != "waiting" or sent:
        raise ColabPoolError(409, f"任务 {tid} 当前状态 {st} 不支持立即试抢")
    rl_until = grab.get("rate_limit_until")
    if isinstance(rl_until, (int, float)) and now < float(rl_until):
        wait_s = max(1, math.ceil(float(rl_until) - now))
        raise ColabPoolError(409, f"处于 Colab 限流冷却中，请等待约 {wait_s} 秒后再试")
    if task.get("targets") == []:
        raise ColabPoolError(409, task.get("target_block_reason") or "当前池没有匹配档位，请检查任务要求和抢卡设置")


def need_try_provider(status):
    if not (status.get("online") and status.get("reconciled")):
        raise ColabPoolError(409, "供给端离线或正在确认运行实例，暂不可立即试抢")


def _apply_grab_try_now_in_tx(
    row: tuple[Any, ...],
    grab: dict[str, Any],
    task: dict[str, Any],
    *,
    tid: str,
    st: str,
    sent: bool,
    now: float,
    ts: int,
) -> None:
    """校验并激活单条 waiting 抢卡任务的立即试抢（防切主冻结、在途提交与 429 限流连刷）。"""
    pid = str(row[0])
    need_try_now(grab, task, tid, st, sent, now, not supply_blocked(pid, now),
                 paused=project_pauses(now).reason(pid, task.get("project")))
    task["next_retry_at"] = None
    task["last_note"] = "已由池主触发立即试抢"
    grab["next_check_at"] = ts
    # 若所有档位均处于 412 冷却，允许池主主动触发立即重探一轮
    eff_targets = task_targets(task, _pool_effective_targets(row, grab))
    next_tier, _, skip_why = _select_next_colab_tier(eff_targets, grab, now)
    if next_tier is None and str(skip_why or "").startswith("cooling_until:"):
        grab["tier_cool"] = {}
        _clear_tier_transient_streak(grab)


def _need_interrupt(action, tid, st, sent):
    if st in GRAB_TERMINAL:
        suffix = "，无法暂停" if action == "pause" else ""
        raise ColabPoolError(409, f"任务 {tid} 已结束（{st}）{suffix}")
    if st in FG.NO_CANCEL_STATUSES or sent:
        suffix = "请先完成只读对账" if action == "pause" else "禁止草率取消，请先只读对账"
        raise ColabPoolError(409, f"任务 {tid} 处于 {st} 阶段，{suffix}")


def need_grab_control(conn, pid, action, task):
    """读投影与写事务共用状态边，写操作始终重新读取任务。"""
    tid, st = str(task.get("id") or ""), str(task.get("status") or "")
    sent = _pending_submission(task)
    if action in ("pause", "cancel"):
        _need_interrupt(action, tid, st, sent)
    elif action == "resume":
        if st not in ("paused", "tripped"):
            raise ColabPoolError(409, f"只有 paused / tripped 任务可以恢复（当前 {st}）")
        if sent:
            raise ColabPoolError(409, f"任务 {tid} 存在在途提交记录，禁止直接恢复，请先执行对账")
        if _job_inactive(conn, pid, task):
            raise ColabPoolError(409, "作业已离开本池队列，无法恢复抢卡")
    elif action == "reconcile":
        if st not in ("needs_reconcile", "submitting") and not (st == "paused" and sent):
            raise ColabPoolError(409, f"任务 {tid} 当前状态 {st} 无需对账")


def control_colab_grab_task(
    pool_id: str,
    action: str,
    task_id: str,
    *,
    who: Actor | str | None,
    reason: str | None = None,
    t: float | None = None,
    rng: random.Random | None = None,
) -> dict[str, Any]:
    """池主对 Colab 池自动抢卡任务执行 pause / resume / cancel / reconcile / try_now（严格复用 fleetgrab 状态约束）。"""
    LS.need(f"Colab 池抢卡操作 {action}")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    if action not in ("pause", "resume", "cancel", "reconcile", "try_now"):
        raise ColabPoolError(400, f"不支持的抢卡动作：{action}")
    tid = str(task_id or "").strip()
    if not tid and action != "try_now":
        raise ColabPoolError(400, "缺少抢卡任务 id")
    now = util.now() if t is None else float(t)
    ts = round(now)
    owner = colab_pool_owner(pid) or ""
    actor = _actor_name(who) or owner

    if action == "try_now":
        from .. import agent as AG
        pstat = AG.provider_status(pid, t=now)
        need_try_provider(pstat)

    if action == "resume":
        is_pool_lease_frozen(pid, t=now)
    deps = _prefetch_board_deps_for_pool(pid, now) if action == "try_now" and not tid else None
    with DB.colab_write_tx(f"Colab 池抢卡 {action}") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
        pstate, grab = _pool_grab(row)
        if action == "try_now":
            _refresh_unsubmitted_task_targets(conn, pid, grab, _pool_effective_targets(row, grab), ts)
        if action == "try_now" and not tid:
            waiting_tasks = [x for x in grab["tasks"] if x.get("status") == "waiting" and x.get("targets") != []]
            plan = _queue_plan_in_conn(conn, pid, grab=grab, board_jobs=deps, now=now)
            task = next(iter(_ordered_intents(waiting_tasks, plan)), None)
        else:
            task = next((x for x in grab["tasks"] if str(x.get("id") or "") == tid), None)
        if task is None:
            raise ColabPoolError(404, "当前没有待抢卡任务" if action == "try_now" else f"找不到抢卡任务 {tid}")
        tid = str(task.get("id") or tid)
        st = str(task.get("status") or "")
        att = task.get("attempt") if isinstance(task.get("attempt"), dict) else None
        need_grab_control(conn, pid, action, task)

        if action == "pause":
            if st == "waiting":
                task.update(last_reason="manual_pause", last_err=None, next_retry_at=None)
            task["status"] = "paused"
            task["last_note"] = reason or "已人工暂停"
        elif action == "resume":
            task["status"] = "waiting"
            task["wait_since"] = now
            task["err_count"] = 0
            task["last_err"] = None
            task["last_reason"] = None
            task["next_retry_at"] = None
            task["matched_target"] = None
            task["last_note"] = "任务已恢复，整池仍冻结" if grab["lease_frozen"] else "已人工核对并恢复抢卡"
            if isinstance(task.get("job_id"), int):
                grab.get("suppressed_jobs", {}).pop(str(task["job_id"]), None)
            _schedule_colab_next_check(grab, _pool_effective_targets(row, grab), now, force_recalc=True)
        elif action == "cancel":
            task["status"] = "cancelled"
            task["done_at"] = ts
            task["last_note"] = "已取消"
            if isinstance(task.get("job_id"), int):
                grab.setdefault("suppressed_jobs", {})[str(task["job_id"])] = ts
        elif action == "reconcile":
            rec_op = f"rec-{secrets.token_hex(6)}"
            if st in ("submitting", "paused"):
                task["status"] = "needs_reconcile"
                task.pop("reconcile_warned", None)
                att_ref = att if isinstance(att, dict) else task.setdefault("attempt", {})
                att_ref["stage"] = "needs_reconcile"
                att_ref["reconcile_at"] = round(now, 3)
            task["reconcile_op_id"] = rec_op
            grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
            _queue_outbox_in_tx(
                grab, "sessions",
                {
                    "pool_id": pid,
                    "reason": "manual_reconcile",
                    "task_id": tid,
                    "attempt_op_id": att.get("op_id") if isinstance(att, Mapping) else None,
                },
                rec_op, now,
            )
            task["last_note"] = "正在确认是否已开卡"
        elif action == "try_now":
            _apply_grab_try_now_in_tx(row, grab, task, tid=tid, st=st, sent=_pending_submission(task), now=now, ts=ts)

        task["rev"] = int(task.get("rev") or 0) + 1
        task["updated_at"] = ts
        if action in ("pause", "cancel"):
            _schedule_colab_next_check(grab, _pool_effective_targets(row, grab), now)
        _save_grab_in_tx(conn, pid, pstate, grab, now)
        task_copy = copy.deepcopy(task)

    flush_pool_side_effects(pid, t=now)
    tick_res: dict[str, Any] | None = None
    if action == "try_now":
        tick_res = colab_grab_tick(pid, t=t, rng=rng)
        with DB.colab_read_conn() as rconn:
            r_row = rconn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone() if rconn is not None else None
        if r_row is not None:
            _, r_grab = _pool_grab(r_row)
            fresh = next((x for x in r_grab["tasks"] if str(x.get("id") or "") == tid), None)
            if fresh is not None:
                task_copy = copy.deepcopy(fresh)
    log_events([{"kind": "grab", "host": pid, "who": actor, "msg": f"{actor} 对 Colab 池 {pid} 抢卡任务 {tid} 执行 {action}"}], now)
    FG.notify_grab_wake()
    out: dict[str, Any] = {"ok": True, "pool_id": pid, "task": task_copy, "lease_frozen": bool(grab["lease_frozen"])}
    if tick_res is not None:
        out["dispatched"] = (tick_res.get("pools") or {}).get(pid, {}).get("dispatched") or []
    return out


def _need_cancel_release(conn, pid, grab, card, status, now, name, hid, iid, confirm, generation):
    if not card or confirm is not True or type(generation) is not int or not all((name, hid, iid)):
        raise ColabPoolError(409, "请核对原实例并确认取消重接后释卡")
    p = card.get("cancel_release") or card.get("recovery") or {}
    if (name, hid, iid, generation) != (card.get("session_name"), card.get("host_id"), card.get("instance_id"), p.get("generation")):
        raise ColabPoolError(409, "原实例或核验代次已变化，请刷新页面")
    if card.get("state") == "releasing" and card.get("cancel_release"):
        return
    if not verified_cancel(conn, pid, grab, card, now, status):
        raise ColabPoolError(409, "原实例或交付尚未核实，请刷新页面")


def _release_target(warm, name, hid):
    if name:
        return name, warm.get(name)
    return next(((key, card) for key, card in warm.items() if card.get("host_id") == hid), ("", None))


def need_warm_release(pid, grab, matched_sname, card, status, *, sname_in=None, hid_in=None, conn=None, now=None,
                      instance_id=None, confirm_recovery_cancel=False, recovery_generation=None):
    if confirm_recovery_cancel is not False or recovery_generation is not None or (card and card.get("cancel_release")):
        return _need_cancel_release(conn, pid, grab, card, status, now, sname_in, hid_in, instance_id,
                                    confirm_recovery_cancel, recovery_generation)
    if instance_id is not None and (not card or card.get("instance_id") != instance_id):
        raise ColabPoolError(409, "原实例已变化，请刷新页面")
    _need_idle_release(pid, grab, matched_sname, card, status, sname_in, hid_in)


def _need_idle_release(pid, grab, matched_sname, card, status, sname_in, hid_in):
    from .card_lifecycle import recovery_protected
    if card and recovery_protected(card):
        raise ColabPoolError(409, "保卡重接中，暂不能释卡")
    if card is None or not matched_sname or not is_pool_owned_session(matched_sname, grab, pool_id=pid):
        raise ColabPoolError(404, "找不到对应的受管热卡，可能已释放")
    if session_changes_blocked(status, grab, pid):
        raise ColabPoolError(409, "会话归属待核对，暂缓释放")
    if sname_in and hid_in:
        c_hid = str(card.get("host_id") or "").strip()
        if c_hid and c_hid != hid_in:
            raise ColabPoolError(409, f"热卡 {matched_sname} 的主机标识与请求不一致，请刷新页面后重试")
    st = str(card.get("state") or "")
    if st not in ("warm_idle", "releasing"):
        raise ColabPoolError(409, f"该热卡当前处于 {st} 状态，并非空闲待命；运行中任务请使用任务停单或释卡")


def release_warm_card(
    pool_id: str,
    *,
    session_name: str | None = None,
    host_id: str | None = None,
    instance_id: str | None = None,
    confirm_recovery_cancel: bool = False,
    recovery_generation: int | None = None,
    who: Actor | str | None,
    t: float | None = None,
) -> dict[str, Any]:
    """池主或池内管理员立即释放处于空闲待命（warm_idle）的受管热卡，复用唯一两阶段 _enter_releasing_in_tx。"""
    LS.need("立即释放 Colab 空闲热卡")
    ensure_migrated()
    pid = need_card_release(pool_id, who)
    sname_in = str(session_name or "").strip()
    hid_in = str(host_id or "").strip()
    if not sname_in and not hid_in:
        raise ColabPoolError(400, "缺少热卡 session_name 或 host_id")
    now = util.now() if t is None else float(t)
    owner = colab_pool_owner(pid) or ""
    actor = _actor_name(who) or owner
    events: list[dict[str, Any]] = []
    already_releasing = False
    stop_op: str | None = None
    matched_sname = ""

    with DB.colab_write_tx("立即释放 Colab 空闲热卡") as conn:
        _require_member_in_tx(conn, pid, who)
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
        pstate, grab = _pool_grab(row)
        matched_sname, card = _release_target(grab["warm_cards"], sname_in, hid_in)
        from .. import agent as AG
        need_warm_release(pid, grab, matched_sname, card, AG.provider_status(pid, t=now), sname_in=sname_in, hid_in=hid_in,
                          conn=conn, now=now, instance_id=instance_id, confirm_recovery_cancel=confirm_recovery_cancel,
                          recovery_generation=recovery_generation)
        assert card is not None
        st = card.get("state")
        if st == "releasing":
            already_releasing = True
            stop_op = str(card.get("stop_op_id") or "") or None
        else:
            stop_op = _enter_releasing_in_tx(
                pid, owner, matched_sname, card, grab, now, manual=True,
                reason=f"{actor} 手动立即释卡（省 CU）",
                events=events, recovery_generation=recovery_generation,
            )
            if recovery_generation is not None and not stop_op:
                raise ColabPoolError(409, "原实例保护已变化，请刷新页面")
            _save_grab_in_tx(conn, pid, pstate, grab, now)

    if not already_releasing:
        flush_pool_side_effects(pid, t=now)
        if events:
            log_events(events, now)
    return {
        "ok": True,
        "pool_id": pid,
        "session_name": matched_sname,
        "stop_op_id": stop_op,
        "already_releasing": already_releasing,
        "result_held": not already_releasing and not stop_op,
    }


MANUAL_SYNC_COOL_S = 15.0


def need_sync(pstat):
    if not pstat.get("online"):
        raise ColabPoolError(409, "本机供给端未连入，请先在池主本机启动守护或运行 labmon colab sync")


def request_provider_sync(
    pool_id: str,
    *,
    who: Actor | str | None,
    t: float | None = None,
) -> dict[str, Any]:
    """池主一键通知本机供给端立即同步 CU 余额与在线会话列表（走白名单 sessions + usage 指令，带 15s 防连刷节流）。"""
    LS.need("同步 Colab 池余额与会话")
    ensure_migrated()
    pid = need_pool_owner(pool_id, who)
    now = util.now() if t is None else float(t)
    actor = _actor_name(who) or (colab_pool_owner(pid) or "")

    from .. import agent as AG
    pstat = AG.provider_status(pid, t=now)
    need_sync(pstat)
    ops: list[str] = []
    throttled = False
    with DB.colab_write_tx("下发 Colab 池供给端即时同步指令") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
        pstate, grab = _pool_grab(row)
        last_at = grab.get("last_manual_sync_at")
        if isinstance(last_at, (int, float)) and (now - float(last_at)) < MANUAL_SYNC_COOL_S:
            throttled = True
        else:
            grab["last_manual_sync_at"] = round(now, 3)
            grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
            sess_op = f"sync-s-{secrets.token_hex(5)}"
            usage_op = f"sync-u-{secrets.token_hex(5)}"
            _queue_outbox_in_tx(grab, "sessions", {"pool_id": pid, "reason": "manual_sync"}, sess_op, now)
            _queue_outbox_in_tx(grab, "usage", {"pool_id": pid, "reason": "manual_sync"}, usage_op, now)
            _save_grab_in_tx(conn, pid, pstate, grab, now)
            ops = [sess_op, usage_op]

    if not throttled:
        flush_pool_side_effects(pid, t=now)
        log_events([{"kind": "grab", "host": pid, "who": actor, "msg": f"{actor} 触发 Colab 池 {pid} 供给端立即同步余额与会话"}], now)
    return {
        "ok": True,
        "pool_id": pid,
        "ops": ops,
        "throttled": throttled,
        "msg": "同步请求刚刚已发出，请稍候刷新" if throttled else "已通知本机供给端立即同步余额与会话",
    }
