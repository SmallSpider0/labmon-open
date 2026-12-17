"""热卡冷启、在线复用、执行同步与租约重置。"""
from __future__ import annotations

import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, cast

from .. import fleetgrab as FG
from .. import lease as LS
from .. import projects as PJ
from .. import store as DB
from .. import util
from ..records import log_events

from . import drive_plan as DP
from .attempts import (
    _check_pool_capacity_in_tx, _enter_releasing_in_tx, _expire_stale_leases_committed,
    _extract_ephemeral_job_log, _save_tail_in_tx, _sync_lease_scope_aid, _grab_already_delivered, _is_project_archived, _job_matches_card,
    _job_schedulable_in_conn, _online_pool_agent_host, _prefetch_board_deps_for_pool,
    _record_attempt_finish_in_tx, _replaceable_grab_task_ids_for_job, _require_project_active,
    _row_to_sched_job, _set_attempt_kill_stage_in_tx, _update_attempt_meta_in_tx,
)
from .billing import (
    _effective_job_limits, _pool_defaults_in_conn, _reserve_cu_check_in_conn, _resolve_effective_cu_rate,
)
from .model import (
    _card_submitter, ColabPoolError, GRAB_LAUNCH_GRACE_S, _ACCEL_CANON, _json_dumps, _json_loads_dict, _mapping_or_empty,
    _new_host_id_for_session, _norm_colab_grab, _provider_row,
    _queue_cancel_in_tx, _queue_outbox_in_tx, _record_processed_op, _save_grab_in_tx, canonical_pool_id,
    colab_pool_owner, is_colab_pool_id, lease_work_dir, is_pool_owned_session,
)
from .pools import _POOL_SELECT, _is_member_in_conn, _pool_grab, _require_member_in_tx, ensure_migrated
from .queue import capture_attempt_tail
from .guard import reconcile_guard_report_in_tx, rescue_notice, result_release_decision, supply_blocked
from .model import _notify_colab_grab
from .provider import _ensure_lease_owner_checked_in_tx, flush_pool_side_effects, is_pool_dispatch_frozen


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
        and gt.get("status") not in FG.TERMINAL_STATUSES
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
                gt["last_note"] = f"任务已由在线热卡 {sname} 接手，在途分配迟到将转交或安全释卡" if online else f"任务已改绑热卡 {sname}，在途分配迟到成功将自动转交下一任务或安全释卡"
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
        "cu_rate_source": cu_src,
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


def _enqueue_worker_launch_in_tx(
    conn: sqlite3.Connection,
    launch: _Launch,
    grab: dict[str, Any],
    card: dict[str, Any],
    now: float,
    job: dict[str, Any],
    lid: str,
    init_gen: int,
    idle_s: int,
) -> None:
    data_root = f"/tmp/labmon/{launch.hid}/{launch.iid}"
    jobs_name = str(job["jobs_name"] or "jobs.txt").strip().lstrip("/")
    is_cpu_job = int((job.get("hints") or {}).get("ngpu", 1) or 0) == 0 or str(card.get("accel") or "CPU").strip().upper() == "CPU"
    payload = {
        "pool_id": launch.pid,
        "guard_version": 1,
        "origin_op_id": card.get("origin_op_id"),
        "endpoint": card.get("endpoint"),
        "session_name": launch.sname,
        "host_id": launch.hid,
        "instance_id": launch.iid,
        "lease_id": lid,
        "lease_gen": init_gen,
        "lease_dir": f"/tmp/labmon/leases/{launch.aid}",
        "require_drive_sync": card["require_drive_sync"], "sync_mode": card["sync_mode"],
        "project": job["project"],
        "jobs_name": job["jobs_name"],
        "job_name": job["job_name"],
        "job_id": launch.jid,
        "attempt_id": launch.aid,
        "cmd": job["cmd"],
        "line": job["line"],
        "par": int(job.get("par") or 1),
        "accel": str(card.get("accel") or "CPU"),
        "high_mem": bool(card.get("high_mem")),
        "idle_release_s": int(idle_s),
        "submitted_by": launch.submitted_by,
        "adopted": bool(card.get("adopted")),
        "data_root": data_root,
        "worker_home": f"{data_root}/labmon",
        "local_dir": f"{data_root}/local",
        # 统一冷启首单与热复用单的租约目录布局（/tmp/labmon/leases/<attempt_id>/{work,out,ckpt}），复位清理目录与实际工作目录严格一致
        "root": lease_work_dir(launch.aid),
        "work_dir": lease_work_dir(launch.aid),
        "out_dir": f"/tmp/labmon/leases/{launch.aid}/out",
        "ckpt_dir": f"/tmp/labmon/leases/{launch.aid}/ckpt",
        "jobs_file": f"{lease_work_dir(launch.aid)}/{jobs_name}",
        "is_cpu_only": is_cpu_job,
        **({"timeout_min": launch.timeout_min, "task_deadline_s": round(float(launch.timeout_min) * 60.0 + 30.0, 1)} if launch.timeout_min is not None else {}),
        **({"max_cu": launch.max_cu} if launch.max_cu is not None else {}),
    }
    if card["sync_mode"] == "auto":
        card["prepared_launch"] = payload
        return
    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
    _queue_outbox_in_tx(grab, "launch_worker", payload, launch.op_id, now)


