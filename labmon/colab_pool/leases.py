"""热卡冷启、在线复用、执行同步与租约重置。"""
from __future__ import annotations

import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Callable, Mapping, cast

from ..i18n import notice
from .. import colab_cli as CC
from .. import lease as LS
from .. import projects as PJ
from .. import store as DB
from .. import util
from ..records import log_events

from . import drive_plan as DP
from .card_lifecycle import START_FIELDS, pending_cancel, transition
from . import dispatch_queue, recovery, sync
from .slot_reap import (
    LeaseBatch, cleaned_slot_replay, completed_acks, lease_reports as _lease_reports,
    lease_snapshot, remember_completion, safe_failure as _safe_failure,
)
from .schedule import _QueueRound, fits_lifetime, packing_history, packing_room, refine_adopted_birth, session_born_at
from ..colab_vm_guard import DRIVE_KEYS
from .attempts import (
    attempt_origin, start_excluded, record_stage, unstarted_job, settle_unstarted, confirm_cleanup, _worker_terminal, capture_attempt_tail, finish_cleanup,
    _mark_card_resetting_in_tx, _check_pool_capacity_in_tx, _enter_releasing_in_tx, _expire_stale_leases_committed,
    _extract_ephemeral_job_log, _save_tail_in_tx, _is_project_archived, _job_matches_card,
    _warm_jobs_in_conn, _job_schedulable_in_conn, _prefetch_board_deps_for_pool,
    _record_attempt_finish_in_tx, _replaceable_grab_task_ids_for_job, _require_project_active,
    _row_to_sched_job, _set_attempt_kill_stage_in_tx, _update_attempt_meta_in_tx,
)
from .billing import (
    record_compute_end, _effective_job_limits, _pool_defaults_in_conn, _reserve_cu_check_in_conn, _resolve_effective_cu_rate,
)
from .ownership import is_colab_pool_id
from .model import (
    GRAB_TERMINAL, stop_kind, effective_idle_release_s, web_binding, web_sample_ready, reconciled_sessions, session_conflict,
    rollback_instance, idle_session, session_changes_blocked, _pool_effective_targets, _session_matches_targets, job_targets, queued_targets, _grab_already_delivered, _is_cpu_only_hints, INFLIGHT_GRAB_STATES,
    slot_resources, card_slots, slot_items, remove_cleaned_slot, _card_submitter, ColabPoolError, GRAB_LAUNCH_GRACE_S, _ACCEL_CANON, _json_dumps, _json_loads_dict, _mapping_or_empty,
    _new_host_id_for_session, _norm_colab_grab, _provider_row,
    _queue_cancel_in_tx, _queue_outbox_in_tx, _record_processed_op, _save_grab_in_tx, canonical_pool_id,
    colab_pool_owner, lease_work_dir, is_pool_owned_session,
)
from .pools import _POOL_SELECT, _is_member_in_conn, _pool_grab, _require_member_in_tx, ensure_migrated
from .guard import (
    _card_matches_pool_lease_identity, _online_pool_agent_host, _occupied_identities, _sync_lease_scope_aid,
    can_restart_idle, had_idle_agent, refresh_idle_agent, _recovery_owned,
    accepts_submitter, may_have_started, recover_idle_holds_in_tx, release_permit, reset_requests_release,
    freeze_card, _vm_stopping, hold_expired_result, reconcile_guard_report_in_tx, rescue_notice, result_release_decision, supply_blocked,
)
from .model import _notify_colab_grab
from .provider import launch_probe_allowed, launch_unstarted, _ensure_lease_owner_checked_in_tx, flush_pool_side_effects, is_pool_dispatch_frozen, is_pool_lease_frozen


def _superseded_grabs(
    grab: dict[str, Any],
    exclude_task_ids: set[str] | frozenset[str],
    jid: int,
) -> list[dict[str, Any]]:
    # 排除已在 exclude_task_ids 中的当前完成任务，避免正常抢卡成功被误写 cancel_requested/absorbed_by_session
    replaced_tasks = [
        gt for gt in (grab.get("tasks") or [])
        if isinstance(gt, dict)
        and gt.get("job_id") == jid
        and gt.get("status") not in GRAB_TERMINAL
        and str(gt.get("id") or "") not in exclude_task_ids
    ]
    return replaced_tasks


def _absorb_grabs_in_tx(
    grab: dict[str, Any],
    now: float,
    replaced_tasks: list[dict[str, Any]],
    sname: str,
    unpolled_replaceable: set[str],
    *,
    online: bool,
) -> None:
    """接手后撤销旧抢卡。已投递的请求只标记当前尝试，等待迟到回执。"""
    ts = round(now)
    for gt in replaced_tasks:
        gt_id = str(gt.get("id") or "")
        st = gt.get("status")
        if st in ("waiting", "paused", "tripped"):
            gt["status"] = "cancelled"
            gt["done_at"] = ts
            gt["updated_at"] = ts
            gt["rev"] = int(gt.get("rev") or 0) + 1
            gt["last_note"] = f"已由在线热卡 {sname} 原地复用接手，自动取消抢卡意图" if online else f"已收编改绑热卡 {sname}，自动取消抢卡意图"
        elif st in ("submitting", "running"):
            att_old = gt.get("attempt") if isinstance(gt.get("attempt"), dict) else None
            old_op_id = str(att_old.get("op_id") or "").strip() if att_old else ""
            if old_op_id:
                _queue_cancel_in_tx(grab, old_op_id)
            if gt_id in unpolled_replaceable:
                # 尚未投递且已原子作废：直接终态 cancelled 彻底释放原占槽，不再残留 submitting 重复占槽
                gt["status"] = "cancelled"
                gt["done_at"] = ts
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["absorbed_by_session"] = sname
                gt["last_note"] = f"任务已由在线热卡 {sname} 接手，未投递旧 new 已原子撤销" if online else f"任务已改绑热卡 {sname}，未领取旧 new 已原子撤销"
                if att_old is not None:
                    att_old["submit_sent"] = False
                    att_old["refused"] = True
                    att_old["cancel_requested"] = True
            else:
                # 已投递/在途：将 cancel_requested 绑定到当前具体尝试 attempt，等待迟到回执收敛
                gt["cancel_requested"] = True
                gt["cancel_op_id"] = old_op_id or None
                gt["absorbed_by_session"] = sname
                gt["updated_at"] = ts
                gt["rev"] = int(gt.get("rev") or 0) + 1
                gt["last_note"] = f"任务已由现有实例 {sname} 接手，若原申请开出卡会自动转交或释放"
                if att_old is not None:
                    att_old["cancel_requested"] = True


def _add_lease_limits(meta: dict[str, Any], rate: float | None, timeout: float | None, max_cu: float | None) -> None:
    if rate is not None:
        meta["cu_rate"] = rate
    if timeout is not None:
        meta["timeout_min"] = timeout
    if max_cu is not None:
        meta["max_cu"] = max_cu


@dataclass(frozen=True)
class _Launch:
    """一次冷启的固定身份和限额，预留与发件箱必须使用同一组值。"""

    pid: str
    sname: str
    hid: str
    iid: str
    aid: str
    jid: int
    submitted_by: str
    op_id: str
    timeout_min: float | None
    max_cu: float | None
    lease_gen: int = 1


def _reserve_launch_slot_in_tx(
    conn: sqlite3.Connection,
    launch: _Launch,
    card: dict[str, Any],
    now: float,
    job: dict[str, Any],
    res_cu: float,
    reuse_lid: str | None,
) -> str:
    """先绑定实例和预留额度，待上线后才创建执行尝试。"""
    raw_res_acc = str(card.get("accel") or "").strip()
    res_acc = _ACCEL_CANON.get(raw_res_acc.lower(), raw_res_acc) if raw_res_acc else ""
    cu_r, cu_src = _resolve_effective_cu_rate(res_acc or card.get("accel"))
    res_meta_d: dict[str, Any] = {
        "session_name": launch.sname, "reserved_job_id": launch.jid, "launch_op_id": launch.op_id, "reserved": True,
        "cu_rate_source": cu_src, "reserved_attempt_id": launch.aid, "lease_gen": launch.lease_gen,
        "endpoint": card.get("endpoint"), "prev_instance_id": card.get("instance_id"),
    }
    if res_acc:
        res_meta_d["accel"] = res_acc
    _add_lease_limits(res_meta_d, cu_r, launch.timeout_min, launch.max_cu)
    if res_cu > 0.0:
        res_meta_d["reserved_cu"] = res_cu
    res_meta_d["drive_plan"] = job["drive_plan"]
    res_meta = _json_dumps(res_meta_d)
    if reuse_lid is not None:
        lid = reuse_lid
        conn.execute(
            "UPDATE colab_leases SET project = ?, instance_id = ?, holder = ?, heartbeat_at = ?, meta_json = ? "
            "WHERE lease_id = ? AND state = 'active'",
            (job["project"], launch.iid, launch.submitted_by, now, res_meta, lid),
        )
    else:
        lid = f"lease-{uuid.uuid4().hex[:12]}"
        conn.execute(
            "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, instance_id, holder, state, acquired_at, heartbeat_at, meta_json) "
            "VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, 'active', ?, ?, ?)",
            (lid, launch.pid, job["project"], launch.hid, launch.iid, launch.submitted_by, now, now, res_meta),
        )
    return lid


def _execution_copy(job):
    """队列保留原文，仅把继承的资源提示补到 worker 执行副本。"""
    from ..worker.pure import inject_tail_hint, job_body
    line, hints = job["line"], job["hints"]
    cmd = line.partition("|")[2]
    is_cpu = _is_cpu_only_hints(hints)
    if is_cpu:
        line = inject_tail_hint(line, "gpus", "0")
    elif hints.get("gpu"):
        line = inject_tail_hint(line, "gpu", hints["gpu"])
    elif job_body(cmd) == cmd:
        # 无尾注释时也要隔离普通 worker 的旧行内解析。
        line = inject_tail_hint(line, "gpus", "1")
    # Drive 解压切换工作目录时用 cmd 重建清单，两份必须一致。
    return {"line": line, "cmd": line.partition("|")[2].strip(), "is_cpu_only": is_cpu}


def _enqueue_worker_launch_in_tx(
    conn: sqlite3.Connection,
    launch: _Launch,
    grab: dict[str, Any],
    card: dict[str, Any],
    now: float,
    job: dict[str, Any],
    lid: str,
    idle_s: int,
) -> None:
    data_root = f"/tmp/labmon/{launch.hid}/{launch.iid}"
    jobs_name = str(job["jobs_name"] or "jobs.txt").strip().lstrip("/")
    # 看门狗用实例档位复核纯 CPU 任务，缺失的档位不能补成 CPU。
    accel = str(card.get("accel") or "").strip()
    payload = {
        "pool_id": launch.pid,
        "guard_version": 1,
        "origin_op_id": card.get("origin_op_id"),
        "endpoint": card.get("endpoint"),
        "session_name": launch.sname,
        "host_id": launch.hid,
        "instance_id": launch.iid,
        "lease_id": lid,
        "lease_gen": launch.lease_gen,
        "lease_dir": f"/tmp/labmon/leases/{launch.aid}",
        "require_drive_sync": card["require_drive_sync"], "sync_mode": card["sync_mode"],
        "project": job["project"],
        "jobs_name": job["jobs_name"],
        "job_name": job["job_name"],
        "job_id": launch.jid,
        "attempt_id": launch.aid,
        **_execution_copy(job),
        "par": int(job.get("par") or 1),
        "accel": accel,
        "high_mem": bool(card.get("high_mem")),
        "idle_release_s": effective_idle_release_s(card, idle_s),
        "submitted_by": launch.submitted_by,
        "adopted": bool(card.get("adopted")), "attach_by": card.get("attach_by", "name"),
        "data_root": data_root,
        "worker_home": f"{data_root}/labmon",
        "local_dir": f"{data_root}/local",
        # 统一冷启首单与热复用单的租约目录布局（/tmp/labmon/leases/<attempt_id>/{work,out,ckpt}），复位清理目录与实际工作目录严格一致
        "root": lease_work_dir(launch.aid),
        "work_dir": lease_work_dir(launch.aid),
        "out_dir": f"/tmp/labmon/leases/{launch.aid}/out",
        "ckpt_dir": f"/tmp/labmon/leases/{launch.aid}/ckpt",
        "jobs_file": f"{lease_work_dir(launch.aid)}/{jobs_name}",
        **({"timeout_min": launch.timeout_min, "task_deadline_s": round(float(launch.timeout_min) * 60.0 + 30.0, 1)} if launch.timeout_min is not None else {}),
        **({"max_cu": launch.max_cu} if launch.max_cu is not None else {}),
    }
    if card.get("prev_instance_id"):
        payload["prev_instance_id"] = card["prev_instance_id"]
    if card["sync_mode"] == "auto":
        card["prepared_launch"] = payload
        return
    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
    _queue_outbox_in_tx(grab, "launch_worker", payload, launch.op_id, now)


def _recheck_warm_job(conn, pid, grab, card, jid, now, board_jobs, history, context):
    """只重读选中行。复核成员、清单、依赖和卡，预算留给各预约路径按实际增量终检。"""
    return _job_schedulable_in_conn(
        conn, pid, jid, grab=grab, card=card, now=now, board_jobs=board_jobs, history=history,
        check_cu_budget=False, include_inflight_grabs=False, context=context)


def _cold_launch_allowed(conn, pid, grab, card, provider, now):
    if grab.get("lease_frozen") or not (provider["online"] and provider["reconciled"]) or card.get("recovery"):
        return False
    if card.get("state") != "warm_idle" or any(map(card.get, ("attempt_id", "cancel_prepare", "append_cancel"))):
        return False
    if not had_idle_agent(card):
        name = card["session_name"]
        if not web_binding(name, card):
            return True
        # 首次收编时清单尚无本地实例号。一旦有旧绑定，同样要验证已空闲。
        item = (reconciled_sessions(provider, grab["warm_cards"]) or {}).get(name)
        if not item or item.get("local_busy"):
            return False
        if not item.get("instance_id"):
            return True
    return can_restart_idle(pid, grab, card, provider, _occupied_identities(conn, pid), now)


def _begin_cold_launch(card, sname):
    for field in (*CC.probe_fields({}), "launch_lost_count", "probe_error_count", "last_probe_error", "last_probe_error_at"):
        card.pop(field, None)
    for key in list(card):
        if key.startswith("launch_probe_") or key in ("launch_claimed", "launch_retry", "launch_control_gen", "launch_unverified"):
            card.pop(key)
    if web_binding(sname, card) and card.get("instance_id"):
        card["prev_instance_id"] = card["instance_id"]
    card.pop("agent_launched", None)