def _reserve_warm_card_launch_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    job: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """阶段 A：独占签发空转预留租约（全新 instance_id + 仅对未投递且可原子撤销的旧抢卡释放占槽 + 不污染正常完成任务，P0-V01/P0-V04/P1-N01/P2-N01）。"""
    from .. import agent as AG
    sname = str(card["session_name"])
    hid = str(card.get("host_id") or _new_host_id_for_session(sname))
    if not is_pool_owned_session(sname, grab, pool_id=pid) or result_release_decision(card, now=now) != "allow":
        return {"bound": False, "reason": "未确认归属或结果尚未交付"}
    # 每次热卡启动/复用任务无条件分配全新唯一 instance_id，彻底隔离前任 Agent 令牌、旧 sync 与旧保活回执
    iid = f"inst-{secrets.token_hex(6)}"
    aid = f"att-{uuid.uuid4().hex[:12]}"
    jid = int(job["job_id"])
    sub = str(job["submitted_by"] or colab_pool_owner(pid) or "")

    qchk = conn.execute("SELECT status FROM colab_jobs WHERE job_id = ? AND status = 'queued'", (jid,)).fetchone()
    if qchk is None:
        return {"bound": False}
    replaced_tasks = _superseded_grabs(grab, exclude_task_ids, jid)
    prov_st = AG.provider_status(pid, t=now)
    if grab.get("lease_frozen") or not (prov_st["online"] and prov_st["reconciled"]):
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

    if not _job_matches_card(job, card):
        return {"bound": False, "card_mismatch": True, "reason": "热卡硬件规格与任务提示不兼容"}

    def_tm, def_cu, idle_s = _pool_defaults_in_conn(conn, pid)
    eff_tm, max_cu_v = _effective_job_limits(job.get("hints"), default_timeout_min=def_tm, default_max_cu=def_cu)
    cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(
        conn, pid, max_cu_v, now, grab=grab, exclude_attempt_id=aid, exclude_task_ids=excl_tids,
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

    init_gen = 1
    card.update(
        host_id=hid,
        instance_id=iid,
        lease_id=lid,
        lease_gen=init_gen,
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
            "lease_gen": init_gen,
            "est_min": job.get("est_min"),
            "timeout_min": eff_tm,
            "max_cu": max_cu_v,
            "par": int(job.get("par") or 1),
        },
    )

    _absorb_grabs_in_tx(grab, now, replaced_tasks, sname, unpolled_replaceable, online=False)

    DP.reserve(card, plan, now, hot=False)
    _enqueue_worker_launch_in_tx(conn, launch, grab, card, now, job, lid, init_gen, idle_s)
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
    active_meta: str,
    reuse_lid: str | None,
    new_lid: str | None,
) -> str:
    conn.execute(
        "INSERT INTO colab_attempts(attempt_id, job_id, pool_id, project, jobs_name, job_name, "
        "host_id, instance_id, submitted_by, status, start_ts, meta_json) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
        (attempt.attempt_id, attempt.job_id, attempt.pool_id, attempt.project, attempt.jobs_name, attempt.job_name, attempt.host_id, attempt.instance_id, attempt.submitted_by, now, active_meta),
    )
    if reuse_lid is not None:
        lid = reuse_lid
        conn.execute(
            "UPDATE colab_leases SET project = ?, job_id = ?, attempt_id = ?, instance_id = COALESCE(?, instance_id), "
            "holder = ?, heartbeat_at = ?, meta_json = ? WHERE lease_id = ? AND state = 'active'",
            (attempt.project, attempt.job_id, attempt.attempt_id, attempt.instance_id, attempt.submitted_by, now, active_meta, lid),
        )
    else:
        lid = new_lid if new_lid is not None else f"lease-{uuid.uuid4().hex[:12]}"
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
    active_meta = _json_dumps(att_meta_d)
    lid = _bind_active_attempt_in_tx(conn, attempt, now, active_meta, reuse_lid, None)
    return lid


def _commit_launching_card_running_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    owner: str,
    sname: str,
    card: dict[str, Any],
    grab: dict[str, Any],
    op_id: str,
    now: float,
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
        if card.get("sync_mode") == "auto":
            card["drive_stage"] = "running"
        card["submitted_by"] = existing_att[0] or sub
        card["attempt_id"] = aid
        # 进入 busy 时保留完整三元组 (instance_id, launch_op_id, attempt_id) 供保活强绑定校验
        card["launch_op_id"] = op_id
        card.pop("pending_job", None)
        card.pop("launch_deadline", None)
        card.pop("process_started", None)
        out_idem = {
            "launched": True, "session_name": sname, "host_id": hid, "instance_id": iid,
            "attempt_id": aid, "lease_id": str(lrow[0]) if lrow else None, "job_id": jid,
            "job_name": job_name, "idempotent_recovered": True,
        }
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
                expected_launch_op_id=op_id,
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
    lid = _bind_launched_attempt_in_tx(conn, attempt, card, now, sname, op_id, pj, eff_tm, max_cu_v, reuse_lid)

    card["state"] = "busy"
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
    card["launch_fail_count"] = 0
    card.pop("pending_job", None)
    card.pop("launch_deadline", None)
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