def _reserve_warm_card_launch_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    job: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    fresh: bool = False,
    context: _QueueRound | None = None,
    board_jobs=None, history=None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """阶段 A：独占签发空转预留租约（全新 instance_id + 仅对未投递且可原子撤销的旧抢卡释放占槽 + 不污染正常完成任务，P0-V01/P0-V04/P1-N01/P2-N01）。"""
    from .. import agent as AG
    sname = str(card["session_name"])
    hid = str(card.get("host_id") or _new_host_id_for_session(sname))
    if _vm_stopping(card) or not is_pool_owned_session(sname, grab, pool_id=pid) or result_release_decision(card, now=now) != "allow":
        return {"bound": False, "reason": "未确认归属或结果尚未交付"}
    # 每次热卡启动/复用任务无条件分配全新唯一 instance_id，彻底隔离前任 Agent 令牌、旧 sync 与旧保活回执
    iid = f"inst-{secrets.token_hex(6)}"
    aid = f"att-{uuid.uuid4().hex[:12]}"
    jid = int(job["job_id"])
    if context:
        checked = _recheck_warm_job(conn, pid, grab, card, jid, now, board_jobs, history, context)
        if not checked:
            return {"bound": False, "reason": "任务不再满足调度条件"}
        job = checked
    sub = str(job["submitted_by"] or colab_pool_owner(pid) or "")

    pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    if not _session_matches_targets(card, queued_targets(conn, pid, jid, _pool_effective_targets(pool, grab))):
        return {"bound": False}
    replaced_tasks = _superseded_grabs(grab, exclude_task_ids, jid)
    prov_st = AG.provider_status(pid, t=now)
    if not _cold_launch_allowed(conn, pid, grab, card, prov_st, now):
        return {"bound": False, "reason": "供给端未完成对账"}
    prov_inflight = frozenset(str(x) for x in (prov_st.get("inflight_ops") or []) if x)
    # 仅允许对明确未投递、不在 inflight_ops 且可原子撤销的旧抢卡释放原占槽；已投递/在途抢卡必须继续计入并发容量
    unpolled_replaceable: set[str] = set()
    for gt in replaced_tasks:
        gt_id = str(gt.get("id") or "")
        st = gt.get("status")
        if st in ("submitting", "running"):
            if not _grab_already_delivered(pid, gt, prov_inflight) and gt_id:
                unpolled_replaceable.add(gt_id)
    excl_tids = set(exclude_task_ids) | unpolled_replaceable
    try:
        _max_c, reuse_lid = _check_pool_capacity_in_tx(
            conn, pid, hid, now,
            allow_upgrade_idle_host=True,
            grab=grab,
            exclude_task_ids=excl_tids,
        )
    except ColabPoolError as exc:
        return {"bound": False, "capacity_full": True, "reason": exc.msg}

    if not _job_matches_card(job, card, now, fresh=fresh):
        return {"bound": False, "card_mismatch": True, "reason": "热卡规格不兼容或剩余寿命不足"}

    def_tm, def_cu, idle_s = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(job.get("hints"), default_timeout_min=def_tm, default_max_cu=def_cu)
    cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(
        conn, pid, max_cu_v, now, submitted_by=sub, grab=grab, exclude_attempt_id=aid, exclude_task_ids=excl_tids,
        budget=context.budget if context else None,
    )
    if not cu_ok:
        return {"bound": False, "budget_blocked": True, "reason": cu_why}

    op_id = f"launch-{secrets.token_hex(6)}"
    plan = DP.plan_for(job, DP.policy(conn, pid, now))
    if plan is None:
        return {"bound": False, "reason": job["drive_block_reason"]}
    job["drive_plan"] = plan
    launch = _Launch(pid, sname, hid, iid, aid, jid, sub, op_id, eff_tm, max_cu_v)
    lid = _reserve_launch_slot_in_tx(conn, launch, card, now, job, res_cu, reuse_lid)

    _begin_cold_launch(card, sname)
    card.update(
        host_id=hid,
        instance_id=iid,
        lease_id=lid,
        lease_gen=launch.lease_gen,
        state="launching",
        idle_since=None,
        job_id=jid,
        attempt_id=aid,
        project=job["project"],
        submitted_by=sub,
        jobs_name=job["jobs_name"],
        job_name=job["job_name"],
        assigned_at=round(now, 3),
        launch_op_id=op_id,
        vm_launch_op_id=op_id,
        vm_init_attempt_id=aid,
        launch_deadline=round(now + GRAB_LAUNCH_GRACE_S, 3),
        process_started=False,
        warm_agent_ready=False,
        pending_job={
            "fresh": fresh,
            "prev_instance_id": card.get("instance_id"),
            "job_id": jid,
            "queue_id": int(job["queue_id"]),
            "project": job["project"],
            "jobs_name": job["jobs_name"],
            "job_name": job["job_name"],
            "line": job["line"],
            "cmd": job["cmd"],
            "submitted_by": sub,
            "attempt_id": aid,
            "lease_id": lid,
            "lease_gen": launch.lease_gen,
            "est_min": job.get("est_min"),
            "cut_min": job.get("cut_min"),
            "timeout_min": eff_tm,
            "max_cu": max_cu_v,
            "par": int(job.get("par") or 1),
        },
    )

    _absorb_grabs_in_tx(grab, now, replaced_tasks, sname, unpolled_replaceable, online=False)

    DP.reserve(card, plan, now, hot=False, conn=conn, pid=pid)
    _enqueue_worker_launch_in_tx(conn, launch, grab, card, now, job, lid, idle_s)
    if context:
        context.bound(grab, jid, hid, res_cu, launching=True)
    return {
        "bound": True,
        "launching": True,
        "session_name": sname,
        "host_id": hid,
        "instance_id": iid,
        "attempt_id": aid,
        "lease_id": lid,
        "launch_op_id": op_id,
    }


@dataclass(frozen=True)
class _Attempt:
    """任务与物理实例的执行绑定，冷启和在线复用共用同一落库路径。"""

    pool_id: str
    attempt_id: str
    job_id: int
    project: str
    jobs_name: str
    job_name: str
    host_id: str
    instance_id: str | None
    submitted_by: str


def _claim_queued_job_in_tx(conn: sqlite3.Connection, aid: str, hid: str, jid: int, now: float) -> bool:
    cur = conn.execute(
        "UPDATE colab_jobs SET status = 'running', requeue_on_stop = 0, current_attempt_id = ?, "
        "last_host = ?, rc = NULL, start_ts = ?, end_ts = NULL, "
        "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
        "WHERE job_id = ? AND status = 'queued'",
        (aid, hid, now, now, jid),
    )
    return cur.rowcount == 1


def _bind_active_attempt_in_tx(
    conn: sqlite3.Connection,
    attempt: _Attempt,
    now: float,
    meta: dict[str, Any],
    reuse_lid: str | None,
    new_lid: str | None,
    *, append_to: str | None = None,
) -> str:
    lid = append_to or reuse_lid or new_lid or f"lease-{uuid.uuid4().hex[:12]}"
    active_meta = _json_dumps(dict(meta, **attempt_origin(attempt.job_id, lid)))
    conn.execute(
        "INSERT INTO colab_attempts(attempt_id, job_id, pool_id, project, jobs_name, job_name, "
        "host_id, instance_id, submitted_by, status, start_ts, meta_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
        (attempt.attempt_id, attempt.job_id, attempt.pool_id, attempt.project, attempt.jobs_name, attempt.job_name, attempt.host_id, attempt.instance_id, attempt.submitted_by, now, active_meta),
    )
    if append_to:
        return append_to
    if reuse_lid is not None:
        conn.execute(
            "UPDATE colab_leases SET project = ?, job_id = ?, attempt_id = ?, instance_id = COALESCE(?, instance_id), "
            "holder = ?, heartbeat_at = ?, meta_json = ? WHERE lease_id = ? AND state = 'active'",
            (attempt.project, attempt.job_id, attempt.attempt_id, attempt.instance_id, attempt.submitted_by, now, active_meta, lid),
        )
    else:
        conn.execute(
            "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
            "instance_id, holder, state, acquired_at, heartbeat_at, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)",
            (lid, attempt.pool_id, attempt.project, attempt.job_id, attempt.attempt_id, attempt.host_id, attempt.instance_id, attempt.submitted_by, now, now, active_meta),
        )
    return lid


def _bind_launched_attempt_in_tx(
    conn: sqlite3.Connection,
    attempt: _Attempt,
    card: dict[str, Any],
    now: float,
    sname: str,
    op_id: str,
    pj: Mapping[str, Any],
    eff_tm: float | None,
    max_cu_v: float | None,
    reuse_lid: str | None,
) -> str:
    raw_card_acc = str(card.get("accel") or "").strip()
    card_acc = _ACCEL_CANON.get(raw_card_acc.lower(), raw_card_acc) if raw_card_acc else ""
    cu_r, cu_src = _resolve_effective_cu_rate(card_acc or card.get("accel"))
    att_meta_d: dict[str, Any] = {
        "session_name": sname,
        "launch_op_id": op_id,
        "lease_gen": int(pj.get("lease_gen") or card.get("lease_gen") or 1),
        "work_dir": lease_work_dir(attempt.attempt_id),
        "cu_rate_source": cu_src,
    }
    if card_acc:
        att_meta_d["accel"] = card_acc
    _add_lease_limits(att_meta_d, cu_r, eff_tm, max_cu_v)
    if max_cu_v is not None:
        att_meta_d["reserved_cu"] = round(max_cu_v, 4)
    if reuse_lid:
        raw = conn.execute("SELECT meta_json FROM colab_leases WHERE lease_id=?", (reuse_lid,)).fetchone()
        if raw and (plan := _json_loads_dict(raw[0]).get("drive_plan")):
            att_meta_d["drive_plan"] = plan
    att_meta_d.update(slot_resources(pj["hints"]))
    return _bind_active_attempt_in_tx(conn, attempt, now, att_meta_d, reuse_lid, None)


def _commit_launching_card_running_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    sname: str,
    card: dict[str, Any],
    grab: dict[str, Any],
    op_id: str,
    now: float,
    ep_rec: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """阶段 B 单事务原子提交：按精确 job_id + launch_op_id + instance_id 校验并同事务提交 job=running、attempt、lease、card=busy 与 processed_ops（P0-01/P1-N01/P1-N02）。"""
    ts = round(now)
    hid = str(card.get("host_id") or "")
    iid = str(card.get("instance_id") or "") or None
    if card.get("drive_stage") == "preparing":
        return {"launched": False, "aborted": True, "reason": "尚未完成输入准备"}
    pj = card.get("pending_job") if isinstance(card.get("pending_job"), Mapping) else None
    if not isinstance(pj, Mapping) or not isinstance(pj.get("job_id"), int):
        return {"launched": False, "aborted": True, "reason": "缺少启动预留任务信息", "session_name": sname}

    card.pop("launch_probe_pending", None)
    refine_adopted_birth(card, session_born_at(ep_rec or {}, now))
    jid = int(pj["job_id"])
    aid = str(pj.get("attempt_id") or f"att-{uuid.uuid4().hex[:12]}")
    sub = _card_submitter(card) or owner
    proj = str(pj.get("project") or "")
    jobs_name = str(pj.get("jobs_name") or "")
    job_name = str(pj.get("job_name") or "")

    # 幂等恢复：若前一次已创建同 attempt_id（如崩溃重放），直接修复 card=busy 绝不误走失败回滚
    existing_att = conn.execute(
        "SELECT submitted_by FROM colab_attempts WHERE attempt_id = ?",
        (aid,),
    ).fetchone()
    if existing_att is not None:
        lrow = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (aid,)).fetchone()
        card["state"] = "busy"
        card.pop("recovery_keep", None)
        if card.get("sync_mode") == "auto":
            card["drive_stage"] = "running"
        card["submitted_by"] = existing_att[0] or sub
        card["attempt_id"] = aid
        # 进入 busy 时保留完整三元组 (instance_id, launch_op_id, attempt_id) 供保活强绑定校验
        card["launch_op_id"] = op_id
        card.pop("pending_job", None)
        card.pop("launch_deadline", None)
        card.pop("launch_probe_next_at", None)
        card.pop("process_started", None)
        out_idem = {
            "launched": True, "session_name": sname, "host_id": hid, "instance_id": iid,
            "attempt_id": aid, "lease_id": str(lrow[0]) if lrow else None, "job_id": jid,
            "job_name": job_name, "idempotent_recovered": True,
        }
        _queue_cancel_in_tx(grab, op_id)
        card.pop("unstarted_count", None)
        _record_processed_op(grab, op_id, "launch_worker", out_idem, ts)
        return out_idem

    # 严格按精确 job_id 校验（绝不按 (project, jobs_name, job_name) 重查防同名删建错绑）
    jrow = conn.execute(
        "SELECT job_id, submitted_by, status, hints_json FROM colab_jobs WHERE job_id = ? AND pool_id = ?",
        (jid, pid),
    ).fetchone()
    j_hints = _json_loads_dict(jrow[3]) if jrow is not None else {}
    def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(j_hints, default_timeout_min=def_tm, default_max_cu=def_cu)
    if pj.get("timeout_min") is not None:
        eff_tm = float(pj["timeout_min"])
    if pj.get("max_cu") is not None:
        max_cu_v = float(pj["max_cu"])
    abort_why: str | None = None
    if jrow is None:
        abort_why = f"预留任务 job_id={jid} 已不存在"
    elif str(jrow[2]) != "queued":
        abort_why = f"预留任务 job_id={jid} 当前状态为 {jrow[2]}，不能启动"
    elif _is_project_archived(proj):
        abort_why = f"项目 {proj} 已归档"
    elif sub and not _is_member_in_conn(conn, pid, sub):
        abort_why = f"提交者 {sub} 已不在池 {pid} 中"

    reuse_lid: str | None = None
    if abort_why is None:
        try:
            _max_c, reuse_lid = _check_pool_capacity_in_tx(
                conn, pid, hid, now,
                allow_upgrade_idle_host=True,
                expected_launch_op_id=op_id, grab=grab,
            )
        except ColabPoolError as exc:
            abort_why = exc.msg

    if abort_why is not None:
        conn.execute(
            "UPDATE colab_leases SET state = 'released', released_at = COALESCE(released_at, ?) "
            "WHERE pool_id = ? AND host_id = ? AND job_id IS NULL AND state = 'active'",
            (now, pid, hid),
        )
        card["state"] = "warm_idle"
        refresh_idle_agent(card, now)
        card["idle_since"] = float(card.get("first_idle_at") or card.get("created_at") or now)
        card["job_id"] = None
        card["attempt_id"] = None
        card.pop("pending_job", None)
        card.pop("launch_deadline", None)
        card.pop("launch_op_id", None)
        card.pop("process_started", None)
        out_ab = {"launched": False, "aborted": True, "reason": abort_why, "session_name": sname, "host_id": hid, "instance_id": iid}
        _record_processed_op(grab, op_id, "launch_worker", out_ab, ts)
        return out_ab

    if not _claim_queued_job_in_tx(conn, aid, hid, jid, now):
        return {"launched": False, "aborted": True, "reason": "任务状态已变更", "session_name": sname}

    attempt = _Attempt(pid, aid, jid, proj, jobs_name, job_name, hid, iid, sub)
    lid = _bind_launched_attempt_in_tx(conn, attempt, card, now, sname, op_id, dict(pj, hints=j_hints), eff_tm, max_cu_v, reuse_lid)

    card["state"] = "busy"
    card.pop("recovery_keep", None)
    card.pop("hold_from", None)
    card.pop("reconcile_reason", None)
    if card.get("sync_mode") == "auto":
        card["drive_stage"] = "running"
    card["submitted_by"] = sub
    card["attempt_id"] = aid
    card["lease_id"] = lid
    card["agent_launched"] = True
    card["warm_agent_ready"] = True
    card["vm_launch_op_id"] = str(card.get("vm_launch_op_id") or op_id)
    card["vm_init_attempt_id"] = str(card.get("vm_init_attempt_id") or aid)
    # 进入 busy 时保留完整三元组 (instance_id, launch_op_id, attempt_id)，回收 warm_idle/进入 releasing 时才清除
    card["launch_op_id"] = op_id
    card.pop("unstarted_count", None)
    card["launch_fail_count"] = 0
    card.pop("pending_job", None)
    card.pop("launch_deadline", None)
    card.pop("launch_probe_next_at", None)
    card.pop("process_started", None)
    # 若 Agent 已率先经 sync 上线而 Provider 的 launch_worker ACK 丢失，同事务撤销已完成 launch_op_id 防队头保序空等重投窗口
    if op_id:
        _queue_cancel_in_tx(grab, op_id)
    out_ok = {
        "launched": True,
        "session_name": sname,
        "host_id": hid,
        "instance_id": iid,
        "attempt_id": aid,
        "lease_id": lid,
        "job_id": jid,
        "job_name": job_name,
    }
    _record_processed_op(grab, op_id, "launch_worker", out_ok, ts)
    return out_ok


def _ephemeral_matches_launch_card(ep_rec: Mapping[str, Any] | None, card: Mapping[str, Any]) -> bool:
    """铁律 2 唯一跨存储启动凭证校验：严格要求 synced_once=True、instance_id 匹配且 expected_launch_op_id == card["launch_op_id"]（P0-Q04）。"""
    if not isinstance(ep_rec, Mapping) or not bool(ep_rec.get("synced_once")):
        return False
    c_iid = str(card.get("instance_id") or "").strip()
    if c_iid and str(ep_rec.get("instance_id") or "").strip() != c_iid:
        return False
    c_lop = str(card.get("launch_op_id") or "").strip()
    e_lop = str(ep_rec.get("expected_launch_op_id") or "").strip()
    return bool(c_lop and e_lop and e_lop == c_lop)


def launch_proved(pid, card, body, now):
    gen = body.get("control_gen")
    return (type(gen) is int and gen > 0 and type(card.get("launch_control_gen")) is int
            and gen == card["launch_control_gen"] and body.get("error_kind") == "lost"
            and body.get("pool_id") == pid and body.get("reconciled") is True and body.get("ok") is False
            and type(body.get("launch_probe_seq")) is int and body["launch_probe_seq"] > 0
            and type(body.get("launch_retry")) is int and body["launch_retry"] == card.get("launch_retry")
            and launch_unstarted(body, card) and _original_launch(card, body, now))


def _original_launch(card, body, now):
    keys = ("host_id", "instance_id", "endpoint", "session_name")
    return (launch_probe_allowed(card, now, settling=True)
            and all(body.get(k) and body[k] == card.get(k) for k in keys)
            and body.get("op_id") == card["launch_op_id"] == card.get("vm_launch_op_id")
            and card.get("attempt_id") == card.get("vm_init_attempt_id")
            and not any(card.get(k) for k in ("launch_unverified", "missing_since")))


def _launch_channel_clear(pid, card, rec):
    from .. import agent, ephemeral
    blocked = ("released", "revoked", "token_revoked", "stop_by", "stop_at", "jobs", "lost_jobs", "unmatched_running",
               "attempt_id", "pool_job_id", "pool_lease", "lease_id", "active_slots", "active_attempt_ids")
    return (isinstance(rec, dict) and ephemeral._is_agent_rec(rec) and rec.get("synced_once") is False and rec.get("colab_pool") == pid
            and rec.get("expected_launch_op_id") == card["launch_op_id"] and rec.get("state") in ("online", "down")
            and all(rec.get(k) == card.get(k) for k in ("host_id", "instance_id", "project"))
            and not any(rec.get(k) for k in blocked) and not _vm_stopping(card, rec)
            and not any(g.get("mem_used") for g in rec.get("gpus") or ())
            and not ephemeral._channel_blocked(agent._chan(card["host_id"]), card["instance_id"]))


def _launch_session_clear(pid, grab, card, now):
    """只有暂缺可用观察、切主或其他操作在途返回 None。原会话冲突直接拒绝。"""
    from .. import agent
    name, oid = card["session_name"], card["launch_op_id"]
    if not _recovery_owned(name, card, grab, pid):
        return False
    status = agent.provider_status(pid, t=now, strict_read=True)
    inflight = set(status.get("inflight_ops") or ())
    # 清单尚未对账时也不能忽略原卡已出现的执行或身份冲突。
    if launch_conflict(card, status.get("sessions") or ()):
        return False
    if not web_sample_ready(pid, grab, status):
        return None
    live = reconciled_sessions(status, grab["warm_cards"]) or {}
    idle = _original_session(card, live.get(name, {}), oid in inflight)
    if idle is not True:
        return idle
    if (not LS.primary() or grab.get("lease_frozen") or grab.get("lease_owner") != LS.ident()
            or inflight - {oid} or session_changes_blocked(status, grab, pid)):
        return None
    return True


def launch_conflict(card, sessions):
    """原端点或原名称一旦出现竞争证据，后续空闲清单不能让旧证明重新生效。"""
    for item in sessions:
        if not isinstance(item, Mapping):
            continue
        if item.get("name") != card["session_name"] and item.get("endpoint") != card["endpoint"]:
            continue
        if (session_conflict(card, item) or item.get("host_id") not in (None, card["host_id"])
                or any(item.get(k) for k in ("attempt_id", "guard_state", "remote_pid", "lease_id", "lease_gen",
                                              "active_slots", "active_attempt_ids", "stop_requested", "release_claimed"))):
            return True
    return False


def _original_session(card, item, probing):
    # 复探从在途移入待发回执时仍会报忙。只有同号在途可由本次回执结清，否则等明确空闲。
    busy = item.get("local_busy")
    if busy is None or (busy is True and not probing):
        return None
    if probing and busy is True:
        item = dict(item, local_busy=False)
    return idle_session(card, item) and item.get("instance_id") in (None, card["instance_id"])


def _pending_launch_matches(conn, pid, card):
    pj = _mapping_or_empty(card.get("pending_job"))
    keys = ("job_id", "attempt_id", "lease_id", "lease_gen", "project", "submitted_by", "jobs_name", "job_name")
    if not all(card.get(k) and type(card[k]) is type(pj.get(k)) and card[k] == pj[k] for k in keys):
        return False
    row = conn.execute("""SELECT j.queue_id,j.line,j.cmd,j.name,q.jobs_name FROM colab_jobs j
        JOIN colab_queues q ON j.queue_id=q.queue_id WHERE j.pool_id=? AND j.job_id=? AND j.project=?
        AND j.submitted_by=? AND j.status='queued' AND j.current_attempt_id IS NULL""",
        (pid, card["job_id"], card["project"], card["submitted_by"])).fetchone()
    return (row and tuple(row) == tuple(pj.get(k) for k in ("queue_id", "line", "cmd", "job_name", "jobs_name"))
            and _is_member_in_conn(conn, pid, card["submitted_by"]) and not _is_project_archived(card["project"]))


def _reservation_clear(conn, pid, card, now):
    if not _pending_launch_matches(conn, pid, card):
        return False
    hid, iid = card["host_id"], card["instance_id"]
    if conn.execute("""SELECT 1 FROM colab_attempts WHERE attempt_id=? OR
            (status IN ('running','stopping') AND (host_id=? OR instance_id=? OR job_id=?)) LIMIT 1""",
            (card["attempt_id"], hid, iid, card["job_id"])).fetchone():
        return False
    row = conn.execute("""SELECT meta_json FROM colab_leases WHERE pool_id=? AND lease_id=? AND host_id=?
            AND instance_id=? AND holder=? AND project=? AND job_id IS NULL AND attempt_id IS NULL
            AND state='active' AND released_at IS NULL AND (expires_at IS NULL OR expires_at>?)
            AND NOT EXISTS (SELECT 1 FROM colab_leases WHERE lease_id<>? AND (host_id=? OR instance_id=?)
                            AND state IN ('active','releasing'))""",
            (pid, card["lease_id"], hid, iid, card["submitted_by"], card["project"], now, card["lease_id"], hid, iid)).fetchone()
    meta = _json_loads_dict(row[0]) if row else {}
    return (meta.get("reserved") is True and meta.get("reserved_job_id") == card["job_id"]
            and meta.get("reserved_attempt_id") == card["attempt_id"]
            and type(meta.get("lease_gen")) is int and type(card.get("lease_gen")) is int
            and meta.get("prev_instance_id") and meta["prev_instance_id"] == card["pending_job"].get("prev_instance_id")
            and all(meta.get(k) == card[k] for k in ("session_name", "endpoint", "launch_op_id", "lease_gen"))
            and DP.unstarted_plan(conn, pid, card, meta))


def settle_unstarted_launch(conn, pid, grab, card, rec, now, events) -> bool | None:
    """仅 None 表示可暂存证明。False 终止本次核验，True 已结转，均不改队列行。"""
    if not _launch_channel_clear(pid, card, rec):
        return False
    if not _reservation_clear(conn, pid, card, now):
        return False
    decision = transition(card, "launch_unstarted", now=now, evidence=dict(idle_verified=True, reservation_verified=True))
    if not decision.allowed:
        return False
    ready = _launch_session_clear(pid, grab, card, now)
    if ready is not True:
        return ready
    conn.execute("UPDATE colab_leases SET state='released',released_at=? WHERE pool_id=? AND lease_id=? AND state='active'",
                 (now, pid, card["lease_id"]))
    oid = card["launch_op_id"]
    _queue_cancel_in_tx(grab, oid)
    card["prev_instance_id"] = card["pending_job"].get("prev_instance_id")
    rollback_instance(card)
    DP.clear(card)
    for key in ("pending_job", "launch_op_id", "launch_claimed", "launch_deadline", "launch_control_gen",
                "vm_launch_op_id", "vm_init_attempt_id", "launch_retry", "process_started", "lease_gen", "lease_id",
                "hold_from", "reconcile_reason", "assigned_at", "project", "submitted_by", "job_name", "jobs_name"):
        card.pop(key, None)
    card.update(state=decision.state, job_id=None, attempt_id=None, result_state="not_required",
                unstarted_count=card.get("unstarted_count", 0) + 1,
                idle_since=card.get("first_idle_at") or card.get("created_at") or now)
    events.append(dict(kind="grab", host=pid, msg=f"热卡 {card['session_name']} {decision.message}"))
    if _enter_releasing_in_tx(pid, colab_pool_owner(pid), card["session_name"], card, grab, now,
                              reason="冷启动连续失败或实例已到期", events=events):
        # 停卡领取可能延后。只留核对原证明的编号，供给端在停卡前重查。
        card["unstarted_op_id"] = oid
    return True


def _sync_ephemeral_running_logs(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
    *, conn: sqlite3.Connection,
) -> int:
    """将 EphemeralAgent 上报的运行中任务日志幂等同步进 SQLite（先严格校验 attempt_id/四元组防同实例同名串账，P0-A / P2-2）。"""
    raw_jobs = rec.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return 0
    log_by_aid: dict[tuple[str, str], tuple[str, str | None]] = {}
    for j in raw_jobs:
        if not isinstance(j, Mapping) or not j.get("id") or j.get("status") != "running":
            continue
        lt, ll = _extract_ephemeral_job_log(j)
        text = lt or ll
        jaid = str(DB.row_attempt_id(j) or "").strip()
        if jaid and text:
            log_by_aid[(jaid, str(j["id"]))] = (text, ll)
    if not log_by_aid:
        return 0
    updated = 0
    rows = conn.execute(
        "SELECT a.attempt_id, a.instance_id, a.job_name, a.log_text, a.last_line, j.current_attempt_id "
        "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
        "WHERE a.pool_id = ? AND a.host_id = ? AND a.status IN ('running', 'stopping')",
        (pid, hid),
    ).fetchall()
    for aid, a_inst, _jname, cur_log, cur_last, cur_job_aid in rows:
        aid_s = str(aid)
        if iid and a_inst and str(a_inst) != iid:
            continue
        if cur_job_aid and str(cur_job_aid) != aid_s:
            continue
        # 池任务日志严格按 attempt_id 匹配，禁止无身份按名回退防跨租约串账
        pair = log_by_aid.get((aid_s, _jname))
        if pair is None:
            continue
        new_log, new_last = pair
        if (cur_log or "") == new_log and (not new_last or cur_last == new_last):
            continue
        updated += _save_tail_in_tx(conn, aid_s, new_log, new_last, now)
    if updated:
        DB.colab_bump_gen(conn, pool_id=pid)
    return updated


def _terminal_jobs(rec):
    """按尝试归集本批可结转的结果，冻结与正常同步使用同一口径。"""
    raw_jobs = rec.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return {}
    term_by_aid: dict[str, Mapping[str, Any]] = {}
    for j in raw_jobs:
        if not (isinstance(j, Mapping) and j.get("id") and str(j.get("status") or "") in ("done", "failed", "killed")):
            continue
        jaid = str(DB.row_attempt_id(j) or "").strip()
        if jaid:
            term_by_aid[jaid] = j
    return term_by_aid


def _hold_terminals(conn, pid, hid, iid, rec, now, grab):
    """切主冻结仅存本尝试的结转证据。事务提交失败须让同步请求失败，保留远端游标。"""
    changed = False
    for pl in _lease_reports(rec):
        if not _safe_failure(pl):
            continue
        match = _matching_slot(grab, pid, hid, iid, pl)
        if match:
            _, slot = match
            binding = slot["start_binding"]
            if not binding.get("safe_failure") and unstarted_job(conn, slot):
                binding["safe_failure"] = True
                record_compute_end(conn, slot["attempt_id"], now, unexecuted=True)
                changed = True
    for aid, job in _terminal_jobs(rec).items():
        row = conn.execute(
            "SELECT meta_json,status FROM colab_attempts WHERE pool_id=? AND host_id=? AND instance_id=? "
            "AND attempt_id=? AND job_name=?",
            (pid, hid, iid, aid, job["id"])).fetchone()
        if not row:
            continue
        if row[1] not in ("running", "stopping"):
            if row[1] in ("killed", "done", "failed"):
                _record_attempt_finish_in_tx(conn, aid, **_worker_terminal(job, now))
            continue
        meta = _json_loads_dict(row[0])
        if "pending_terminal" in meta:
            held = meta["pending_terminal"]
            if held["status"] == job["status"]:
                cutoff = record_compute_end(conn, aid, now, end_ts=job.get("end_ts"))
                if cutoff != held.get("end_ts"):
                    held["end_ts"] = cutoff
                    _update_attempt_meta_in_tx(conn, aid, lambda m: m.update(pending_terminal=held) or True)
            continue
        result = _worker_terminal(job, now)
        result["end_ts"] = record_compute_end(conn, aid, now, end_ts=result["end_ts"])
        _update_attempt_meta_in_tx(conn, aid, lambda m: m.update(pending_terminal=result) or True)
    return changed


def consume_terminals(conn, pid, grab, now, *, events, hid=None, iid=None):
    """解冻后的心跳和巡检都能独立推进。结果与重置意图在同一事务提交。"""
    if grab.get("lease_frozen"):
        return []
    pending = conn.execute(
        "SELECT attempt_id,host_id,instance_id,meta_json FROM colab_attempts WHERE pool_id=? "
        "AND status IN ('running','stopping') AND instr(meta_json, ?)>0",
        (pid, '"pending_terminal"')).fetchall()
    finished = []
    for aid, host, instance, raw in pending:
        if hid and (host != hid or instance != iid):
            continue
        result = _json_loads_dict(raw).get("pending_terminal")
        if result:
            _record_attempt_finish_in_tx(conn, aid, **result)
            finished.append(aid)
    _reset_finished_slots(conn, grab, set(finished), now)
    for name, slot in list(slot_items(grab)):
        if hid and (slot.get("host_id") != hid or slot.get("instance_id") != iid):
            continue
        if (slot.get("start_binding") or {}).get("safe_failure"):
            aid = slot["attempt_id"]
            report = _LeaseReport(pid, colab_pool_owner(pid), name, slot, grab, now, {}, events)
            _reconcile_start_failure_in_tx(conn, report, True, aid, "")
            if report.out.get("start_failed_reconciled"):
                finished.append(aid)
    return finished


def _reset_finished_slots(conn, grab, finished, now):
    """已按实例核实的尝试，无论何时结转都只签发一次重置。"""
    changed = False
    for _, slot in slot_items(grab):
        if slot.get("attempt_id") in finished and may_have_started(slot):
            _mark_card_resetting_in_tx(conn, slot, hid=slot["host_id"], now=now)
            changed = True
    if changed:
        for vm in grab["warm_cards"].values():
            cancel_unsent_append(conn, vm, now)
    return changed


@contextmanager
def _lease_batch(pid, now):
    """池状态只读一次。任一槽异常时，尝试、计费、确认凭据和整池变更一起回滚。"""
    with DB.colab_write_tx("收敛 Colab 实例租约和任务") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            yield conn, None
            return
        pstate, grab = _pool_grab(row)
        batch = LeaseBatch(grab, str(row[1]), row[8])
        yield conn, batch
        if batch.changed:
            _save_grab_in_tx(conn, pid, pstate, grab, now)


def _terminal_inputs(pid, hid, iid, rec, now):
    """远端尾日志在写事务之前读取。"""
    term_by_aid = _terminal_jobs(rec)
    scope, _ = _sync_lease_scope_aid(rec)
    # 短任务可能从未出现在 running 心跳里；旧终态会重复上报，只补读当前租约。
    tails = {aid: capture_attempt_tail(pid, hid, iid, aid, now)
             for aid in term_by_aid if not scope or aid == scope or aid in (rec.get("pool_lease") or {}).get("active_attempt_ids", [])}
    return term_by_aid, tails