def _sync_ephemeral_running_logs(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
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
    to_update: list[tuple[str, str, str | None]] = []
    with DB.colab_read_conn() as rconn:
        if rconn is None:
            return 0
        rows = rconn.execute(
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
        if (cur_log or "") == new_log and (cur_last or "") == (new_last or ""):
            continue
        to_update.append((aid_s, new_log, new_last))
    if not to_update:
        return 0
    updated = 0
    with DB.colab_write_tx("同步 Colab 运行中任务日志") as conn:
        for aid, new_log, new_last in to_update:
            updated += _save_tail_in_tx(conn, aid, new_log, new_last, now)
        if updated > 0:
            DB.colab_bump_gen(conn)
    return updated


def _mark_card_resetting_in_tx(
    conn: sqlite3.Connection,
    card: dict[str, Any],
    *,
    hid: str,
    now: float,
    release: bool = False,
) -> dict[str, Any]:
    """统一将已终态热卡置入 resetting 并递增租约代次（彻底取代所有直跳 warm_idle 旁路，P0-C）。"""
    r_gen = int(card.get("lease_gen") or 1) + 1
    r_aid = str(card.get("attempt_id") or card.get("reset_attempt_id") or "")
    r_lid = str(card.get("lease_id") or card.get("reset_lease_id") or "")
    if not r_lid and r_aid:
        lr = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (r_aid,)).fetchone()
        if lr is not None:
            r_lid = str(lr[0])
    r_lid = r_lid or f"lease-{r_aid or hid}"
    DP.start_delivery(card, now)
    card["state"] = "resetting"
    card["lease_gen"] = r_gen
    card["reset_attempt_id"] = r_aid
    card["reset_lease_id"] = r_lid
    card["reset_gen"] = r_gen
    card["reset_release"] = bool(release)
    card["reset_since"] = round(now, 3)
    card.pop("start_op_payload", None)
    card.pop("start_deadline", None)
    return {"lease_id": r_lid, "attempt_id": r_aid, "gen": r_gen, "release": bool(release)}


def _reconcile_ephemeral_terminal_jobs(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
) -> list[str]:
    """在单事务内先严格校验 attempt_id/四元组再提交任务终态，并统一将热卡转入 resetting（彻底零旁路直跳 warm_idle，P0-A / P0-C）。"""
    finished_aids: list[str] = []
    raw_jobs = rec.get("jobs")
    if not isinstance(raw_jobs, list) or not raw_jobs:
        return finished_aids
    term_by_aid: dict[str, Mapping[str, Any]] = {}
    for j in raw_jobs:
        if not (isinstance(j, Mapping) and j.get("id") and str(j.get("status") or "") in ("done", "failed", "killed")):
            continue
        jaid = str(DB.row_attempt_id(j) or "").strip()
        if jaid:
            term_by_aid[jaid] = j
    if not term_by_aid:
        return finished_aids
    scope, _ = _sync_lease_scope_aid(rec)
    # 短任务可能从未出现在 running 心跳里；旧终态会重复上报，只补读当前租约。
    tails = {aid: capture_attempt_tail(pid, hid, iid, aid, now)
             for aid in term_by_aid if not scope or aid == scope}
    with DB.colab_write_tx("原子提交 Colab 池任务终态并转入热卡重置") as conn:
        row_p = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        pstate = _json_loads_dict(row_p[9]) if row_p is not None else {}
        grab = _norm_colab_grab(pstate.get("grab")) if row_p is not None else {}
        a_rows = conn.execute(
            "SELECT a.attempt_id, a.instance_id, a.job_name, a.status, j.current_attempt_id "
            "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
            "WHERE a.pool_id = ? AND a.host_id = ?",
            (pid, hid),
        ).fetchall()
        matched_done_aids: set[str] = set()
        for aid, a_inst, _jname, a_st, cur_job_aid in a_rows:
            if iid and a_inst and str(a_inst) != iid:
                continue
            aid_s = str(aid)
            if str(a_st) in ("done", "failed", "killed", "unknown"):
                matched_done_aids.add(aid_s)
                continue
            if str(a_st) not in ("running", "stopping"):
                continue
            if cur_job_aid and str(cur_job_aid) != aid_s:
                continue
            # 池任务终态严格按 attempt_id 匹配，彻底禁止无身份按名回退
            tj = term_by_aid.get(aid_s)
            if tj is None or tj.get("id") != _jname:
                continue
            st_v = str(tj.get("status") or "failed")
            rc_v = tj.get("rc")
            eff_rc = int(rc_v) if isinstance(rc_v, int) and not isinstance(rc_v, bool) else (0 if st_v == "done" else 1)
            log_t, last_l = (tails[aid_s], None) if tails.get(aid_s) else _extract_ephemeral_job_log(tj)
            fin = _record_attempt_finish_in_tx(
                conn,
                aid_s,
                status=st_v,
                rc=eff_rc,
                log_text=log_t,
                last_line=last_l,
                artifact_dir=str(tj.get("artifact_dir")) if tj.get("artifact_dir") else None,
                now=now,
            )
            matched_done_aids.add(aid_s)
            if not fin.get("already_finished"):
                finished_aids.append(aid_s)
        if matched_done_aids and row_p is not None:
            changed_c = False
            for card in (grab.get("warm_cards") or {}).values():
                # 同时覆盖 busy 与 start_pending 的短任务终态，全部统一转入 resetting（绝不直接回 warm_idle）
                if not (isinstance(card, dict) and card.get("state") in ("busy", "start_pending") and str(card.get("attempt_id") or "") in matched_done_aids):
                    continue
                if iid and card.get("instance_id") and str(card["instance_id"]) != iid:
                    continue
                _mark_card_resetting_in_tx(conn, card, hid=hid, now=now, release=False)
                changed_c = True
            if changed_c:
                _save_grab_in_tx(conn, pid, pstate, grab, now)
    if matched_done_aids:
        # 事务外（且 agent.py 已退出 sync_lock）向在线 Agent 立即派发 pool_lease_reset（失败由巡检重派兜底）
        with DB.colab_read_conn() as rconn:
            rrow = _provider_row(rconn, pid) if rconn is not None else None
        if rrow is not None:
            rgrab = _norm_colab_grab(_json_loads_dict(rrow[0]).get("grab"))
            for c in (rgrab.get("warm_cards") or {}).values():
                if (
                    isinstance(c, Mapping)
                    and c.get("state") == "resetting"
                    and str(c.get("host_id") or "") == hid
                    and (not iid or not c.get("instance_id") or str(c["instance_id"]) == iid)
                    and str(c.get("reset_attempt_id") or "") in matched_done_aids
                ):
                    ep_h = _online_pool_agent_host(hid, iid, t=now)
                    if ep_h is not None:
                        try:
                            from .. import link as LK
                            LK.link_for(ep_h).op("pool_lease_reset", {
                                "pool_id": pid,
                                "instance_id": iid,
                                "lease_id": str(c.get("reset_lease_id") or f"lease-{c.get('reset_attempt_id')}"),
                                "attempt_id": str(c.get("reset_attempt_id") or ""),
                                "gen": int(c.get("reset_gen") or c.get("lease_gen") or 1),
                                "release": bool(c.get("reset_release")),
                                "reason": "任务结束，重置热卡准备复用",
                                "who": "scheduler",
                            }, timeout=15.0)
                        except Exception:  # noqa: BLE001 — 派发失败留由后续 colab_grab_tick 巡检重试
                            pass
    return finished_aids


def on_ephemeral_agent_synced(rec: Mapping[str, Any], *, t: float | None = None) -> dict[str, Any]:
    """EphemeralAgent 上报同步回调（铁律 2 + 铁律 3）：
    1) 先过切主冻结检测（P1-Q01），严禁新主绕过切主冻结直接提交 running/busy；
    2) 仅当 _ephemeral_matches_launch_card 启动凭证精确匹配时才将 launching 热卡提交 running/busy 并回填绑定（P0-Q04/P1-R08）；
    3) 统一调用 _reconcile_ephemeral_terminal_jobs 回写真实终态（P1-N03/P1-Q07）。"""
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

    committed: dict[str, Any] | None = None
    heal_bind: tuple[int | None, str | None, str | None] | None = None
    frozen_blocked = False
    events: list[dict[str, Any]] = []
    if bool(rec.get("synced_once")):
        with DB.colab_write_tx("EphemeralAgent 首次上线确认提交运行态") as conn:
            row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if row is not None:
                owner = str(row[1])
                pstate, grab = _pool_grab(row)
                # 任何状态修改前先检切主并落库冻结，已冻结时严禁提交新 running/busy
                sw, _ = _ensure_lease_owner_checked_in_tx(grab, LS.ident(), now, pid=pid, owner=owner, events=events)
                if sw:
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                if grab.get("lease_frozen"):
                    frozen_blocked = True
                else:
                    hit = next(
                        (
                            (sn, c) for sn, c in (grab.get("warm_cards") or {}).items()
                            if isinstance(c, dict)
                            and c.get("state") == "launching"
                            and str(c.get("host_id") or "") == hid
                            and _ephemeral_matches_launch_card(rec, c)
                        ),
                        None,
                    )
                    if hit is not None:
                        sn, card = hit
                        lop = str(card.get("launch_op_id") or f"sync-{hid}")
                        committed = _commit_launching_card_running_in_tx(conn, pid, owner, sn, card, grab, lop, now)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                    elif not rec.get("pool_job_id") or not rec.get("attempt_id"):
                        ar = conn.execute(
                            "SELECT job_id, attempt_id, job_name, instance_id FROM colab_attempts "
                            "WHERE pool_id = ? AND host_id = ? ORDER BY start_ts DESC LIMIT 1",
                            (pid, hid),
                        ).fetchone()
                        if ar is not None and (not iid or not ar[3] or str(ar[3]) == iid):
                            heal_bind = (int(ar[0]) if ar[0] is not None else None, str(ar[1]), str(ar[2] or "") or None)
        if events:
            log_events(events, now)
        if frozen_blocked:
            return {"ok": True, "frozen_held": True, "committed": None, "finished_attempts": []}
        if committed and committed.get("launched"):
            from .. import ephemeral as EP
            EP.sync_pool_attempt_binding(
                hid, iid,
                job_id=committed.get("job_id"),
                attempt_id=committed.get("attempt_id"),
                materialized_job=committed.get("job_name"),
            )
            flush_pool_side_effects(pid, t=now)
        elif committed and committed.get("aborted"):
            from .. import agent as AG
            AG.revoke_token(hid, instance_id=iid)
        elif heal_bind is not None:
            from .. import ephemeral as EP
            EP.sync_pool_attempt_binding(
                hid, iid,
                job_id=heal_bind[0],
                attempt_id=heal_bind[1],
                materialized_job=heal_bind[2],
            )

    _sync_ephemeral_running_logs(pid, hid, iid, rec, now)
    finished_aids = _reconcile_ephemeral_terminal_jobs(pid, hid, iid, rec, now)
    lease_reconcile = _reconcile_pool_lease_sync(pid, hid, iid, rec, now)
    return {"ok": True, "committed": committed, "finished_attempts": finished_aids, "pool_lease": lease_reconcile}


def _card_matches_pool_lease_identity(
    card: Mapping[str, Any],
    *,
    hid: str,
    iid: str | None,
    pl_aid: str,
    pl_lid: str,
    pl_gen: int | None,
    allow_auto_timeout: bool = False,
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
    use_reset_gen = st in ("resetting", "draining_release") or (st == "reconcile_hold" and card.get("hold_from") == "reset_timeout")
    c_gen_raw = card.get("reset_gen") if use_reset_gen else card.get("lease_gen")
    c_gen = int(c_gen_raw) if isinstance(c_gen_raw, int) and not isinstance(c_gen_raw, bool) else 0
    if active_st or c_gen > 0:
        if pl_gen is None or c_gen <= 0:
            return False
        if pl_gen != c_gen:
            if not (allow_auto_timeout and st in ("busy", "start_pending", "reconcile_hold") and pl_gen == c_gen + 1):
                return False
    c_aid = str(card.get("reset_attempt_id") or card.get("attempt_id") or "").strip()
    if active_st or c_aid:
        if not c_aid or not pl_aid or pl_aid != c_aid:
            return False
    c_lid = str(card.get("reset_lease_id") or card.get("lease_id") or "").strip()
    if active_st or c_lid:
        if not c_lid or not pl_lid or pl_lid != c_lid:
            return False
    return True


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
            if not isinstance(c, Mapping) or c.get("state") not in ("start_pending", "busy", "reconcile_hold"):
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


def _finish_autonomous_timeout_in_tx(
    conn: sqlite3.Connection,
    report: _LeaseReport,
    pl_aid: str,
    pl_gen: int,
    pl_lid: str,
    tail: str | None,
) -> None:
    if pl_aid:
        ar_to = conn.execute("SELECT status, meta_json FROM colab_attempts WHERE attempt_id = ?", (pl_aid,)).fetchone()
        if ar_to is not None and str(ar_to[0]) in ("running", "stopping"):
            am_to = _json_loads_dict(ar_to[1])
            am_to["timeout_stopped"] = True
            am_to["kill_requested"] = True
            conn.execute("UPDATE colab_attempts SET status = 'stopping', meta_json = ? WHERE attempt_id = ?", (_json_dumps(am_to), pl_aid))
            _set_attempt_kill_stage_in_tx(conn, pl_aid, "accepted", release=False, now=report.now)
            _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=124, log_text=tail, now=report.now)
    DP.start_delivery(report.card, report.now)
    report.card["lease_gen"] = pl_gen
    report.card["reset_attempt_id"] = pl_aid
    report.card["reset_lease_id"] = pl_lid
    report.card["reset_gen"] = pl_gen
    report.card["state"] = "resetting"
    report.out["autonomous_timeout_reconciled"] = True
    report.events.append({"kind": "timeout", "host": report.pid, "project": str(report.card.get("project") or ""), "msg": f"热卡 {report.sname} 触发 Agent 自主任务截止超时（attempt={pl_aid}），已受控收尾"})


def _reconcile_start_failure_in_tx(
    conn: sqlite3.Connection,
    report: _LeaseReport,
    ws: str,
    start_safe: bool,
    pl_aid: str,
    reset_err: str,
) -> tuple[bool, tuple[str, str] | None]:
    need_flush = False
    notify_msg = None
    # 仅当热卡处于 start_pending 且远端明确证明未执行（ws == 'start_failed' 且 start_safe=True）才允许回排 queued；
    # 其余任何不确定场景一律隔离至 reconcile_hold 防重复执行！
    if ws == "start_failed" and start_safe and report.card.get("state") == "start_pending":
        if pl_aid:
            conn.execute(
                "UPDATE colab_attempts SET status = 'killed', rc = -1, end_ts = ? "
                "WHERE attempt_id = ? AND status IN ('running', 'stopping')",
                (report.now, pl_aid),
            )
            conn.execute(
                "UPDATE colab_leases SET state = 'released', released_at = ? "
                "WHERE attempt_id = ? AND state IN ('active', 'releasing')",
                (report.now, pl_aid),
            )
            if report.card.get("job_id") is not None:
                conn.execute(
                    "UPDATE colab_jobs SET status = 'queued', current_attempt_id = NULL, last_host = NULL, start_ts = NULL, updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ? AND status IN ('running', 'stopping')",
                    (report.now, int(report.card["job_id"]), pl_aid),
                )
        from .sync import mark_not_started
        mark_not_started(conn, report.card, report.now)
        DP.clear(report.card)
        fc = int(report.card.get("start_fail_count") or 0) + 1
        report.card["start_fail_count"] = fc
        report.card.pop("start_op_payload", None)
        report.card.pop("start_deadline", None)
        report.card.pop("start_accepted_at", None)
        report.card.pop("hold_from", None)
        report.card.pop("reconcile_reason", None)
        report.card["job_id"] = None
        report.card["attempt_id"] = None
        if fc >= 3:
            _enter_releasing_in_tx(
                report.pid, report.owner, report.sname, report.card, report.grab, report.now,
                reason=f"热卡连续 {fc} 次启动租约失败（{reset_err or 'worker 启动异常'}），自动转入两阶段释放",
                events=report.events,
            )
            need_flush = True
        else:
            report.card["state"] = "warm_idle"
            report.card["warm_agent_ready"] = True
            report.card["idle_since"] = round(report.now, 3)
        report.out["start_failed_reconciled"] = True
        DB.colab_bump_gen(conn)
    else:
        report.card["state"] = "reconcile_hold"
        report.card["hold_from"] = report.card.get("hold_from") or "start_uncertain"
        report.card["reconcile_reason"] = f"热卡启动结果未明（{reset_err or 'start_uncertain'}），已隔离防重复执行"
        report.card.pop("start_op_payload", None)
        report.out["start_uncertain_held"] = True
        notify_msg = (report.owner, f"Colab 池 {report.pid} 热卡 {report.sname} 启动结果未明（{reset_err or 'start_uncertain'}），已隔离对账防重复执行")
    return need_flush, notify_msg


def _reconcile_blocked_reset(report: _LeaseReport, stage: str, reset_err: str, drained: bool) -> tuple[bool, bool, tuple[str, str] | None]:
    need_flush = False
    notify_msg = None
    changed = False
    if stage == "sync_failed":
        notice = rescue_notice(report.card)
        if notice:
            notify_msg = (report.owner, notice)
            changed = True
        report.out["sync_failed_held"] = True
    elif report.card.get("state") != "releasing":
        report.card["agent_drained"] = bool(drained)
        report.card["abnormal_release"] = not bool(drained)
        report.card.pop("hold_from", None)
        report.card.pop("reconcile_reason", None)
        _enter_releasing_in_tx(
            report.pid, report.owner, report.sname, report.card, report.grab, report.now,
            reason=f"热卡重置阻断复用（{reset_err or '显存或进程退出未收敛'}），自动转入两阶段释放",
            events=report.events,
        )
        changed = True
        need_flush = True
        report.out["blocked_releasing"] = True
    return changed, need_flush, notify_msg


def _finish_cleaned_lease_in_tx(conn: sqlite3.Connection, report: _LeaseReport, pl_aid: str) -> None:
    # 全仓唯一允许运行后热卡回到 warm_idle 的收敛入口（支持重置超时隔离后收到迟到四元组匹配 cleaned 恢复）
    settled: list[str] = []
    if pl_aid:
        ar = conn.execute("SELECT status FROM colab_attempts WHERE attempt_id = ?", (pl_aid,)).fetchone()
        if ar is not None and str(ar[0]) == "stopping":
            fin = _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=143, now=report.now)
            if not fin.get("already_finished"):
                settled.append(pl_aid)
        # 必须在 _record_attempt_finish_in_tx 之后重读最新 meta_json，避免旧快照覆盖刚写入的 CU 对账字段（Lost Update）
        def _mark_budget_stop_confirmed(am_c: dict[str, Any]) -> bool:
            if am_c.get("budget_stopped") and not am_c.get("budget_stop_confirmed"):
                am_c["budget_stop_confirmed"] = True
                return True
            return False
        _update_attempt_meta_in_tx(conn, pl_aid, _mark_budget_stop_confirmed)
        _set_attempt_kill_stage_in_tx(conn, pl_aid, "cleaned", now=report.now)
    report.card["state"] = "warm_idle"
    DP.clear(report.card)
    report.card["warm_agent_ready"] = True
    report.card["agent_launched"] = True
    report.card["job_id"] = None
    report.card["attempt_id"] = None
    report.card.pop("reset_attempt_id", None)
    report.card.pop("reset_lease_id", None)
    report.card.pop("reset_gen", None)
    report.card.pop("reset_release", None)
    report.card.pop("reset_since", None)
    report.card.pop("hold_from", None)
    report.card.pop("reconcile_reason", None)
    # 保留物理 VM 保活身份 vm_launch_op_id / vm_init_attempt_id，绝不随租约清理销毁
    report.card["idle_since"] = round(report.now, 3)
    report.out["settled_stopping"] = settled