def _finish_terminals_in_tx(conn, batch, pid, hid, iid, now, term_by_aid, tails):
    finished_aids: list[str] = []
    if not term_by_aid:
        return finished_aids, set()
    a_rows = conn.execute(
        "SELECT a.attempt_id, a.instance_id, a.job_name, a.status, j.current_attempt_id "
        "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
        "WHERE a.pool_id = ? AND a.host_id = ?",
        (pid, hid),
    ).fetchall()
    matched_done_aids: set[str] = set()
    for aid, a_inst, _jname, a_st, cur_job_aid in a_rows:
        if a_inst and str(a_inst) != iid:
            continue
        aid_s = str(aid)
        tj = term_by_aid.get(aid_s)
        if str(a_st) in ("done", "failed", "killed", "unknown"):
            if tj and tj["id"] == _jname:
                _record_attempt_finish_in_tx(conn, aid_s, **_worker_terminal(tj, now, tails.get(aid_s)))
            matched_done_aids.add(aid_s)
            continue
        if str(a_st) not in ("running", "stopping"):
            continue
        if cur_job_aid and str(cur_job_aid) != aid_s:
            continue
        # 池任务终态严格按 attempt_id 匹配，彻底禁止无身份按名回退
        if tj is None or tj.get("id") != _jname:
            continue
        fin = _record_attempt_finish_in_tx(conn, aid_s, **_worker_terminal(tj, now, tails.get(aid_s)))
        matched_done_aids.add(aid_s)
        if not fin.get("already_finished"):
            finished_aids.append(aid_s)
    if matched_done_aids:
        batch.changed |= _reset_finished_slots(conn, batch.grab, matched_done_aids, now)
    return finished_aids, matched_done_aids


def _dispatch_finished(pid, hid, iid, now, grab, matched_done_aids):
    """仅派发本轮收敛后仍需重置的槽。派发入口会重新核对最新代次。"""
    if not matched_done_aids:
        return
    for _, c in slot_items(grab):
        if (
            isinstance(c, Mapping)
            and c.get("state") == "resetting"
            and c.get("reset_accepted_gen") != c.get("reset_gen")
            and str(c.get("host_id") or "") == hid
            and (not iid or not c.get("instance_id") or str(c["instance_id"]) == iid)
            and str(c.get("reset_attempt_id") or "") in matched_done_aids
        ):
            try:
                dispatch_pool_lease_reset(
                    pid, hid, t=now, instance_id=iid, lease_id=c.get("reset_lease_id", ""),
                    attempt_id=c["reset_attempt_id"], gen=c.get("reset_gen") or c.get("lease_gen"),
                    release=reset_requests_release(c),
                    reason="任务结束，重置热卡准备复用", who="scheduler")
            except Exception as exc:  # noqa: BLE001 — 由巡检按当前代次重派
                dispatch_queue.failed(pid, "reset", exc)


def _reconcile_ephemeral_terminal_jobs(pid, hid, iid, rec, now):
    """巡检补收终态，与整轮同步共用结转和重置逻辑。"""
    jobs, tails = _terminal_inputs(pid, hid, iid, rec, now)
    if not jobs:
        return []
    with _lease_batch(pid, now) as (conn, batch):
        if batch is None:
            return []
        if batch.grab.get("lease_frozen"):
            batch.changed = _hold_terminals(conn, pid, hid, iid, rec, now, batch.grab)
            return []
        finished, matched = _finish_terminals_in_tx(conn, batch, pid, hid, iid, now, jobs, tails)
    _dispatch_finished(pid, hid, iid, now, batch.grab, matched)
    return finished


def on_ephemeral_agent_synced(rec: Mapping[str, Any], *, t: float | None = None) -> dict[str, Any]:
    """EphemeralAgent 上报同步回调（铁律 2 + 铁律 3）：
    1) 先过切主冻结检测（P1-Q01），严禁新主绕过切主冻结直接提交 running/busy；
    2) 仅当 _ephemeral_matches_launch_card 启动凭证精确匹配时才将 launching 热卡提交 running/busy 并回填绑定（P0-Q04/P1-R08）；
    3) 同一事务结转真实终态、收敛各槽，提交后才确认。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby"}
    raw_pool = rec.get("colab_pool")
    if not isinstance(raw_pool, str) or not is_colab_pool_id(raw_pool):
        return {"ok": True, "ignored": True}
    pid = canonical_pool_id(raw_pool)
    hid = str(rec.get("host_id") or "").strip()
    iid = str(rec.get("instance_id") or "").strip() or None
    if not hid:
        return {"ok": True, "ignored": True}
    now = util.now() if t is None else float(t)

    committed = heal_bind = None
    lease_reconcile = {}
    if not (rec.get("synced_once") or rec.get("pool_lease") or rec.get("jobs")):
        return {"ok": True, "committed": None, "finished_attempts": [], "pool_lease": {}}
    jobs, tails = _terminal_inputs(pid, hid, iid, rec, now)
    with _lease_batch(pid, now) as (conn, batch):
        if batch is None:
            return {"ok": True, "committed": None, "finished_attempts": [], "pool_lease": {}}
        grab, owner, events = batch.grab, batch.owner, batch.events
        batch.changed, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
        frozen_blocked = bool(grab.get("lease_frozen"))
        if frozen_blocked:
            batch.changed |= _hold_terminals(conn, pid, hid, iid, rec, now, grab)
        else:
            resumed = consume_terminals(conn, pid, grab, now, events=events, hid=hid, iid=iid)
            batch.changed |= bool(resumed)
            pl = rec.get("pool_lease") or {}
            if pl.get("warm_state") == "warm_idle":
                source = dict(rec, pool_lease=lease_snapshot(pl))
                batch.changed |= recover_idle_holds_in_tx(conn, pid, grab, now, events, source=source)
            if rec.get("synced_once"):
                hit = next(
                    (
                        (sn, c) for sn, c in (grab.get("warm_cards") or {}).items()
                        if isinstance(c, dict)
                        and DB.launch_reserved(c)
                        and str(c.get("host_id") or "") == hid
                        and _ephemeral_matches_launch_card(rec, c)
                    ),
                    None,
                )
                if hit is not None:
                    sn, card = hit
                    lop = str(card.get("launch_op_id") or f"sync-{hid}")
                    committed = _commit_launching_card_running_in_tx(conn, pid, owner, sn, card, grab, lop, now, rec)
                    batch.changed = True
                elif (not rec.get("pool_job_id") or not rec.get("attempt_id")) and not any(
                        c.get("slot_states") and c.get("host_id") == hid for c in grab["warm_cards"].values()):
                    ar = conn.execute(
                        "SELECT job_id, attempt_id, job_name, instance_id FROM colab_attempts "
                        "WHERE pool_id = ? AND host_id = ? ORDER BY start_ts DESC LIMIT 1",
                        (pid, hid),
                    ).fetchone()
                    if ar is not None and (not iid or not ar[3] or str(ar[3]) == iid):
                        heal_bind = (int(ar[0]) if ar[0] is not None else None, str(ar[1]), str(ar[2] or "") or None)
            _sync_ephemeral_running_logs(pid, hid, iid, rec, now, conn=conn)
            finished, matched = _finish_terminals_in_tx(conn, batch, pid, hid, iid, now, jobs, tails)
            for report in _lease_reports(rec):
                if report and report.get("instance_id", iid) == iid:
                    lease_reconcile = _reconcile_slot_in_tx(conn, batch, pid, hid, iid, report, now, rec.get("drained"),
                                                             ordinary=report is pl and rec.get("state") == "online")
            batch.cancel_changed = sync.reconcile_cancellations(conn, pid, grab, now, events, source=dict(rec, pool_lease=lease_snapshot(pl)))
            batch.changed |= batch.cancel_changed
            acks = completed_acks(conn, pid, hid, iid, pl)
    if frozen_blocked:
        if events:
            log_events(events, now)
        return {"ok": True, "frozen_held": True, "committed": None, "finished_attempts": []}
    if committed and committed.get("aborted"):
        from .. import agent as AG
        AG.revoke_token(hid, instance_id=iid)
    elif committed and committed.get("launched"):
        batch.flush = True
        if batch.binding is None:
            batch.binding = dict(job_id=committed.get("job_id"), attempt_id=committed.get("attempt_id"),
                                 materialized_job=committed.get("job_name"))
    elif heal_bind is not None and batch.binding is None:
        batch.binding = dict(job_id=heal_bind[0], attempt_id=heal_bind[1], materialized_job=heal_bind[2])
    _after_lease_batch(batch, pid, hid, iid, now)
    _dispatch_finished(pid, hid, iid, now, grab, matched)
    return {"ok": True, "committed": committed, "finished_attempts": resumed + finished,
            "pool_lease": lease_reconcile, "completed_slot_acks": acks}


def _running_lease_matches(rec: object, card: Mapping[str, Any], hid: str, iid: str | None) -> bool:
    """待启动和隔离中的卡只接受本实例、本代租约的运行确认。"""
    if not isinstance(rec, Mapping):
        return False
    lease = rec.get("pool_lease")
    if not isinstance(lease, Mapping) or (iid and rec.get("instance_id") != iid):
        return False
    reports = lease.get("active_slots") or [lease]
    return any(isinstance(item, Mapping) and item.get("instance_id", iid) == iid
               and item.get("warm_state") == "busy" and item.get("stage") == "running"
               and _card_matches_pool_lease_identity(
                   card, hid=hid, iid=iid, pl_aid=item.get("attempt_id"), pl_lid=item.get("lease_id"),
                   pl_gen=item.get("lease_gen"))
               for item in reports)


def current_idle_policy(pid, hid=None, iid=None, now=None):
    """同步响应携带看板确认的空闲时长，派单和重置只刷新池配置。"""
    with DB.colab_read_conn() as conn:
        if not conn:
            return {}
        if not hid:
            return dict(idle_release_s=_pool_defaults_in_conn(conn, pid)[2])
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    if not row:
        return {}
    _, grab = _pool_grab(row)
    for vm in grab["warm_cards"].values():
        if vm.get("host_id") == hid and vm.get("instance_id") == iid:
            out = dict(idle_release_s=effective_idle_release_s(vm, row[8]))
            if vm.get("state") == "warm_idle" and isinstance(vm.get("idle_since"), (float, int)):
                out["idle_elapsed_s"] = max(0, now - vm["idle_since"])
            return out
    return dict(idle_release_s=row[8])


def _bound_vm_slots(pid, hid, iid):
    """按服务端物理实例取已签槽位，含追加待确认、收尾中和拼卡后剩下的末槽。"""
    if not pid or not hid or not iid:
        return None
    with DB.colab_read_conn() as conn:
        row = _provider_row(conn, pid) if conn is not None else None
    if not row:
        return None
    grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab"))
    for vm in grab["warm_cards"].values():
        if (vm.get("host_id") == hid and vm.get("instance_id") == iid
                and (vm.get("slot_batch") or vm.get("slot_states"))):
            return {s["attempt_id"]: s for s in card_slots(vm) if s.get("attempt_id") and s.get("project")}
    return None


def slot_projects(pid, hid, iid) -> set[str] | None:
    """未拼卡返回 None。拼卡后即便槽已清空，仍以空白名单覆盖旧绑定。"""
    slots = _bound_vm_slots(pid, hid, iid)
    return None if slots is None else {slot["project"] for slot in slots.values()}


def verified_slot_projects(pid, hid, iid, pl):
    """仅未拼卡返回 None。空映射表示没有任何核验通过的执行身份。"""
    slots = _bound_vm_slots(pid, hid, iid)
    if slots is None:
        return None
    if not iid or not isinstance(pl, dict) or pl.get("instance_id") != iid:
        return {}
    active = pl.get("active_slots")
    if not isinstance(active, list):
        return {}
    verified = {}
    for report in (active or [pl]) + (pl.get("completed_slots") or []):
        aid = report.get("attempt_id")
        slot = slots.get(aid)
        if (slot and report.get("instance_id") == iid and report.get("project") == slot.get("project")
                and _card_matches_pool_lease_identity(slot, hid=hid, iid=iid, pl_aid=aid, pl_lid=report.get("lease_id"),
                                                     pl_gen=report.get("lease_gen"), upload=True,
                                                     allow_auto_timeout=report.get("autonomous_timeout"))):
            verified[aid] = slot["project"]
    return verified


def reconcile_pool_project_handover(
    pool_id: str,
    hid: str,
    instance_id: str | None,
    pool_lease: Mapping[str, Any] | None,
    *,
    has_prev_project_tail: bool = False,
) -> bool:
    """跨项目热卡复用 ACK 丢失时的条件项目绑定切换（P1-D）：
    仅当 SQLite 热卡确实处于与心跳四元组完全匹配的 start_pending/busy 且归属新项目，
    且当前同步不含旧项目未落盘尾部事件/用量时，才条件切换 ephemeral/<hid>.json 绑定项目。"""
    if not pool_id or not hid or not isinstance(pool_lease, Mapping):
        return False
    if has_prev_project_tail:
        return False
    pid = canonical_pool_id(pool_id)
    pl_proj = str(pool_lease.get("project") or "").strip()
    pl_aid = str(pool_lease.get("attempt_id") or "").strip()
    pl_lid = str(pool_lease.get("lease_id") or "").strip()
    raw_g = pool_lease.get("lease_gen")
    pl_gen = int(raw_g) if isinstance(raw_g, int) and not isinstance(raw_g, bool) else None
    if not (pl_proj and pl_aid and pl_lid and pl_gen):
        return False
    matched_card: dict[str, Any] | None = None
    with DB.colab_read_conn() as rconn:
        if rconn is None:
            return False
        row = _provider_row(rconn, pid)
        if row is None:
            return False
        grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab"))
        for c in (grab.get("warm_cards") or {}).values():
            if not isinstance(c, Mapping) or c.get("slot_states") or c.get("state") not in ("start_pending", "busy", "reconcile_hold"):
                continue
            if str(c.get("project") or "") != pl_proj:
                continue
            if _card_matches_pool_lease_identity(c, hid=hid, iid=instance_id, pl_aid=pl_aid, pl_lid=pl_lid, pl_gen=pl_gen):
                matched_card = dict(c)
                break
    if matched_card is None:
        return False
    from .. import ephemeral as EP
    return EP.sync_pool_attempt_binding(
        hid,
        instance_id,
        job_id=matched_card.get("job_id"),
        attempt_id=pl_aid,
        materialized_job=matched_card.get("job_name"),
        project=pl_proj,
        lease_id=pl_lid,
        clear_stale_jobs=True,
    )


def _sync_attempt_paths_in_tx(conn: sqlite3.Connection, aid: str, work_dir: str, jobs_name: str) -> None:
    """合并 Agent 实际物化的路径，只改非空且发生变化的字段。"""
    def merge(meta: dict[str, Any]) -> bool:
        changes = {k: v for k, v in (("work_dir", work_dir), ("jobs_name", jobs_name)) if v and meta.get(k) != v}
        meta.update(changes)
        return bool(changes)

    if work_dir or jobs_name:
        _update_attempt_meta_in_tx(conn, aid, merge)


@dataclass(frozen=True)
class _LeaseReport:
    """已匹配当前热卡的租约回报与本轮状态变更。"""

    pid: str
    owner: str
    sname: str
    card: dict[str, Any]
    grab: dict[str, Any]
    now: float
    out: dict[str, Any]
    events: list[dict[str, Any]]


def _accept_autonomous_timeout_in_tx(
    conn: sqlite3.Connection,
    report: _LeaseReport,
    pl_aid: str,
    pl_lid: str,
) -> None:
    def remember(meta):
        if "timeout_requested_at" in meta:
            return False
        meta["timeout_requested_at"] = report.now
        return True

    # 真实用量可能在同一批先完成结转。仍记超时原因，绝不再次签发重置。
    _update_attempt_meta_in_tx(conn, pl_aid, remember)
    if not may_have_started(report.card):
        return
    conn.execute("UPDATE colab_attempts SET status='stopping' WHERE attempt_id=? AND status='running'", (pl_aid,))
    _set_attempt_kill_stage_in_tx(conn, pl_aid, "accepted", release=False, now=report.now)
    conn.execute("UPDATE colab_jobs SET status='stopping', updated_at=? WHERE current_attempt_id=? AND status='running'",
                 (report.now, pl_aid))
    report.card.setdefault("start_accepted_at", report.now)
    _mark_card_resetting_in_tx(conn, report.card, hid=report.card["host_id"], now=report.now, aid=pl_aid, lid=pl_lid)
    report.out["autonomous_timeout_reconciled"] = True
    report.events.append({"kind": "timeout", "host": report.pid, "project": str(report.card.get("project") or ""), "msg": f"热卡 {report.sname} 触发 Agent 自主任务截止超时（attempt={pl_aid}），等待确认退出"})


def _append_reservation(slot):
    return bool((slot.get("start_binding") or {}).get("append"))


def cancel_unsent_append(conn, vm, now):
    """超时或失去追加前提时，仅撤回已证明没有执行的预约。"""
    for slot in card_slots(vm):
        if not _append_reservation(slot):
            continue
        others = [s for s in card_slots(vm) if s is not slot]
        expired = now >= (slot.get("start_deadline") or float("inf")) or slot.get("hold_from") == "start_timeout"
        if (expired or not any(s["state"] == "busy" for s in others)
                or any(s.get("reset_gen", 0) >= slot["lease_gen"] for s in others)):
            return settle_unstarted(conn, vm, slot, now)
    return False


def settle_start_stop(conn, pid, grab, name, slot, now, events, *, release=False, safe_failure=False, failure=None):
    """先保留停机意图，再消费原派发身份。准备未撤销时仍须等待实例确认。"""
    vm = grab["warm_cards"][name]
    first = slot is vm and not _append_reservation(slot)
    release = stop_kind(vm) == "manual" and (release or slot.get("reset_release") or vm.get("release_after_cancel"))
    if not settle_unstarted(conn, vm, slot, now, safe_failure=safe_failure):
        return False
    # 结转成功才消费一次尝试。撤销准备的确认只兑现释卡意图，不再计数。
    reason = vm.get("release_reason") or "启动前取消并释卡"
    if first and failure is not None:
        count = vm["start_fail_count"] = int(vm.get("start_fail_count") or 0) + 1
        if count >= 3 and not release:
            if pending_cancel(vm):
                vm["hold_after_cancel"] = True
            else:
                freeze_card(vm, "start_failed", f"热卡连续 {count} 次启动租约失败，待核对环境")
    if release:
        if pending_cancel(vm):
            vm.update(state="reconcile_hold", hold_from="cancel_prepare", release_after_cancel=True, release_reason=reason)
        else:
            _enter_releasing_in_tx(pid, colab_pool_owner(pid), name, vm, grab, now, reason=reason, events=events)
    return True


def _reconcile_start_failure_in_tx(
    conn: sqlite3.Connection,
    report: _LeaseReport,
    start_safe: bool,
    pl_aid: str,
    reset_err: str,
) -> tuple[bool, tuple[str, str] | None]:
    need_flush = False
    notify_msg = None
    vm = report.grab["warm_cards"][report.sname]
    if start_safe:
        lid, gen = report.card.get("lease_id"), (report.card.get("start_binding") or {}).get("gen")
        if not settle_start_stop(conn, report.pid, report.grab, report.sname, report.card, report.now,
                                 report.events, safe_failure=True, failure=reset_err):
            return False, None
        remember_completion(conn, pl_aid, lid, gen, "start_failed")
        report.out["start_failed_reconciled"] = True
        need_flush = vm.get("state") == "releasing"
    else:
        report.card.setdefault("start_accepted_at", report.now)
        reason = f"热卡启动结果未明（{reset_err or 'start_uncertain'}），已隔离防重复执行"
        if report.card.get("state") == "reconcile_hold" and report.card.get("reconcile_reason") == reason:
            return False, None
        report.card["state"] = "reconcile_hold"
        report.card["hold_from"] = report.card.get("hold_from") or "start_uncertain"
        report.card["reconcile_reason"] = reason
        report.card.pop("start_op_payload", None)
        report.out["start_uncertain_held"] = True
        notify_msg = (report.owner, notice("start", pool=report.pid, session=report.sname, reason=reset_err or "start_uncertain"))
    return need_flush, notify_msg


def _reconcile_blocked_reset(report: _LeaseReport, stage: str, reset_err: str, drained: bool) -> tuple[bool, bool, tuple[str, str] | None]:
    need_flush = False
    notify_msg = None
    changed = False
    if stage == "sync_failed":
        rescue = rescue_notice(report.card, now=report.now)
        if rescue:
            notify_msg = (report.owner, rescue)
            changed = True
        report.out["sync_failed_held"] = True
    elif report.card.get("state") != "releasing":
        changed = freeze_card(report.card, "reset_blocked", f"清理未通过，待核对（{reset_err or '显存或进程未收敛'}）")
        report.out["blocked_held"] = True
    return changed, need_flush, notify_msg


def _finish_cleaned_lease_in_tx(conn: sqlite3.Connection, report: _LeaseReport, pl_aid: str) -> None:
    # 只有这里结算并解绑运行过的租约。已解绑空卡重连时不能重复执行。
    settled: list[str] = []
    if pl_aid:
        ar = conn.execute("SELECT status FROM colab_attempts WHERE attempt_id = ?", (pl_aid,)).fetchone()
        if ar is not None and str(ar[0]) == "stopping":
            fin = _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=143, now=report.now, inferred="cleaned")
            if not fin.get("already_finished"):
                settled.append(pl_aid)
                report.out["job_status"] = fin["job_status"]
        confirm_cleanup(conn, pl_aid, report.now)
    if report.card:
        finish_cleanup(report.card, report.now)
    report.out["settled_stopping"] = settled


def _binding_args(card):
    return dict(job_id=card.get("job_id"), attempt_id=card.get("attempt_id"), materialized_job=card.get("job_name"),
                project=card.get("project"), lease_id=card.get("lease_id"))


def _matching_slot(grab, pid, hid, iid, pl):
    safe_failure = _safe_failure(pl)
    if (pl.get("instance_id", iid) != iid or pl.get("pool_id", pid) != pid
            or (safe_failure and pl.get("stage") not in (None, "", "start_failed"))):
        return None
    gen = pl.get("lease_gen")
    for name, slot in slot_items(grab):
        if pl.get("project") and pl["project"] != slot.get("project"):
            continue
        if safe_failure and (not gen or (slot.get("start_binding") or {}).get("gen") != gen):
            continue
        if isinstance(slot, dict) and _card_matches_pool_lease_identity(
                slot, hid=hid, iid=iid, pl_aid=pl.get("attempt_id"), pl_lid=pl.get("lease_id"), pl_gen=gen,
                allow_auto_timeout=bool(pl.get("autonomous_timeout")), upload=safe_failure):
            return name, slot
    return None


def _matches_echo(data, iid, aid, lid, gen):
    """允许只回阶段。回显的每个身份字段均须与发出的指令一致。"""
    expected = dict(instance_id=iid, attempt_id=aid, lease_id=lid, gen=gen, lease_gen=gen)
    return all(k not in data or (type(data[k]) is type(v) and data[k] == v) for k, v in expected.items())


def reconcile_reset_ack(hid, payload, data, now):
    """同步回执继承派发身份。回显冲突即丢弃，最终和心跳共用同一写事务核验。"""
    identity = {k: payload[k] for k in ("instance_id", "attempt_id", "lease_id")}
    identity["lease_gen"] = payload["gen"]
    if not _matches_echo(data, payload["instance_id"], payload["attempt_id"], payload["lease_id"], payload["gen"]):
        return {}
    if data.get("release", payload["release"]) != payload["release"]:
        return {}
    stage = data.get("stage", "accepted")
    ws = data.get("warm_state")
    if stage == "released" and payload["release"]:
        ws = "releasing"
    if ws == "releasing" and not payload["release"]:
        return {}
    pl = dict(identity, stage=stage, warm_state=ws, drained=bool(payload["release"] and ws == "releasing"
                                                               and stage in ("cleaned", "released")))
    return _reconcile_pool_lease_sync(payload["pool_id"], hid, payload["instance_id"], {"pool_lease": pl},
                                      now, reset_release=payload["release"])


def _direct_stop_matches(conn, grab, pid, hid, iid, aid, lid, gen):
    """未登记热卡的独立尝试只有物理租约，绝不在受管卡失配时退回此路径。"""
    if gen != 1 or any(vm.get("host_id") == hid for vm in grab["warm_cards"].values()):
        return False
    return conn.execute(
        "SELECT 1 FROM colab_leases WHERE pool_id=? AND host_id=? AND instance_id IS ? "
        "AND attempt_id=? AND lease_id=? AND state='releasing'", (pid, hid, iid, aid, lid)).fetchone() is not None


def _accept_stop_receipt(conn, report, aid, release):
    card = report.card
    if card and (card.get("reset_attempt_id") != aid or reset_requests_release(card) != release
                 or card.get("state") not in ("resetting", "draining_release", "reconcile_hold", "releasing")):
        return False
    row = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=? AND status='stopping'", (aid,)).fetchone()
    if not row:
        return False
    meta = _json_loads_dict(row[0])
    if bool(meta.get("kill_release")) != release:
        return False
    if meta.get("budget_stopped") and not meta.get("budget_stop_accepted"):
        meta["budget_stop_accepted"] = True
        conn.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id=?", (_json_dumps(meta), aid))
    report.out["accepted"] = True
    return True


def _record_exit(conn, aid, stage, now):
    if not aid or stage not in ("exited", "cleaned", "sync_failed"):
        return
    record_compute_end(conn, aid, now)
    _set_attempt_kill_stage_in_tx(conn, aid, "exited", now=now)
    row = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id=? AND status='stopping'", (aid,)).fetchone()
    if row and "timeout_requested_at" in _json_loads_dict(row[0]):
        _record_attempt_finish_in_tx(conn, aid, status="killed", now=now, inferred="timeout")


def _clean_vm_slot(conn, report, vm, aid, releasing):
    """按各槽回执撤权，单独保留真正使整机空闲的槽，允许末槽先于邻槽送达。"""
    slot = report.card
    # 共享卡的首槽可能已变化。只有原有明确手动申请能跨清理回执延续。
    releasing = releasing and stop_kind(vm) == "manual"
    was_first = vm.get("attempt_id") == aid
    last = report.out["warm_state"] == "warm_idle"
    lid, gen = slot.get("reset_lease_id") or slot.get("lease_id"), slot.get("reset_gen") or slot.get("lease_gen")
    if last:
        vm["last_cleanup"] = dict(attempt_id=aid, lease_id=lid, lease_gen=gen)
    if slot is not vm:
        remove_cleaned_slot(vm, slot)
    _finish_cleaned_lease_in_tx(conn, report, aid)
    remember_completion(conn, aid, lid, gen, "cleaned")
    if releasing:
        vm.update(state="releasing", release_kind="manual")
        if slot is not vm and (last or (was_first and not vm.get("last_cleanup"))):
            _enter_releasing_in_tx(report.pid, report.owner, report.sname, vm, report.grab, report.now,
                                   reason=vm.get("release_reason", "已申请整机释卡"), events=report.events)
            return True, None
    elif was_first and slot is not vm:
        return False, _binding_args(vm)
    return False, None


def _isolated_cleanup(card, vm, pl, grab):
    """撤权登记和本地隔离回执必须同代。已过期的交付状态留在原尝试。"""
    if grab.get("lease_frozen") or vm.get("identity_conflict") or vm.get("missing_count"):
        return False
    return _isolation_generation(card, vm, pl) and _isolated_report(card, pl)


def _isolated_report(card, pl):
    return (pl.get("stage") == "cleaned" and pl.get("guard_state") == "idle"
            and pl.get("warm_state") in ("busy", "warm_idle") and pl.get("drive_stage") == "expired"
            and pl.get("result_state") in ("pending", "failed") and card.get("result_state") != "confirmed"
            and card.get("hold_from") == "result_unconfirmed" and card.get("sync_mode") == "auto")


def _isolation_generation(card, vm, pl):
    return (card.get("isolation_gen") and card["isolation_gen"] == card.get("reset_gen")
            and pl.get("guard_version") == 1 and pl.get("isolation_protocol") == 1
            and type(pl.get("isolated_gen")) is int and pl["isolated_gen"] == card.get("execution_gen")
            and all(card.get(k) and pl.get(k) == card[k] for k in DRIVE_KEYS)
            and card.get("submitted_by") and vm.get("rescue_owner", card["submitted_by"]) == card["submitted_by"])


def _cleanup_flags(
    card: dict[str, Any], vm: dict[str, Any], stage: str, ws: str, drained: bool, now: float, isolated=False,
) -> tuple[bool, bool, bool, bool]:
    # 交付确认和清理回执可分两次到达。保留隔离原因，直到本代回执真正被消费。
    shared_cleanup = card is not vm or bool(vm.get("last_cleanup"))
    result_held = card.get("hold_from") == "result_unconfirmed"
    can_clean = bool(isolated or (stage == "cleaned" and result_release_decision(card, now=now) == "allow"))
    late_cleanup = (result_held and card.get("state") == "reconcile_hold" and can_clean
                    and (ws == "warm_idle" or (shared_cleanup and ws == "busy")
                         or (not shared_cleanup and drained and ws in ("releasing", "reset_blocked"))))
    return shared_cleanup, result_held, can_clean, late_cleanup


def _reconcile_drained(conn, report, aid, stage, idle_s):
    """排空只确认执行阶段，自然空闲仍由巡检核对是否有兼容任务。"""
    card = report.card
    permit = release_permit(card, report.grab, report.now, idle_s=idle_s)
    if permit not in ("manual", "lifetime"):
        return False
    op = _enter_releasing_in_tx(report.pid, report.owner, report.sname, card, report.grab, report.now,
                                reason=card.get("release_reason") or "排空完成", events=report.events)
    if not op:
        return False
    if aid and permit == "manual":
        fin = _record_attempt_finish_in_tx(conn, aid, status="killed", rc=143, now=report.now, inferred="drained")
        report.out["job_status"] = fin.get("job_status") or fin["status"]
        _set_attempt_kill_stage_in_tx(conn, aid, "released" if stage == "released" else "cleaned", release=True, now=report.now)
    card.update(agent_drained=True, abnormal_release=False)
    card.pop("hold_from", None)
    card.pop("reconcile_reason", None)
    report.out["drained_releasing"] = True
    return True


def _reconcile_pool_lease_sync(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
    *, reset_release: bool | None = None,
) -> dict[str, Any]:
    """根据 EphemeralAgent 上报的 pool_lease 状态在单事务内严格四元组 CAS 收敛热卡复用与两阶段释放（#1171 / P0-B~E / P1-B/D/E / P2-C）。"""
    pl = rec.get("pool_lease")
    if not isinstance(pl, Mapping):
        return {}
    with _lease_batch(pid, now) as (conn, batch):
        if batch is None:
            return {"warm_state": pl.get("warm_state") or "", "stage": pl.get("stage") or ""}
        if pl.get("warm_state") == "busy" and pl.get("stage") == "running":
            batch.changed, _ = _ensure_lease_owner_checked_in_tx(batch.grab, LS.ident(), now, pid=pid, owner=batch.owner)
            if batch.grab.get("lease_frozen"):
                return dict(warm_state="busy", stage="running", frozen_held=True)
        out = _reconcile_slot_in_tx(conn, batch, pid, hid, iid, pl, now, rec.get("drained"), reset_release)
    _after_lease_batch(batch, pid, hid, iid, now)
    return out


def _after_lease_batch(batch, pid, hid, iid, now):
    if batch.cancel_changed:
        from .. import fleetgrab
        fleetgrab.notify_grab_wake()
    if batch.handoff_op:
        from .. import ephemeral
        ephemeral.finish_handoff(batch.handoff_op)
    if batch.binding is not None:
        from .. import ephemeral as EP
        EP.sync_pool_attempt_binding(hid, iid, clear_stale_jobs=True, **batch.binding)
    if batch.events:
        log_events(batch.events, now)
    for msg in batch.notices:
        _notify_colab_grab(*msg)
    if batch.flush:
        flush_pool_side_effects(pid, t=now)


def _recovery_authorized(conn, pid, card):
    from .. import users
    project, sub = card.get("project"), card.get("submitted_by")
    account = users.account(sub)
    if not account or not _is_member_in_conn(conn, pid, sub):
        return False
    try:
        _require_project_active(project)
    except ColabPoolError:
        return False
    return users.can_write_project(users.Ident(sub, account["role"], frozenset(), "session", ""), project)


def _recovery_controlled(pid, grab, card):
    if not LS.primary() or grab.get("lease_frozen") or grab.get("lease_owner") != LS.ident():
        return False
    return (card.get("recovery_provider") is True and not _vm_stopping(card, dispatch=False)
            and _recovery_owned(card["session_name"], card, grab, pid))