def _reconcile_pool_lease_sync(
    pid: str,
    hid: str,
    iid: str | None,
    rec: Mapping[str, Any],
    now: float,
) -> dict[str, Any]:
    """根据 EphemeralAgent 上报的 pool_lease 状态在单事务内严格四元组 CAS 收敛热卡复用与两阶段释放（#1171 / P0-B~E / P1-B/D/E / P2-C）。"""
    pl = rec.get("pool_lease")
    if not isinstance(pl, Mapping):
        return {}
    ws = str(pl.get("warm_state") or "")
    stage = str(pl.get("stage") or "")
    reset_err = str(pl.get("reset_error") or "").strip()
    pl_aid = str(pl.get("attempt_id") or "").strip()
    pl_lid = str(pl.get("lease_id") or "").strip()
    pl_wd = str(pl.get("work_dir") or "").strip()
    pl_jn = str(pl.get("jobs_name") or "").strip()
    raw_gen = pl.get("lease_gen")
    pl_gen = int(raw_gen) if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else None
    drained = bool(rec.get("drained") or pl.get("drained"))
    auto_timeout = bool(pl.get("autonomous_timeout"))
    timeout_tail = capture_attempt_tail(pid, hid, iid, pl_aid, now) if auto_timeout and stage != "cleaned" else None
    start_safe = pl.get("start_safe") is True
    events: list[dict[str, Any]] = []
    out: dict[str, Any] = {"warm_state": ws, "stage": stage}
    need_flush = False
    notify_msg: tuple[str, str] | None = None
    sync_bind_args: dict[str, Any] | None = None

    with DB.colab_write_tx("严格四元组 CAS 收敛 Colab 热卡租约状态") as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return out
        owner = str(row[1])
        pstate, grab = _pool_grab(row)
        matched_entry = None
        for sn, c in (grab.get("warm_cards") or {}).items():
            if not isinstance(c, dict) or not _card_matches_pool_lease_identity(
                c, hid=hid, iid=iid, pl_aid=pl_aid, pl_lid=pl_lid, pl_gen=pl_gen, allow_auto_timeout=auto_timeout,
            ):
                continue
            matched_entry = (sn, c)
            c_aids = {str(c.get("attempt_id") or ""), str(c.get("reset_attempt_id") or "")}
            if (pl_aid and pl_aid in c_aids) or c.get("state") in ("resetting", "draining_release", "start_pending", "busy", "reconcile_hold"):
                break
        if matched_entry is None:
            out["ignored_identity_mismatch"] = True
            return out
        sname, card = matched_entry
        report = _LeaseReport(pid, owner, sname, card, grab, now, out, events)
        if card.get("state") == "releasing":
            return out
        changed = reconcile_guard_report_in_tx(card, pl, now=now)
        if changed:
            from .sync import record_stage
            record_stage(conn, card, now)

        _sync_attempt_paths_in_tx(conn, pl_aid, pl_wd, pl_jn)
        # 推进持久化停止阶段（仅对存在停止意图的 attempt 推进）
        if pl_aid and stage in ("exited", "cleaned"):
            _set_attempt_kill_stage_in_tx(conn, pl_aid, stage, now=now)

        # Agent 自主超时触发的受控下一代迁移（busy/start_pending/reconcile_hold + autonomous_timeout + pl_gen == card_gen + 1）
        if auto_timeout and card.get("state") in ("busy", "start_pending", "reconcile_hold") and pl_gen is not None and pl_gen == int(card.get("lease_gen") or 0) + 1:
            _finish_autonomous_timeout_in_tx(conn, report, pl_aid, pl_gen, pl_lid, timeout_tail)
            changed = True

        if ws == "busy" and stage == "running" and card.get("state") in ("start_pending", "reconcile_hold"):
            # 确认 worker 真实运行后才转 busy 并清除 start_deadline，同时条件同步 ephemeral 项目绑定
            card["state"] = "busy"
            card["warm_agent_ready"] = True
            card["agent_launched"] = True
            card.pop("start_op_payload", None)
            card.pop("start_deadline", None)
            card.pop("start_accepted_at", None)
            card.pop("hold_from", None)
            card.pop("reconcile_reason", None)
            card["start_fail_count"] = 0
            changed = True
            out["confirmed_running"] = True
            sync_bind_args = {
                "job_id": card.get("job_id"), "attempt_id": pl_aid,
                "materialized_job": card.get("job_name"), "project": card.get("project"), "lease_id": pl_lid,
            }
        elif ws in ("start_failed", "start_uncertain") and card.get("state") in ("start_pending", "busy", "reconcile_hold"):
            need_flush, notify_msg = _reconcile_start_failure_in_tx(conn, report, ws, start_safe, pl_aid, reset_err)
            changed = True
        elif card.get("sync_failed") and card.get("state") != "releasing":
            blocked, need_flush, notify_msg = _reconcile_blocked_reset(report, "sync_failed", reset_err, drained)
            changed |= blocked
        elif ws == "reset_blocked":
            blocked, need_flush, notify_msg = _reconcile_blocked_reset(report, stage, reset_err, drained)
            changed = changed or blocked
        elif ws == "releasing":
            # 显式释卡或空机超时须等匹配当前租约四元组的 Agent 上报 drained=True 后才允许 Provider 物化/执行 colab stop
            if drained and card.get("state") != "releasing" and not (
                card.get("sync_mode") == "auto" and result_release_decision(card, now=now) == "hold"
            ):
                if pl_aid:
                    _record_attempt_finish_in_tx(conn, pl_aid, status="killed", rc=143, now=now)
                    # 仅当该 attempt 带真实停止意图时推进 cleaned，自然结束后的空闲释卡绝不误写 kill_stage
                    _set_attempt_kill_stage_in_tx(conn, pl_aid, "cleaned", release=True, now=now)
                card["agent_drained"] = True
                card["abnormal_release"] = False
                card.pop("hold_from", None)
                card.pop("reconcile_reason", None)
                _enter_releasing_in_tx(
                    pid, owner, sname, card, grab, now,
                    reason=str(card.get("release_reason") or "Agent 已排空收敛，供给侧执行两阶段停卡"),
                    events=events,
                )
                changed = True
                need_flush = True
                out["drained_releasing"] = True
        elif ws == "warm_idle" and stage == "cleaned" and result_release_decision(card, now=now) == "allow" and (
            card.get("state") in ("busy", "resetting", "draining_release")
            or (card.get("state") == "reconcile_hold" and card.get("hold_from") == "reset_timeout")
        ):
            if card.get("reset_release") or card.get("release_reason"):
                _enter_releasing_in_tx(pid, owner, sname, card, grab, now, reason="收尾完成，执行已申请的释放", events=events)
                need_flush = True
            else:
                _finish_cleaned_lease_in_tx(conn, report, pl_aid)
            changed = True

        if changed:
            _save_grab_in_tx(conn, pid, pstate, grab, now)

    if sync_bind_args is not None:
        from .. import ephemeral as EP
        EP.sync_pool_attempt_binding(hid, iid, clear_stale_jobs=True, **sync_bind_args)
    if events:
        log_events(events, now)
    if notify_msg:
        _notify_colab_grab(*notify_msg)
    if need_flush:
        flush_pool_side_effects(pid, t=now)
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
) -> tuple[str, bool, int, bool, str]:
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
    meta_s = _json_dumps(att_meta)
    return accel, hm, lease_gen, req_drive, meta_s