def inspect_recovery_cancel(conn, pid, grab, card, now, events):
    from .. import ephemeral
    from .model import _provider_sample_baseline, _has_provider_baseline
    progress = card.get("recovery") or card.get("cancel_release")
    if not progress:
        return False
    member = progress.get("submitted_by")
    baseline = None
    if not recovery.cancelled(progress) and member and not _is_member_in_conn(conn, pid, member):
        baseline = _provider_sample_baseline(pid, grab)
    changed = recovery.inspect_cancel_in_tx(conn, pid, grab, card, now, events, revoked_baseline=baseline)
    if recovery.cancelled(progress):
        if not _has_provider_baseline(progress.get("provider_baseline")):
            base = _provider_sample_baseline(pid, grab)
            if _has_provider_baseline(base):
                progress["provider_baseline"] = base
                changed = True
        ephemeral.cancel_recovery(progress)
    return changed


def recovery_allowed(conn, pid, grab, card, now):
    from .. import ephemeral
    if recovery.cancelled(card.get("recovery")) or not recovery.candidate(conn, pid, card) or not _recovery_controlled(pid, grab, card):
        return False
    original = card["recovery"] if card["state"] == "warm_idle" else card
    return _recovery_authorized(conn, pid, original) and ephemeral.recovery_available(pid, original, now)


def reconcile_recovery(who, body):
    """受限同步只消费原代回执。禁止透传普通同步字段、指令或停止意图。"""
    from .. import ephemeral, users
    LS.need("核对托管实例恢复回执")
    now = util.now()
    pid, request = ephemeral.recovery_binding(who, now)
    proof = body.get("recovery_receipt")
    if set(body) != {"recovery_receipt"} or not isinstance(proof, dict):
        raise users.Denied(403, "仅允许提交恢复回执")
    with _lease_batch(pid, now) as (conn, batch):
        card = batch.grab["warm_cards"].get(request["session_name"], {}) if batch else {}
        if not card or supply_blocked(pid, now):
            raise users.Denied(409, "原供给会话已变化")
        if not recovery_allowed(conn, pid, batch.grab, card, now):
            raise users.Denied(409, "恢复交接授权已变化")
        if recovery.awaiting_sync(card, request):
            return ephemeral.retry_handoff(who, proof)
        if not recovery.accept(card, request, proof, now):
            raise users.Denied(409, "原租约或恢复授权已变化")
        batch.changed = True
        if card["state"] == "warm_idle":
            # 结算已提交，只复核清理回执，不再授权清理或重记交付。
            if not recovery.cleaned(proof):
                return {"reconciling": True, "cleanup": False}
        else:
            allowed = recovery.cleanup_allowed(card, proof)
            if not allowed or not _reconcile_cleaned(conn, batch, pid, card, proof, now):
                return {"reconciling": True, "cleanup": allowed}
        recovery.await_handoff(card, now)
    return ephemeral.resume_recovered_agent(who, pid, request, proof, now)


def _reconcile_cleaned(conn, batch, pid, card, proof, now):
    """受限通道不得送普通同步。白名单只投影原代清理，复用交付核验和停单结算。"""
    if not recovery.cleaned(proof):
        return False
    fields = (*DRIVE_KEYS, "guard_version", "guard_state", "result_state", "drive_stage", "isolation_protocol",
              "isolated_gen", "stage", "warm_state", "disk_block")
    pl = {key: proof[key] for key in fields if key in proof}
    _reconcile_slot_in_tx(conn, batch, pid, card["host_id"], card["instance_id"], pl, now, False, restricted=True)
    return card.get("state") == "warm_idle"


def _confirm_handoff(batch, card, pl, now):
    op = card["recovery"]["recovery_op_id"]
    if recovery.confirm_handoff(card, pl, now):
        batch.changed = True
        batch.handoff_op = op


def _reconcile_slot_in_tx(conn, batch, pid, hid, iid, pl, now, drained, reset_release=None, *, restricted=False, ordinary=False):
    """每次按当前槽位重新匹配。邻槽退出可能刚刚改变首槽或使整机恢复单槽。"""
    owner, grab, events = batch.owner, batch.grab, batch.events
    ws = str(pl.get("warm_state") or "")
    stage = str(pl.get("stage") or "")
    reset_err = str(pl.get("reset_error") or "").strip()
    pl_aid = str(pl.get("attempt_id") or "").strip()
    pl_lid = str(pl.get("lease_id") or "").strip()
    raw_gen = pl.get("lease_gen")
    pl_gen = int(raw_gen) if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
    drained = bool(drained or pl.get("drained"))
    auto_timeout = bool(pl.get("autonomous_timeout"))
    start_safe = _safe_failure(pl)
    out: dict[str, Any] = {"warm_state": ws, "stage": stage}
    need_flush = False
    notify_msg: tuple[str, str] | None = None
    sync_bind_args: dict[str, Any] | None = None

    matched_entry = _matching_slot(grab, pid, hid, iid, pl)
    if matched_entry is None:
        if reset_release is not None and _direct_stop_matches(conn, grab, pid, hid, iid, pl_aid, pl_lid, pl_gen):
            report = _LeaseReport(pid, owner, "", {}, grab, now, out, events)
            if _accept_stop_receipt(conn, report, pl_aid, reset_release):
                _record_exit(conn, pl_aid, stage, now)
                if stage == "cleaned" and ws == "warm_idle" and not reset_release:
                    _finish_cleaned_lease_in_tx(conn, report, pl_aid)
            return out
        out["ignored_identity_mismatch"] = True
        return out
    sname, card = matched_entry
    if card.get("cancel_release"):
        return out
    if card.get("recovery") and not restricted:
        if ordinary and not drained:
            _confirm_handoff(batch, card, pl, now)
        return out
    vm = grab["warm_cards"][sname]
    report = _LeaseReport(pid, owner, sname, card, grab, now, out, events)
    releasing = vm.get("state") == "releasing"
    if releasing and stop_kind(vm) != "manual":
        return out
    if releasing and not start_safe and (stage != "cleaned" or not pl_gen or card.get("reset_gen") != pl_gen):
        return out
    if reset_release is not None and not _accept_stop_receipt(conn, report, pl_aid, reset_release):
        return out
    replay = cleaned_slot_replay(conn, pid, hid, iid, card, pl)
    changed = reconcile_guard_report_in_tx(card, pl, now=now, slot_replay=replay)
    if card is not vm and "disk_block" in card and vm.get("disk_block") != card["disk_block"]:
        vm["disk_block"] = card["disk_block"]
        changed = True
    _sync_attempt_paths_in_tx(conn, pl_aid, str(pl.get("work_dir") or "").strip(), str(pl.get("jobs_name") or "").strip())
    # Agent 自主超时触发的受控下一代迁移（busy/start_pending/reconcile_hold + autonomous_timeout + pl_gen == card_gen + 1）
    if auto_timeout and pl_aid and pl_gen == int(card.get("execution_gen") or card.get("lease_gen") or 0) + 1:
        _accept_autonomous_timeout_in_tx(conn, report, pl_aid, pl_lid)
        changed |= bool(out.get("autonomous_timeout_reconciled"))

    if not start_safe and card.get("state") == "resetting" and cancel_unsent_append(conn, vm, now):
        changed = True
        if not vm.get("slot_states"):
            card = vm
            report = _LeaseReport(pid, owner, sname, card, grab, now, out, events)
    _record_exit(conn, pl_aid, stage, now)
    if not releasing and stage in ("exited", "sync_failed"):
        changed |= hold_expired_result(card, now=now)
    isolated = _isolated_cleanup(card, vm, pl, grab)
    shared_cleanup, result_held, can_clean, late_cleanup = _cleanup_flags(card, vm, stage, ws, drained, now, isolated)
    if changed or late_cleanup:
        record_stage(conn, card, now)

    if isolated and late_cleanup:
        vm["rescue_owner"] = card["submitted_by"]
        card["result_state"] = "isolated"
        need_flush, sync_bind_args = _clean_vm_slot(conn, report, vm, pl_aid, False)
        changed = True
    elif start_safe or (ws in ("start_failed", "start_uncertain") and may_have_started(card)):
        need_flush, notify_msg = _reconcile_start_failure_in_tx(conn, report, start_safe, pl_aid, reset_err)
        changed |= bool(notify_msg or out.get("start_failed_reconciled"))
    elif releasing or (stage == "cleaned" and shared_cleanup and (
            card.get("state") == "resetting" or late_cleanup or card.get("hold_from") in ("reset_timeout", "reset_blocked"))):
        if can_clean:
            need_flush, sync_bind_args = _clean_vm_slot(conn, report, vm, pl_aid, releasing)
            changed = True
    elif ws == "busy" and stage == "running" and card.get("state") != "busy" and confirm_running(card):
        # 只有本代已确认运行才同步项目绑定。
        changed = True
        out["confirmed_running"] = True
        if card is vm:
            sync_bind_args = _binding_args(card)
    elif card.get("sync_failed") or (result_held and not late_cleanup):
        blocked, need_flush, notify_msg = _reconcile_blocked_reset(report, "sync_failed", reset_err, drained)
        changed |= blocked
    elif ws == "reset_blocked":
        blocked, need_flush, notify_msg = _reconcile_blocked_reset(report, stage, reset_err, drained)
        changed |= blocked
    elif card is not vm:
        out["slot_held"] = True
    elif ws == "releasing" and drained:
        need_flush = _reconcile_drained(conn, report, pl_aid, stage, batch.idle_s)
        changed |= need_flush
    elif ws == "warm_idle" and can_clean and (
        restricted or late_cleanup or card.get("state") in ("busy", "resetting", "draining_release")
        or (card.get("state") == "reconcile_hold" and card.get("hold_from") in ("reset_timeout", "reset_blocked"))
    ):
        if reset_requests_release(card):
            _enter_releasing_in_tx(pid, owner, sname, card, grab, now, reason="收尾完成，执行已申请的释放", events=events)
            need_flush = True
        else:
            _clean_vm_slot(conn, report, vm, pl_aid, False)
        changed = True

    batch.changed |= changed
    batch.flush |= need_flush
    if sync_bind_args is not None:
        batch.binding = sync_bind_args
    if notify_msg:
        batch.notices.append(notify_msg)
    return out


def _reuse_attempt_meta_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    ep_host: Mapping[str, Any] | None,
    aid: str,
    sched_job: dict[str, Any],
    eff_tm: float | None,
    max_cu_v: float | None,
    res_cu: float,
) -> tuple[str, bool, int, bool, dict[str, Any]]:
    accel = str(card.get("accel") or (ep_host.get("accel") if ep_host else None) or "CPU")
    hm = bool(card.get("high_mem"))
    cu_r, cu_src = _resolve_effective_cu_rate(accel, cu_rate=(ep_host.get("cu_rate") if ep_host else None))
    lease_gen = int(card.get("lease_gen") or 0) + 1
    work_dir = lease_work_dir(aid)
    req_drive = sched_job["drive_plan"]["mode"] in ("auto", "legacy")
    att_meta: dict[str, Any] = {
        "accel": accel,
        "cu_rate_source": cu_src,
        "lease_gen": lease_gen,
        "work_dir": work_dir,
        "jobs_name": sched_job["jobs_name"],
        "warm_reuse": True, "drive_plan": sched_job["drive_plan"],
        "require_drive_sync": req_drive,
    }
    if sched_job["drive_plan"]["mode"] == "auto":
        att_meta["drive_result"] = dict(version=1, state="preparing")
    _add_lease_limits(att_meta, cu_r, eff_tm, max_cu_v)
    if res_cu > 0.0:
        att_meta["reserved_cu"] = res_cu
    att_meta.update(slot_resources(sched_job["hints"]))
    return accel, hm, lease_gen, req_drive, att_meta


def _append_target(conn, pid, grab, card, now, lease_id, instance_id):
    """每台 VM 仅复核一次物理租约、活跃槽和 Agent 多槽协议。"""
    hid = card.get("host_id")
    name = card.get("session_name")
    from .. import ephemeral as EP
    from ..state import load_json
    rec = load_json(EP._file(hid), None) if hid else None
    pl = (rec or {}).get("pool_lease") or {}
    if (not rec or _vm_stopping(card, rec) or rec.get("state") != "online" or not rec.get("synced_once") or rec.get("host_id") != hid
            or pl.get("slot_protocol") != 1 or pl.get("instance_id") != instance_id or len(pl.get("active_slots") or []) != len(card_slots(card))
            or rec.get("colab_pool") != pid or card.get("append_cancel")
            or not all(_running_lease_matches(rec, slot, hid, instance_id) for slot in card_slots(card))):
        raise ColabPoolError(409, "等待当前实例确认多槽协议和在跑租约")
    if (grab.get("lease_frozen") or supply_blocked(pid, now) or card.get("state") != "busy" or not instance_id
            or (grab.get("warm_cards") or {}).get(name) is not card or not is_pool_owned_session(name, grab, pool_id=pid)
            or card.get("missing_count") or card.get("identity_conflict") or card.get("last_cleanup") or card.get("release_claimed")
            or instance_id != card.get("instance_id") or lease_id != card.get("lease_id")
            or any(c.get("state") != "busy" for c in card_slots(card))
            or any(c.get("sync_failed") or c.get("compute_state") == "ended"
                   or c.get("reset_release") or c.get("rescue_started_at") or c.get("drive_stage") == "rescuing"
                   or c.get("guard_state") in ("rescuing", "releasing", "fallback")
                   for c in (card, *card_slots(card), pl, *pl["active_slots"]))):
        raise ColabPoolError(409, "当前实例无法追加槽位")
    lease = conn.execute("SELECT meta_json FROM colab_leases WHERE pool_id=? AND host_id=? AND instance_id=? "
                         "AND lease_id=? AND state='active' AND (expires_at IS NULL OR expires_at>?)",
                         (pid, hid, instance_id, lease_id, now)).fetchone()
    if not lease:
        raise ColabPoolError(409, "原物理租约已失效")
    live = conn.execute("SELECT attempt_id,meta_json FROM colab_attempts WHERE pool_id=? AND host_id=? "
                        "AND instance_id=? AND status='running'", (pid, hid, instance_id)).fetchall()
    if not live or {r[0] for r in live} != {c.get("attempt_id") for c in card_slots(card)}:
        raise ColabPoolError(409, "活跃槽位已变化")
    return _json_loads_dict(lease[0]), live


def _pack_candidate(conn, pid, grab, card, now, job_id, board_jobs, room, history, prepared, held_cu, context):
    """定向派发复核单个任务，自动派发共用公平队列，按同一物理租约增量预筛 CU。"""
    if job_id is None:
        jobs = _warm_jobs_in_conn(conn, pid, grab, card, now, board_jobs, history, context, held_cu)
    else:
        job = _recheck_warm_job(conn, pid, grab, card, job_id, now, board_jobs, history, context)
        jobs = [job] if job else []
    policy = DP.policy(conn, pid, now)
    for job in jobs:
        request = room.fit(job, history)
        if not request:
            continue
        plan = DP.plan_for(job, policy)
        if not plan or (plan["mode"] in ("auto", "off") and not prepared and card.get("sync_protocol") != 1):
            continue
        # 旧协议按项目共享工作区，拼卡仍要求同一输入源和绑定代次。
        current = room.inputs.get((job["submitted_by"], job["project"]))
        if current is not None and plan.get("pull") and DP.personal_plan(current) != DP.personal_plan(plan):
            continue
        jid = job["job_id"]
        replaced = _superseded_grabs(grab, set(), jid)
        replaceable = _replaceable_grab_task_ids_for_job(pid, grab, jid) if replaced else set()
        if any(t["status"] in INFLIGHT_GRAB_STATES and t["id"] not in replaceable for t in replaced):
            continue
        if job_id is None and not _recheck_warm_job(conn, pid, grab, card, jid, now, board_jobs, history, context):
            continue
        job["drive_plan"] = plan
        return job, request, replaced, replaceable
    raise ColabPoolError(409, "当前没有符合拼卡策略、调度条件和实时余量的任务")


def _fill_reservation(meta, request):
    """保留清单声明用于拆账，缺项才用准入时的历史估算补齐。"""
    for key, value in request.items():
        if not meta.get(key):
            meta[key] = value


def append_slot_in_tx(conn, pid, grab, card, job_id, now, *, attempt_id, lease_id, instance_id,
                      board_jobs=None, prepared=False, history=((), ()), context=None):
    """在同一写事务内完成准入和绑定。自动选单只允许在写入前跳过不可拼的卡。"""
    hid, name = card.get("host_id"), card.get("session_name")
    try:
        meta, live = _append_target(conn, pid, grab, card, now, lease_id, instance_id)
        room = packing_room(conn, pid, grab, card, now, history)
        if not room:
            raise ColabPoolError(409, "策略或实时资源不允许拼卡")
        if job_id is None and context is None:
            context = _QueueRound()
        job, request, replaced, replaceable = _pack_candidate(
            conn, pid, grab, card, now, job_id, board_jobs, room, history, prepared, meta.get("reserved_cu") or 0, context)
        _require_project_active(job["project"])
    except ColabPoolError:
        if job_id is not None:
            raise
        return None
    job_id, plan = job["job_id"], job["drive_plan"]
    tm, cu, idle = _pool_defaults_in_conn(conn, pid)
    timeout, limit = _effective_job_limits(job["hints"], default_timeout_min=tm, default_max_cu=cu)
    ok, increment, reason = _reserve_cu_check_in_conn(conn, pid, limit, now, submitted_by=job["submitted_by"], grab=grab, lease_id=lease_id,
                                                      exclude_task_ids=replaceable, budget=context.budget if context else None)
    if not ok:
        raise ColabPoolError(409, reason)
    meta["reserved_cu"] = round((meta.get("reserved_cu") or 0) + increment, 4)
    if not _claim_queued_job_in_tx(conn, attempt_id, hid, job_id, now):
        raise ColabPoolError(409, "任务状态已变化")
    _absorb_grabs_in_tx(grab, now, replaced, name, replaceable, online=True)
    for aid, raw in live:
        am = _json_loads_dict(raw)
        if not am.get("shared"):
            _fill_reservation(am, room.reservations[aid])
            am.update(shared=True, lease_id=lease_id)
            conn.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id=?", (_json_dumps(am), aid))
    conn.execute("UPDATE colab_leases SET meta_json=?, heartbeat_at=? WHERE lease_id=?", (_json_dumps(meta), now, lease_id))
    attempt = _Attempt(pid, attempt_id, job_id, job["project"], job["jobs_name"], job["job_name"], hid, instance_id, job["submitted_by"])
    _, _, _, required, am = _reuse_attempt_meta_in_tx(conn, pid, card, meta, attempt_id, job, timeout, limit, limit or 0)
    gen = max(c.get("lease_gen") or 1 for c in card_slots(card)) + 1
    am.update(shared=True, lease_id=lease_id, lease_gen=gen)
    _fill_reservation(am, request)
    _bind_active_attempt_in_tx(conn, attempt, now, am, None, None, append_to=lease_id)
    if not card.get("slot_states"):
        card["slot_batch"] = True
        card["slot_states"] = [dict(card, shared_slot=True)]
    slot = {k: card.get(k) for k in ("host_id", "instance_id", "lease_id", "vm_launch_op_id", "session_name",
                                     "endpoint", "origin_op_id", "adopted", "attach_by", "guard_version", "accel", "high_mem")}
    slot.update({k: job[k] for k in ("job_id", "job_name", "project", "submitted_by", "jobs_name")})
    slot.update(shared_slot=True, attempt_id=attempt_id, assigned_at=now, lease_gen=gen,
                require_drive_sync=required, sync_mode=plan["mode"], result_state="unknown")
    if plan["mode"] == "auto":
        slot["drive_stage"] = "ready"
    card["slot_states"].append(slot)
    payload = dict(slot, pool_id=pid, gen=gen, append_slot=True, **_execution_copy(job), idle_release_s=effective_idle_release_s(slot, idle),
                timeout_min=timeout, task_deadline_s=timeout*60+30 if timeout else None)
    _reserve_start(slot, payload, now, job)
    if plan["mode"] == "auto" and not prepared:
        DP.reserve(slot, plan, now, hot=True, conn=conn, pid=pid)
    if context:
        context.bound(grab, job_id, hid, max(meta["reserved_cu"], limit or 0.), append=True)
    return dict(payload)


def reserve_packed_in_tx(conn, pid, grab, card, now, board_jobs, history, *, job_id=None, context=None):
    """自动调度与定向派发共用追加槽的唯一绑定和派发协议。"""
    if not _online_pool_agent_host(card.get("host_id"), card.get("instance_id"), t=now):
        return None
    payload = append_slot_in_tx(conn, pid, grab, card, job_id, now, attempt_id=f"att-{uuid.uuid4().hex[:12]}",
                                lease_id=card.get("lease_id"), instance_id=card.get("instance_id"),
                                board_jobs=board_jobs, history=history, context=context)
    if payload:
        return dict(payload, bound=True, warm_reuse=True, payload=payload)
    return None


def _reserve_start(card, payload, now, job=None):
    """把完整指令和截止时刻与任务绑定一同提交，初发中断后由巡检原样重派。"""
    DP.materialize(payload)
    card.pop("compute_state", None)
    job = job or {}
    binding = dict(gen=payload["gen"], append=bool(payload.get("append_slot")),
                   est_min=job.get("est_min"), cut_min=job.get("cut_min"))
    if not binding["append"]:
        binding["previous"] = dict(idle_since=card.get("idle_since"), lease_id=card.get("lease_id"), lease_gen=card.get("lease_gen") or 0,
                                   cleaned_attempt_id=card.get("cleaned_attempt_id"))
    card.pop("cleaned_attempt_id", None)
    card.update(state="start_pending", start_requests={},
                start_binding=binding,
                start_deadline=round(now + 120, 3), start_op_payload=payload)


def confirm_running(card):
    """启动回执、同步和巡检已核准本代正在运行。"""
    decision = transition(card, "running", evidence={"lease_matched": True})
    if not decision.allowed:
        return False
    card.pop("recovery_keep", None)
    card.update(state=decision.state, warm_agent_ready=True, agent_launched=True, start_fail_count=0)
    if card.get("drive_stage") == "ready":
        card["drive_stage"] = "running"
    for key in (*START_FIELDS, "hold_from", "reconcile_reason"):
        card.pop(key, None)
    return True


def _reserve_online_warm_card_reuse_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    job: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    ep_host: Mapping[str, Any] | None = None,
    history=None,
    context: _QueueRound | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """在单事务内为已在线的 warm_idle 热卡原子预约下一单串行租约（复用同一物理 VM 与 instance_id，#1171 / P0-01 / P0-04）。"""
    if grab.get("lease_frozen"):
        return {"bound": False, "reason": "整池处于切主冻结态"}
    if not is_pool_owned_session(card.get("session_name"), grab, pool_id=pid):
        return {"bound": False, "reason": "热卡归属尚未确认"}
    if supply_blocked(pid, now) or result_release_decision(card, now=now) != "allow" or _vm_stopping(card):
        return {"bound": False, "reason": "供给端或结果尚未完成核对"}
    if card.get("state") != "warm_idle" or pending_cancel(card):
        return {"bound": False, "reason": f"热卡当前状态为 {card.get('state')}"}
    hid = str(card.get("host_id") or "").strip()
    iid = str(card.get("instance_id") or (ep_host.get("instance_id") if ep_host else "") or "").strip() or None
    if not hid:
        return {"bound": False, "reason": "热卡缺少 host_id"}
    if card.get("recovery_keep") and not _online_pool_agent_host(hid, iid, t=now):
        return {"bound": False, "reason": "等待原实例重新同步"}
    jid = int(job["job_id"])
    sname = str(card.get("session_name") or hid)
    replaced_tasks = _superseded_grabs(grab, exclude_task_ids, jid)
    unpolled_replaceable = _replaceable_grab_task_ids_for_job(pid, grab, jid, exclude_task_ids=exclude_task_ids)
    excl_tids = set(exclude_task_ids) | unpolled_replaceable
    sched_job = _recheck_warm_job(conn, pid, grab, card, jid, now, board_jobs, history, context)
    if sched_job is None:
        return {"bound": False, "reason": "任务不再满足调度条件"}
    proj = sched_job["project"]
    jname = sched_job["job_name"]
    sub = str(sched_job["submitted_by"] or colab_pool_owner(pid) or "")
    _require_project_active(proj)
    _require_member_in_tx(conn, pid, sub)

    def_tm, def_cu, idle_s = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(sched_job["hints"], default_timeout_min=def_tm, default_max_cu=def_cu)
    aid = f"att-{uuid.uuid4().hex[:12]}"
    lid = f"lease-{uuid.uuid4().hex[:12]}"
    cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(
        conn, pid, max_cu_v, now, submitted_by=sub, grab=grab, exclude_attempt_id=aid, exclude_task_ids=excl_tids,
        budget=context.budget if context else None,
    )
    if not cu_ok:
        return {"bound": False, "budget_blocked": True, "reason": cu_why}
    try:
        _max_c, reuse_lid = _check_pool_capacity_in_tx(
            conn, pid, hid, now, allow_upgrade_idle_host=True, grab=grab, exclude_task_ids=excl_tids,
        )
    except ColabPoolError as exc:
        return {"bound": False, "capacity_full": True, "reason": exc.msg}

    plan = DP.plan_for(sched_job, DP.policy(conn, pid, now))
    if plan is None or (plan["mode"] in ("auto", "off") and card.get("sync_protocol") != 1):
        return {"bound": False, "reason": "同步准备需要已升级的受管实例"}
    sched_job["drive_plan"] = plan
    if not _claim_queued_job_in_tx(conn, aid, hid, jid, now):
        return {"bound": False, "reason": "任务状态并发变更"}

    _, hm, lease_gen, req_drive, attempt_meta = _reuse_attempt_meta_in_tx(conn, pid, card, ep_host, aid, sched_job, eff_tm, max_cu_v, res_cu)
    card.update(require_drive_sync=req_drive, result_state="unknown")
    attempt = _Attempt(pid, aid, jid, proj, sched_job["jobs_name"], jname, hid, iid, sub)
    lid = _bind_active_attempt_in_tx(conn, attempt, now, attempt_meta, reuse_lid, lid)

    _absorb_grabs_in_tx(grab, now, replaced_tasks, sname, unpolled_replaceable, online=True)

    payload = {
        "pool_id": pid,
        "instance_id": iid,
        "lease_id": lid,
        "attempt_id": aid,
        "gen": lease_gen,
        "job_id": jid,
        "project": proj,
        "submitted_by": sub,
        "jobs_name": sched_job["jobs_name"],
        "job_name": jname,
        **_execution_copy(sched_job),
        "high_mem": hm, "sync_mode": plan["mode"],
        "idle_release_s": effective_idle_release_s(dict(card, lease_gen=lease_gen), idle_s),
        "require_drive_sync": req_drive,
        **({"timeout_min": eff_tm, "task_deadline_s": round(float(eff_tm) * 60.0 + 30.0, 1)} if eff_tm is not None else {}),
    }
    _reserve_start(card, payload, now, sched_job)
    if plan["mode"] == "auto":
        card["previous_lease_id"] = card.get("lease_id")
    card.update(
        lease_id=lid,
        lease_gen=lease_gen,
        job_id=jid,
        attempt_id=aid,
        project=proj,
        submitted_by=sub,
        jobs_name=sched_job["jobs_name"],
        job_name=jname,
        vm_reused=True,
        agent_launched=True,
        idle_since=None,
        assigned_at=round(now, 3),
    )
    DP.reserve(card, plan, now, hot=True, conn=conn, pid=pid)
    if context:
        context.bound(grab, jid, hid, res_cu)
    DB.colab_bump_gen(conn, pool_id=pid)
    return {
        "bound": True,
        "warm_reuse": True,
        "pool_id": pid,
        "host_id": hid,
        "instance_id": iid,
        "lease_id": lid,
        "attempt_id": aid,
        "job_id": jid,
        "project": proj,
        "submitted_by": sub,
        "job_name": jname,
        "gen": lease_gen,
        "payload": payload,
    }


def _verify_start_dispatch_preconditions(
    pid: str,
    hid: str,
    iid: str | None,
    lid: str,
    aid: str,
    jid: int,
    proj: str,
    lease_gen: int,
    now: float,
    request_id: str,
) -> tuple[bool, str]:
    """初次派发与每次 start_pending 重派前的统一终检（P1-C）：主租约、切主冻结、当前成员、项目归档与四元组预约仍有效。"""
    if not LS.primary():
        return False, "standby"
    if is_pool_dispatch_frozen(pid, t=now):
        return False, "frozen"
    with DB.colab_write_tx("终检并登记启动在途") as rconn:
        prow = rconn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if prow is None:
            return False, "no_pool"
        pstate, grab = _pool_grab(prow)
        if not LS.primary():
            return False, "standby"
        switched, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=str(prow[1]))
        if switched:
            _save_grab_in_tx(rconn, pid, pstate, grab, now)
        if grab.get("lease_frozen"):
            return False, "frozen"
        start = _StartIdentity(pid, hid, iid, lid, aid, jid, lease_gen, request_id)
        vm, c = _pending_start(grab, start)
        if (not c or not vm or c.get("project") != proj or vm.get("missing_count") or vm.get("identity_conflict")
                or not accepts_submitter(vm, c)
                or _vm_stopping(vm) or not is_pool_owned_session(vm.get("session_name"), grab, pool_id=pid)):
            return False, "stale_card"
        if c.get("start_accepted_at") is not None:
            return False, "accepted"
        if c.get("start_deadline") and now >= c["start_deadline"]:
            return False, "start_timeout"
        if _append_reservation(c) and c is vm:
            return False, "awaiting_reconcile"
        if c.get("shared_slot") and any(s is not c and s.get("state") != "busy" for s in card_slots(vm)):
            return False, "awaiting_reconcile"
        if c.get("sync_mode") == "auto" and c.get("drive_stage") != "ready":
            return False, "preparing" if c.get("drive_stage") == "preparing" else "awaiting_reconcile"
        active = rconn.execute(
            "SELECT 1 FROM colab_leases l JOIN colab_attempts a ON a.pool_id=l.pool_id AND a.host_id=l.host_id "
            "AND a.instance_id=l.instance_id WHERE l.pool_id=? AND l.host_id=? AND l.instance_id=? AND l.lease_id=? "
            "AND l.state='active' AND (l.expires_at IS NULL OR l.expires_at>?) "
            "AND a.attempt_id=? AND a.job_id=? AND a.status='running'", (pid, hid, iid, lid, now, aid, jid)).fetchone()
        if not active:
            return False, "stale_lease"
        if not DP.valid_start(rconn, pid, c):
            return False, "binding_revoked"
        jrow = rconn.execute(
            "SELECT status, current_attempt_id, submitted_by, hints_json FROM colab_jobs WHERE job_id = ? AND pool_id = ?",
            (jid, pid),
        ).fetchone()
        if jrow is None or str(jrow[0]) != "running" or str(jrow[1] or "") != aid:
            return False, "job_changed"
        sub = str(jrow[2] or colab_pool_owner(pid) or "").strip()
        if sub and not _is_member_in_conn(rconn, pid, sub):
            return False, "member_revoked"
        if _is_project_archived(proj):
            return False, "project_archived"
        targets, _ = job_targets(_json_loads_dict(jrow[3]), _pool_effective_targets(prow, grab))
        if not _session_matches_targets(vm, targets):
            if settle_unstarted(rconn, vm, c, now):
                _save_grab_in_tx(rconn, pid, pstate, grab, now)
                return False, "target_revoked"
            return False, "awaiting_reconcile"
        if start_excluded(c):
            if not fits_lifetime(c["start_binding"], vm, now):
                return False, "lifetime"
            if not _reserve_cu_check_in_conn(rconn, pid, None, now, submitted_by=sub, ps=pstate)[0]:
                return False, "budget"
        # 与撤销未投递预约互斥。中断后的重派可能与旧请求并发，单次拒收无法证明另一请求未执行。
        requests = c.setdefault("start_requests", {"prior": "unknown"})
        if not request_id or request_id in requests:
            return False, "invalid_request"
        requests[request_id] = "pending"
        _save_grab_in_tx(rconn, pid, pstate, grab, now)
    return True, ""


@dataclass(frozen=True)
class _StartIdentity:
    """启动指令的租约身份，核对回执时沿用派发时的代次。"""

    pid: str
    hid: str
    iid: str | None
    lid: str
    aid: str
    jid: int
    lease_gen: int
    request_id: str