def _reserve_online_warm_card_reuse_in_tx(
    conn: sqlite3.Connection,
    pid: str,
    card: dict[str, Any],
    job: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    ep_host: Mapping[str, Any] | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """在单事务内为已在线的 warm_idle 热卡原子预约下一单串行租约（复用同一物理 VM 与 instance_id，#1171 / P0-01 / P0-04）。"""
    if grab.get("lease_frozen"):
        return {"bound": False, "reason": "整池处于切主冻结态"}
    if not is_pool_owned_session(card.get("session_name"), grab, pool_id=pid):
        return {"bound": False, "reason": "热卡归属尚未确认"}
    if supply_blocked(pid, now) or result_release_decision(card, now=now) != "allow" or card.get("guard_state") in ("releasing", "fallback"):
        return {"bound": False, "reason": "供给端或结果尚未完成核对"}
    if card.get("state") != "warm_idle":
        return {"bound": False, "reason": f"热卡当前状态为 {card.get('state')}"}
    hid = str(card.get("host_id") or "").strip()
    iid = str(card.get("instance_id") or (ep_host.get("instance_id") if ep_host else "") or "").strip() or None
    if not hid:
        return {"bound": False, "reason": "热卡缺少 host_id"}
    jid = int(job["job_id"])
    sname = str(card.get("session_name") or hid)
    replaced_tasks = _superseded_grabs(grab, exclude_task_ids, jid)
    unpolled_replaceable = _replaceable_grab_task_ids_for_job(pid, grab, jid, exclude_task_ids=exclude_task_ids)
    excl_tids = set(exclude_task_ids) | unpolled_replaceable
    # 完整复用 _job_schedulable_in_conn() 校验队列 par、成员、归档、硬件兼容、CU 预留与前置依赖
    sched_job = _job_schedulable_in_conn(
        conn, pid, jid, grab=grab, include_inflight_grabs=False,
        exclude_task_ids=excl_tids, board_jobs=board_jobs, card=card, now=now,
    )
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
        conn, pid, max_cu_v, now, grab=grab, exclude_attempt_id=aid, exclude_task_ids=excl_tids,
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

    accel, hm, lease_gen, req_drive, meta_s = _reuse_attempt_meta_in_tx(conn, pid, card, ep_host, aid, sched_job, eff_tm, max_cu_v, res_cu)
    card.update(require_drive_sync=req_drive, result_state="unknown")
    attempt = _Attempt(pid, aid, jid, proj, sched_job["jobs_name"], jname, hid, iid, sub)
    lid = _bind_active_attempt_in_tx(conn, attempt, now, meta_s, reuse_lid, lid)

    _absorb_grabs_in_tx(grab, now, replaced_tasks, sname, unpolled_replaceable, online=True)

    is_cpu = int(sched_job["hints"].get("ngpu", 1) or 0) == 0 or accel.strip().upper() == "CPU"
    payload = {
        "pool_id": pid,
        "instance_id": iid,
        "lease_id": lid,
        "attempt_id": aid,
        "gen": lease_gen,
        "project": proj,
        "submitted_by": sub,
        "jobs_name": sched_job["jobs_name"],
        "job_name": jname,
        "line": sched_job["line"],
        "cmd": sched_job["cmd"],
        "high_mem": hm, "sync_mode": plan["mode"],
        "idle_release_s": int(idle_s),
        "allowed_projects": [proj],
        "is_cpu_only": is_cpu,
        "require_drive_sync": req_drive,
        **({"timeout_min": eff_tm, "task_deadline_s": round(float(eff_tm) * 60.0 + 30.0, 1)} if eff_tm is not None else {}),
    }
    DP.materialize(payload)
    if plan["mode"] == "auto":
        card["previous_lease_id"] = card.get("lease_id")
    card.update(
        state="start_pending",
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
        start_deadline=round(now + 120.0, 3),
        start_op_payload=payload,
    )
    DP.reserve(card, plan, now, hot=True)
    DB.colab_bump_gen(conn)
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
) -> tuple[bool, str]:
    """初次派发与每次 start_pending 重派前的统一终检（P1-C）：主租约、切主冻结、当前成员、项目归档与四元组预约仍有效。"""
    if not LS.primary():
        return False, "standby"
    if is_pool_dispatch_frozen(pid, t=now):
        return False, "frozen"
    with DB.colab_read_conn() as rconn:
        if rconn is None:
            return False, "no_db"
        prow = rconn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if prow is None:
            return False, "no_pool"
        grab = _norm_colab_grab(_json_loads_dict(prow[9]).get("grab"))
        if grab.get("lease_frozen"):
            return False, "frozen"
        card_ok = False
        for c in (grab.get("warm_cards") or {}).values():
            if (
                isinstance(c, Mapping)
                and c.get("state") == "start_pending"
                and is_pool_owned_session(c.get("session_name"), grab, pool_id=pid)
                and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen)
            ):
                if c.get("sync_mode") == "auto" and c.get("drive_stage") != "ready":
                    return False, "preparing" if c.get("drive_stage") == "preparing" else "awaiting_reconcile"
                if not DP.valid_start(rconn, pid, c):
                    return False, "binding_revoked"
                card_ok = True
                break
        if not card_ok:
            return False, "stale_card"
        jrow = rconn.execute(
            "SELECT status, current_attempt_id, submitted_by FROM colab_jobs WHERE job_id = ? AND pool_id = ?",
            (jid, pid),
        ).fetchone()
        if jrow is None or str(jrow[0]) != "running" or str(jrow[1] or "") != aid:
            return False, "job_changed"
        sub = str(jrow[2] or colab_pool_owner(pid) or "").strip()
        if sub and not _is_member_in_conn(rconn, pid, sub):
            return False, "member_revoked"
        if _is_project_archived(proj):
            return False, "project_archived"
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


def _accept_start_ack(start: _StartIdentity, now: float, ack: Mapping[str, Any], jname: str, proj: str) -> dict[str, Any]:
    """仅在命中待启动热卡后切换项目绑定。"""
    ack_d = _mapping_or_empty(ack.get("data"))
    ack_wd = str(ack_d.get("work_dir") or "").strip()
    ack_jn = str(ack_d.get("jobs_name") or "").strip()
    ack_running = str(ack_d.get("warm_state") or "") == "busy" and str(ack_d.get("stage") or "") == "running"
    matched_card = False
    with DB.colab_write_tx("确认 Colab 热卡租约启动回执") as conn:
        _sync_attempt_paths_in_tx(conn, start.aid, ack_wd, ack_jn)
        prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (start.pid,)).fetchone()
        if prow is not None:
            pstate, grab = _pool_grab(prow)
            for c in (grab.get("warm_cards") or {}).values():
                if (
                    isinstance(c, dict)
                    and c.get("state") == "start_pending"
                    and _card_matches_pool_lease_identity(c, hid=start.hid, iid=start.iid, pl_aid=start.aid, pl_lid=start.lid, pl_gen=start.lease_gen)
                ):
                    matched_card = True
                    if ack_running:
                        c["state"] = "busy"
                        c["warm_agent_ready"] = True
                        c.pop("start_op_payload", None)
                        c.pop("start_deadline", None)
                        c.pop("start_accepted_at", None)
                    else:
                        # 仅 accepted 尚未确认 worker 运行，保留 start_pending 与 start_deadline 直到 running 确认
                        c["start_accepted_at"] = round(now, 3)
                    _save_grab_in_tx(conn, start.pid, pstate, grab, now)
                    break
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
        "confirmed_running": ack_running, "ack": dict(ack),
    }