def _pending_start(grab, start, *, receipt=False):
    for name, slot in slot_items(grab):
        if (slot.get("job_id") != start.jid or slot.get("attempt_id") != start.aid
                or slot.get("instance_id") != start.iid or slot.get("host_id") != start.hid
                or slot.get("lease_id") != start.lid):
            continue
        binding = slot.get("start_binding") or {}
        if receipt:
            if (binding.get("gen") != start.lease_gen
                    or slot.get("start_requests", {}).get(start.request_id) != "pending"):
                continue
        elif slot.get("state") != "start_pending" or slot.get("lease_gen") != start.lease_gen:
            continue
        return grab["warm_cards"][name], slot
    return None, None


def _accept_start_ack(start: _StartIdentity, now: float, ack: Mapping[str, Any], jname: str, proj: str) -> dict[str, Any]:
    """仅在命中待启动热卡后切换项目绑定。"""
    ack_d = _mapping_or_empty(ack.get("data"))
    if not _matches_echo(ack_d, start.iid, start.aid, start.lid, start.lease_gen):
        return dict(ok=False, pending_reconcile=True, attempt_id=start.aid)
    ack_wd = str(ack_d.get("work_dir") or "").strip()
    ack_jn = str(ack_d.get("jobs_name") or "").strip()
    ack_running = str(ack_d.get("warm_state") or "") == "busy" and str(ack_d.get("stage") or "") == "running"
    matched_card = confirmed = False
    with DB.colab_write_tx("确认 Colab 热卡租约启动回执") as conn:
        prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (start.pid,)).fetchone()
        if prow is not None:
            pstate, grab = _pool_grab(prow)
            switched, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=start.pid, owner=str(prow[1]))
            vm, c = _pending_start(grab, start, receipt=True)
            if c is not None:
                _sync_attempt_paths_in_tx(conn, start.aid, ack_wd, ack_jn)
                c["start_requests"][start.request_id] = "accepted"
                allowed = may_have_started(c) and not grab.get("lease_frozen") and not c["start_binding"].get("safe_failure")
                matched_card = c is vm and allowed
                confirmed = ack_running and allowed and confirm_running(c)
                if not confirmed:
                    c.setdefault("start_accepted_at", round(now, 3))
            if switched or c is not None:
                _save_grab_in_tx(conn, start.pid, pstate, grab, now)
    # 仅在事务内精确命中待启动热卡时才条件更新 ephemeral 绑定，杜绝迟到 ACK 错绑
    if matched_card:
        from .. import ephemeral as EP
        EP.sync_pool_attempt_binding(
            start.hid, start.iid, job_id=start.jid, attempt_id=start.aid, materialized_job=jname,
            project=proj, lease_id=start.lid, clear_stale_jobs=True,
        )
    return {
        "ok": True, "pool_id": start.pid, "host_id": start.hid, "lease_id": start.lid, "attempt_id": start.aid,
        "job_id": start.jid, "project": proj, "job_name": jname, "gen": start.lease_gen,
        "confirmed_running": confirmed, "ack": dict(ack),
    }


def _reject_start_ack(start: _StartIdentity, now: float, ack: Mapping[str, Any]) -> dict[str, Any]:
    """明确未执行时回滚，其他拒收按代次隔离或等待对账。"""
    # 仅当远端 Agent 明确前置拒收且带 unexecuted=True 证明任务从未执行才回滚 queued；
    # 代次落后（gen <= _lease_gen）或缺少未执行证明的 rc == 2 绝不回排，一律隔离至 reconcile_hold 待对账（防 ACK 丢失 + 自主超时重跑）
    ack_data = _mapping_or_empty(ack.get("data")) if isinstance(ack, Mapping) else {}
    if not _matches_echo(ack_data, start.iid, start.aid, start.lid, start.lease_gen):
        return dict(ok=False, rolled_back=False, pending_reconcile=True, attempt_id=start.aid)
    explicit_unexecuted = (
        isinstance(ack, Mapping)
        and ack.get("ok") is False
        and ack.get("rc") == 2
        and ack_data.get("unexecuted") is True
        and not ack_data.get("accepted") and not ack_data.get("stale_gen")
    )
    ambiguous_rc2 = (
        isinstance(ack, Mapping)
        and ack.get("ok") is False
        and ack.get("rc") == 2
        and not explicit_unexecuted
    )
    err_msg = str((ack.get("error") if isinstance(ack, Mapping) else None) or "pool_lease_start 派发失败")
    if explicit_unexecuted or ambiguous_rc2:
        card_hit = False
        events: list[dict[str, Any]] = []
        with DB.colab_write_tx("按预约身份回滚未执行启动或隔离未知结果") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (start.pid,)).fetchone()
            if prow is not None:
                pstate, grab = _pool_grab(prow)
                vm, c = _pending_start(grab, start, receipt=True)
                if c is not None:
                    c["start_requests"][start.request_id] = "refused" if explicit_unexecuted else "unknown"
                    if explicit_unexecuted:
                        card_hit = settle_start_stop(conn, start.pid, grab, vm["session_name"], c, now, events,
                                                     failure=err_msg)
                    elif may_have_started(c):
                        freeze_card(c, "stale_gen_reject", f"重派启动遇代次落后或未证明未执行拒收（{err_msg}），已隔离防重复执行")
                        c.pop("start_op_payload", None)
                    _save_grab_in_tx(conn, start.pid, pstate, grab, now)
        if events:
            log_events(events, now)
            flush_pool_side_effects(start.pid, t=now)
        if explicit_unexecuted:
            return {"ok": False, "rolled_back": card_hit, "error": err_msg, "attempt_id": start.aid}
        return {
            "ok": False, "rolled_back": False, "reconcile_hold": True, "pending_reconcile": True,
            "error": err_msg, "pool_id": start.pid, "host_id": start.hid, "lease_id": start.lid,
            "attempt_id": start.aid, "job_id": start.jid, "gen": start.lease_gen,
        }
    return {
        "ok": False, "pending_reconcile": True, "error": err_msg,
        "pool_id": start.pid, "host_id": start.hid, "lease_id": start.lid, "attempt_id": start.aid, "job_id": start.jid, "gen": start.lease_gen,
    }


def _dispatch_reserved_pool_lease_start(
    pid: str,
    res: Mapping[str, Any],
    now: float,
    *,
    ep_host: Mapping[str, Any] | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """事务外派发已预约的 pool_lease_start（P0-B / P0-E / P1-C / P1-D / P1-L）：
    - 每次派发/重派前均终检主租约、冻结态、成员与项目权限；
    - accepted 回执保留 start_pending 与 start_deadline，仅在远端已确认 running 才转 busy；
    - 仅当事务内命中匹配热卡才条件更新 ephemeral 绑定；
    - 仅明确拒收（rc == 2）才原子回滚 queued，超时/断连保留 start_pending 待幂等对账。"""
    hid = str(res["host_id"])
    iid = res.get("instance_id")
    lid = str(res["lease_id"])
    aid = str(res["attempt_id"])
    jid = int(res["job_id"])
    proj = str(res["project"])
    jname = str(res["job_name"])
    lease_gen = int(res["gen"])
    payload = dict(res["payload"])
    if iid and not payload.get("instance_id"):
        payload["instance_id"] = iid

    with dispatch_queue.claim(pid, hid) as acquired:
        if not acquired:
            return dict(ok=False, pending_reconcile=True, attempt_id=aid, reason="inflight")
        eh = ep_host if dispatch_fn else ep_host or _online_pool_agent_host(hid, iid, t=now)
        if dispatch_fn is None and eh is None:
            return dict(ok=False, pending_reconcile=True, attempt_id=aid, reason="offline")
        request_id = uuid.uuid4().hex
        pre_ok, pre_why = _verify_start_dispatch_preconditions(pid, hid, iid, lid, aid, jid, proj, lease_gen, now, request_id)
        if not pre_ok:
            if pre_why == "target_revoked":
                return dict(ok=False, rolled_back=True, error="池允许档位已变更", attempt_id=aid)
            # 任一派发都可能丢失回执。失权立即禁止新发，原预约保留到远端确认或超时对账。
            if pre_why in ("frozen", "standby", "preparing", "awaiting_reconcile", "binding_revoked",
                           "member_revoked", "project_archived"):
                return {"ok": False, "deferred_frozen": True, "reason": pre_why, "attempt_id": aid}
            return {"ok": False, "aborted": True, "reason": pre_why, "attempt_id": aid}

        payload.update(current_idle_policy(pid))
        try:
            if dispatch_fn is not None:
                ack = dispatch_fn(hid, "pool_lease_start", payload)
            else:
                from .. import link as LK
                ack = LK.link_for(cast(dict, eh)).op("pool_lease_start", payload)
        except Exception as exc:  # noqa: BLE001
            dispatch_queue.failed(pid, "start", exc)
            ack = {"ok": False, "rc": 255}

        start = _StartIdentity(pid, hid, iid, lid, aid, jid, lease_gen, request_id)
        if isinstance(ack, Mapping) and ack.get("ok"):
            return _accept_start_ack(start, now, ack, jname, proj)
        return _reject_start_ack(start, now, ack)


def dispatch_pool_lease_start(
    pool_id: str,
    host_id: str,
    job_id: int,
    *,
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """在已在线的 Colab 池热卡上原地派发下一任务租约（#1171 / P0-01 / P0-04）。"""
    LS.need("派发 Colab 池热卡租约")
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    hid = str(host_id or "").strip()
    if not hid:
        raise ColabPoolError(400, "缺少目标热卡 host_id")
    now = util.now() if t is None else float(t)
    ep_host = _online_pool_agent_host(hid, t=now) if dispatch_fn is None else None
    if dispatch_fn is None and ep_host is None:
        raise ColabPoolError(409, f"Colab 池热卡 {hid} 当前未在线，无法原地派发 pool_lease_start")
    board_jobs = _prefetch_board_deps_for_pool(pid, now)
    history = packing_history(pid, now)

    res_bound: dict[str, Any] = {}
    with PJ._reg_locked():
        _expire_stale_leases_committed(pid, now)
        with DB.colab_write_tx("原子签发 Colab 热卡复用租约") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is None:
                raise ColabPoolError(404, f"找不到 Colab 池 {pid}")
            pstate, grab = _pool_grab(prow)
            if grab.get("lease_frozen"):
                raise ColabPoolError(409, f"Colab 池 {pid} 处于切主冻结态，禁止派发新租约")
            card = next(
                (c for c in (grab.get("warm_cards") or {}).values() if isinstance(c, dict) and str(c.get("host_id") or "") == hid),
                None,
            )
            if card is None:
                raise ColabPoolError(409, "未登记本池热卡")
            elif card.get("state") not in ("warm_idle", "busy"):
                raise ColabPoolError(409, f"热卡 {hid} 当前处于 {card.get('state')}，禁止派发新租约")
            jrow = conn.execute(
                "SELECT j.job_id, j.queue_id, j.project, q.jobs_name, j.name, j.line, j.cmd, j.submitted_by, "
                "j.created_at, j.pos, j.est_min, j.hints_json, q.par, j.status "
                "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
                "WHERE j.job_id = ? AND j.pool_id = ?",
                (int(job_id), pid),
            ).fetchone()
            if jrow is None:
                raise ColabPoolError(404, f"Colab 池 {pid} 中找不到任务 job_id={job_id}")
            if str(jrow[13]) != "queued":
                raise ColabPoolError(409, f"任务 {jrow[4]} 当前状态为 {jrow[13]}，无法热卡复用启动")
            job = _row_to_sched_job(jrow[:13], pid)
            if card["state"] == "busy":
                res_bound = reserve_packed_in_tx(conn, pid, grab, card, now, board_jobs, history, job_id=job_id) or {}
            else:
                res_bound = _reserve_online_warm_card_reuse_in_tx(
                    conn, pid, card, job, grab, now, ep_host=ep_host, board_jobs=board_jobs, history=history,
                )
            if not res_bound.get("bound"):
                raise ColabPoolError(409, str(res_bound.get("reason") or f"热卡 {hid} 无法派发任务 {job['job_name']}"))
            _save_grab_in_tx(conn, pid, pstate, grab, now)

    disp = _dispatch_reserved_pool_lease_start(pid, res_bound, now, ep_host=ep_host, dispatch_fn=dispatch_fn)
    if not disp.get("ok"):
        if disp.get("rolled_back"):
            raise ColabPoolError(409, f"热卡 {hid} 拒收租约并已回滚：{disp.get('error')}")
        # ACK 超时/执行结果未知：绝不回滚为 queued，返回 pending_reconcile 等待幂等重试与对账
        return disp
    return disp


def dispatch_pool_lease_reset(
    pool_id: str,
    host_id: str,
    *,
    lease_id: str = "",
    attempt_id: str = "",
    gen: int | None = None,
    release: bool = False,
    reason: str = "",
    who: str = "system",
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    instance_id: str | None = None,
) -> dict[str, Any]:
    """向在线 Colab 池热卡派发 pool_lease_reset（停进程组、显存归零核查、清理租约目录、转 warm_idle 或释放，#1171）。"""
    LS.need("重置 Colab 池热卡")
    pid = canonical_pool_id(pool_id)
    hid = str(host_id or "").strip()
    if not hid:
        raise ColabPoolError(400, "缺少目标热卡 host_id")
    eff_gen = int(gen) if isinstance(gen, int) and not isinstance(gen, bool) and gen > 0 else 1
    if is_pool_lease_frozen(pid, t=t):
        raise ColabPoolError(409, "池仍冻结，暂缓重置")
    with dispatch_queue.claim(pid, hid) as acquired:
        if not acquired:
            return dict(ok=False, pending_reconcile=True)
        with DB.colab_read_conn() as conn:
            row = _provider_row(conn, pid) if conn else None
        grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab")) if row else {}
        card = next((c for name, c in slot_items(grab) if c.get("attempt_id") == attempt_id
                     and c.get("host_id") == hid and is_pool_owned_session(name, grab, pool_id=pid)), None)
        if (not card or card.get("state") not in ("resetting", "draining_release") or card.get("sync_failed")
                or reset_requests_release(card) != release
                or not _card_matches_pool_lease_identity(card, hid=hid, iid=instance_id or card.get("instance_id"),
                                                         pl_aid=attempt_id, pl_lid=lease_id, pl_gen=eff_gen)):
            raise ColabPoolError(409, "本代租约已变化或正在抢救，取消重派重置")
        if card.get("reset_accepted_gen") == eff_gen:
            return dict(ok=True, idempotent_replay=True)
        payload = {
            **current_idle_policy(pid),
            "pool_id": pid,
            "instance_id": card["instance_id"],
            "lease_id": str(lease_id or ""),
            "attempt_id": str(attempt_id or ""),
            "gen": eff_gen,
            "release": bool(release),
            "reason": str(reason or ""),
            "who": str(who or "system"),
        }
        if card.get("reset_idle_only"):
            payload["idle_only"] = True
        if dispatch_fn is not None:
            ack = dict(dispatch_fn(hid, "pool_lease_reset", payload))
        else:
            ep_host = _online_pool_agent_host(hid, card["instance_id"], t=t)
            if ep_host is None:
                raise ColabPoolError(409, f"Colab 池热卡 {hid} 当前未在线，无法派发 pool_lease_reset")
            from .. import link as LK
            ack = dict(LK.link_for(ep_host).op("pool_lease_reset", payload, timeout=15.0))
        data = _mapping_or_empty(ack.get("data"))
        if (ack.get("ok") and data.get("release", release) == release
                and _matches_echo(data, card["instance_id"], attempt_id, lease_id, eff_gen)):
            with DB.colab_write_tx("记录本代重置已送达") as conn:
                row = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
                if row:
                    ps, current = _pool_grab(row)
                    for _, slot in slot_items(current):
                        if (slot.get("state") in ("resetting", "draining_release") and not slot.get("sync_failed")
                                and slot.get("instance_id") == card["instance_id"] and slot.get("reset_gen") == eff_gen
                                and slot.get("reset_attempt_id") == attempt_id and slot.get("reset_lease_id") == lease_id):
                            slot["reset_accepted_gen"] = eff_gen
                            _save_grab_in_tx(conn, pid, ps, current, util.now() if t is None else t)
                            break
        return ack