def _reject_start_ack(start: _StartIdentity, now: float, ack: Mapping[str, Any]) -> dict[str, Any]:
    """明确未执行时回滚，其他拒收按代次隔离或等待对账。"""
    # 仅当远端 Agent 明确前置拒收且带 unexecuted=True 证明任务从未执行才回滚 queued；
    # 代次落后（gen <= _lease_gen）或缺少未执行证明的 rc == 2 绝不回排，一律隔离至 reconcile_hold 待对账（防 ACK 丢失 + 自主超时重跑）
    ack_data = _mapping_or_empty(ack.get("data")) if isinstance(ack, Mapping) else {}
    explicit_unexecuted = (
        isinstance(ack, Mapping)
        and ack.get("ok") is False
        and ack.get("rc") == 2
        and ack_data.get("unexecuted") is True
    )
    ambiguous_rc2 = (
        isinstance(ack, Mapping)
        and ack.get("ok") is False
        and ack.get("rc") == 2
        and not explicit_unexecuted
    )
    err_msg = str((ack.get("error") if isinstance(ack, Mapping) else None) or "pool_lease_start 派发失败")
    if explicit_unexecuted:
        with DB.colab_write_tx("回滚远端明确未执行的 Colab 热卡租约启动") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (start.pid,)).fetchone()
            card_hit = False
            if prow is not None:
                pstate, grab = _pool_grab(prow)
                for c in (grab.get("warm_cards") or {}).values():
                    if isinstance(c, dict) and c.get("state") == "start_pending" and _card_matches_pool_lease_identity(c, hid=start.hid, iid=start.iid, pl_aid=start.aid, pl_lid=start.lid, pl_gen=start.lease_gen):
                        card_hit = True
                        if c.get("sync_mode") == "auto":
                            from .sync import mark_not_started, rollback_prepare
                            mark_not_started(conn, c, now)
                            rollback_prepare(c)
                        else:
                            c["state"] = "warm_idle"
                        DP.clear(c)
                        c["job_id"] = None
                        c["attempt_id"] = None
                        c.pop("start_op_payload", None)
                        c.pop("start_deadline", None)
                        c.pop("start_accepted_at", None)
                        c["idle_since"] = round(now, 3)
                        _save_grab_in_tx(conn, start.pid, pstate, grab, now)
                        break
            if card_hit:
                conn.execute("UPDATE colab_attempts SET status = 'killed', rc = -1, end_ts = ? WHERE attempt_id = ? AND status = 'running'", (now, start.aid))
                conn.execute("UPDATE colab_leases SET state = 'released', released_at = ? WHERE lease_id = ? AND state = 'active'", (now, start.lid))
                conn.execute(
                    "UPDATE colab_jobs SET status = 'queued', current_attempt_id = NULL, last_host = NULL, start_ts = NULL, updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ? AND status = 'running'",
                    (now, start.jid, start.aid),
                )
            DB.colab_bump_gen(conn)
        return {"ok": False, "rolled_back": card_hit, "error": err_msg, "attempt_id": start.aid}
    if ambiguous_rc2:
        with DB.colab_write_tx("代次落后或结果未明拒收，转入 reconcile_hold 隔离对账") as conn:
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (start.pid,)).fetchone()
            if prow is not None:
                pstate, grab = _pool_grab(prow)
                for c in (grab.get("warm_cards") or {}).values():
                    if isinstance(c, dict) and c.get("state") == "start_pending" and _card_matches_pool_lease_identity(c, hid=start.hid, iid=start.iid, pl_aid=start.aid, pl_lid=start.lid, pl_gen=start.lease_gen):
                        c["state"] = "reconcile_hold"
                        c["hold_from"] = "stale_gen_reject"
                        c["reconcile_reason"] = f"重派启动遇代次落后或未证明未执行拒收（{err_msg}），已隔离防重复执行"
                        c.pop("start_op_payload", None)
                        _save_grab_in_tx(conn, start.pid, pstate, grab, now)
                        break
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

    pre_ok, pre_why = _verify_start_dispatch_preconditions(pid, hid, iid, lid, aid, jid, proj, lease_gen, now)
    if not pre_ok:
        # 自动同步卡的启动回执可能已丢，派发后失权也须等远端证明未执行。
        if pre_why in ("frozen", "standby", "preparing", "awaiting_reconcile", "binding_revoked") or (
            payload.get("sync_mode") == "auto" and pre_why in ("member_revoked", "project_archived")
        ):
            return {"ok": False, "deferred_frozen": True, "reason": pre_why, "attempt_id": aid}
        if pre_why in ("member_revoked", "project_archived"):
            with DB.colab_write_tx("作废已失权的 Colab 热卡待启动预约") as conn:
                conn.execute("UPDATE colab_attempts SET status = 'killed', rc = 143, end_ts = ? WHERE attempt_id = ? AND status = 'running'", (now, aid))
                conn.execute("UPDATE colab_leases SET state = 'released', released_at = ? WHERE lease_id = ? AND state = 'active'", (now, lid))
                conn.execute("UPDATE colab_jobs SET status = 'killed', rc = 143, end_ts = ?, updated_at = ? WHERE job_id = ? AND current_attempt_id = ?", (now, now, jid, aid))
                prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
                if prow is not None:
                    pstate, grab = _pool_grab(prow)
                    for c in (grab.get("warm_cards") or {}).values():
                        if isinstance(c, dict) and c.get("state") == "start_pending" and _card_matches_pool_lease_identity(c, hid=hid, iid=iid, pl_aid=aid, pl_lid=lid, pl_gen=lease_gen):
                            c["state"] = "warm_idle"
                            c["job_id"] = None
                            c["attempt_id"] = None
                            c.pop("start_op_payload", None)
                            c.pop("start_deadline", None)
                            c["idle_since"] = round(now, 3)
                            _save_grab_in_tx(conn, pid, pstate, grab, now)
                            break
                DB.colab_bump_gen(conn)
        return {"ok": False, "aborted": True, "reason": pre_why, "attempt_id": aid}

    try:
        if dispatch_fn is not None:
            ack = dispatch_fn(hid, "pool_lease_start", payload)
        else:
            eh = ep_host or _online_pool_agent_host(hid, iid, t=now)
            if eh is None:
                ack = {"ok": False, "rc": 255, "error": f"热卡 {hid} 当前离线（执行结果未知，等待对账）"}
            else:
                from .. import link as LK
                ack = LK.link_for(cast(dict[str, Any], eh)).op("pool_lease_start", payload)
    except Exception as exc:  # noqa: BLE001
        ack = {"ok": False, "rc": 255, "error": str(exc)}

    start = _StartIdentity(pid, hid, iid, lid, aid, jid, lease_gen)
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
            elif card.get("state") != "warm_idle":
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
            res_bound = _reserve_online_warm_card_reuse_in_tx(
                conn, pid, card, job, grab, now, ep_host=ep_host, board_jobs=board_jobs,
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
    with DB.colab_read_conn() as conn:
        row = _provider_row(conn, pid) if conn else None
    grab = _norm_colab_grab(_json_loads_dict(row[0]).get("grab")) if row else {}
    card = next((c for name, c in grab.get("warm_cards", {}).items()
                 if c.get("host_id") == hid and is_pool_owned_session(name, grab, pool_id=pid)), None)
    if (not card or card.get("state") not in ("resetting", "draining_release") or card.get("sync_failed")
            or not _card_matches_pool_lease_identity(card, hid=hid, iid=instance_id or card.get("instance_id"),
                                                     pl_aid=attempt_id, pl_lid=lease_id, pl_gen=eff_gen)):
        raise ColabPoolError(409, "本代租约已变化或正在抢救，取消重派重置")
    payload = {
        "pool_id": pid,
        "instance_id": card["instance_id"],
        "lease_id": str(lease_id or ""),
        "attempt_id": str(attempt_id or ""),
        "gen": eff_gen,
        "release": bool(release),
        "reason": str(reason or ""),
        "who": str(who or "system"),
    }
    if dispatch_fn is not None:
        return dict(dispatch_fn(hid, "pool_lease_reset", payload))
    ep_host = _online_pool_agent_host(hid, card["instance_id"], t=t)
    if ep_host is None:
        raise ColabPoolError(409, f"Colab 池热卡 {hid} 当前未在线，无法派发 pool_lease_reset")
    from .. import link as LK
    return dict(LK.link_for(ep_host).op("pool_lease_reset", payload, timeout=15.0))
