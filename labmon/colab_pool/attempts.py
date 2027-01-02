"""可调度性、容量与执行尝试、卡槽租约和停止阶段。"""
from __future__ import annotations

import json
import math
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from .. import lease as LS
from .. import projects as PJ
from .. import store as DB
from .. import util
from ..config import project_pauses
from ..ephemeral_fields import EphemeralError, _fnum
from ..state import load_json
from ..worker import pure as WP

from . import drive_plan as DP
from ..colab_vm_guard import DRIVE_KEYS
from .card_lifecycle import START_FIELDS, STOP_RETRY_FIELDS, pending_cancel, card_eligibility, idle_projection, transition
from .guard import (
    verified_cancel,
    RESCUE_KEYS, refresh_idle_agent, _online_pool_agent_host, delivery_expired, enter_result_rescue,
    may_have_started, result_release_decision, release_permit,
)
from .billing import (
    _QueueBudget, _positive_finite_float, physical_occupancy, record_compute_end, _effective_job_limits, _pool_balance_cu_in_conn, _pool_defaults_in_conn, _reconcile_attempt_cu_in_tx,
    _reserve_cu_check_in_conn, _reserved_cu_in_conn,
)
from .ownership import is_colab_pool_id
from .model import (
    instance_leases, _drive_hints, _reparse_queued_job,
    _grab_already_delivered, _is_cpu_only_hints, job_targets, _pool_effective_targets,
    SNAPSHOT_BYTES, SNAPSHOT_LINES, LOG_MAX_BYTES, lease_work_dir,
    job_resource_hints, card_slots, detach_stopped_slots, remove_cleaned_slot, project_vm_identity, slot_items, slot_resources, _save_grab_in_tx, INFLIGHT_GRAB_STATES, ColabPoolError, effective_cap, DEFAULT_MAX_CONCURRENT, KILL_STAGE_LABELS, USER_ID_RE, _ACCEL_CANON,
    _blank_colab_grab, _has_provider_baseline, _json_dumps, _json_loads_dict, _launching_job_ids,
    _launching_queue_counts, _mapping_or_empty, _merge_provider_baseline, _norm_colab_grab,
    cancel_progress, _provider_sample_baseline, _provider_row, _queue_cancel_in_tx, _queue_outbox_in_tx, canonical_pool_id, log_snapshot, colab_pool_id,
    colab_pool_owner, is_managed_session_name, is_pool_owned_session,
)
from .schedule import estimate_job, job_eligibility, _job_matches_card, _rank_and_forecast, _Forecast, _QueueRound
from .pools import _POOL_SELECT, _member_fairness, _ensure_pool_row_in_tx, _is_member_in_conn, _require_member_in_tx, ensure_migrated, is_owner, need_pool_member


def _is_project_archived(project: str) -> bool:
    return project in PJ.archived()


def _require_project_active(project: str) -> None:
    """确认项目已登记且未归档（P1-18：归档/删除后拒绝新增工作与租约）。"""
    from .. import api as API
    if not project or not PJ.ID_RE.fullmatch(project):
        raise ColabPoolError(400, "缺少或非法的项目 id")
    if bad := API.unknown_project(project, require=True):
        raise ColabPoolError(404 if "没有项目" in bad else 409, bad)
    if _is_project_archived(project):
        raise ColabPoolError(409, f"项目 {project} 已归档，禁止新增或修改队列工作")


def _mark_card_resetting_in_tx(
    conn: sqlite3.Connection,
    card: dict[str, Any],
    *,
    hid: str,
    now: float,
    release: bool = False,
    aid: str | None = None,
    lid: str | None = None,
) -> dict[str, Any]:
    """统一将待停或已终态槽位置入 resetting 并递增租约代次（彻底取代所有直跳 warm_idle 旁路，P0-C）。"""
    r_gen = int(card.get("lease_gen") or 1) + 1
    r_aid = str(aid or card.get("attempt_id") or card.get("reset_attempt_id") or "")
    r_lid = str(lid or card.get("lease_id") or card.get("reset_lease_id") or "")
    if not r_lid and r_aid:
        lr = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (r_aid,)).fetchone()
        if lr is not None:
            r_lid = str(lr[0])
    r_lid = r_lid or f"lease-{r_aid or hid}"
    DP.start_delivery(card, now)
    # 重置指令可以升级为释卡，执行身份仍固定在原启动代次。
    card.setdefault("execution_gen", r_gen - 1)
    if card.get("state") not in ("draining_release", "releasing"):
        card["state"] = "resetting"
    card.pop("hold_from", None)
    card.pop("reconcile_reason", None)
    card["lease_gen"] = r_gen
    card["reset_attempt_id"] = r_aid
    card["reset_lease_id"] = r_lid
    card["reset_gen"] = r_gen
    card.pop("reset_accepted_gen", None)
    card.pop("deadline_sample", None)
    card.pop("reset_idle_only", None)
    card["reset_release"] = bool(release)
    card["reset_since"] = round(now, 3)
    card.pop("start_op_payload", None)
    card.pop("start_deadline", None)
    return {"lease_id": r_lid, "attempt_id": r_aid, "gen": r_gen, "release": bool(release)}


def clear_reset(slot):
    """解绑指令和原执行身份一同失效。"""
    for key in ("reset_attempt_id", "reset_lease_id", "reset_gen", "reset_accepted_gen", "execution_gen", "isolation_gen", "reset_release", "reset_since", "reset_idle_only", "deadline_sample"):
        slot.pop(key, None)


def _consume_last_cleanup(vm):
    """末槽可先于其他清理或启动拒收送达。空卡只继承一次真实停机身份。"""
    identity = vm.pop("last_cleanup", None)
    if identity:
        vm.update(cleaned_attempt_id=identity["attempt_id"], lease_id=identity["lease_id"],
                  lease_gen=identity["lease_gen"])


def finish_cleanup(slot, now):
    """经同步回执或心跳确认清理后，统一撤销本次绑定。"""
    slot["cleaned_attempt_id"] = slot.get("attempt_id")
    _consume_last_cleanup(slot)
    for key in RESCUE_KEYS:
        slot.pop(key, None)
    clear_reset(slot)
    DP.clear(slot)
    for key in ("release_reason", "release_kind", "agent_drained", "abnormal_release", "release_deadline"):
        slot.pop(key, None)
    slot.update(state="warm_idle", agent_launched=True, job_id=None, attempt_id=None,
                idle_since=round(now, 3))
    refresh_idle_agent(slot, now)
    for key in (*START_FIELDS, "hold_from", "reconcile_reason", "compute_state"):
        slot.pop(key, None)


def cancel_baseline(vm, pid, now):
    from .. import ephemeral
    rec = load_json(ephemeral._file(vm["host_id"]), {}) if vm.get("host_id") else {}
    seen = rec.get("last_seen") if rec.get("instance_id") == vm.get("instance_id") else None
    return cancel_progress(now, _provider_sample_baseline(pid, {}), seen)


def rollback_prepare(card, *, vm=None, pid=None, now=None, cancel=True):
    """原准备身份留到远端封住迟到请求为止。末槽已清理时以真实清理身份为准。"""
    root = card if vm is None else vm
    binding = _mapping_or_empty(card.get("start_binding"))
    if cancel:
        if pending_cancel(root):
            return
        key = "append_cancel" if root is not card or binding.get("append") else "cancel_prepare"
        root[key] = {k: card.get(k) for k in DRIVE_KEYS}
        root["cancel_progress"] = cancel_baseline(root, pid, util.now() if now is None else now)
    if root is not card:
        return
    _restore_physical(card, _mapping_or_empty(binding.get("previous")), cancel, now)


def _restore_physical(card, prior, cancel, now):
    card.update(lease_gen=prior.get("lease_gen", card["lease_gen"]-1),
                lease_id=prior.get("lease_id", card.get("previous_lease_id")),
                cleaned_attempt_id=prior.get("cleaned_attempt_id", card.get("cleaned_attempt_id")))
    _consume_last_cleanup(card)
    if cancel:
        card.update(state="reconcile_hold", hold_from="cancel_prepare", reconcile_reason="正在撤销输入准备",
                    idle_since=prior.get("idle_since") or card.get("idle_since") or now, result_state="not_required")


def mark_not_started(conn, card, now):
    """仅在确认未执行时调用，解绑前结束自动同步尝试。"""
    if card.get("sync_mode") != "auto" or not card.get("attempt_id"):
        return

    def mark(meta):
        if (meta.get("drive_result") or {}).get("state") in ("confirmed", "expired", "not_started"):
            return False
        meta["drive_result"] = dict(version=1, state="not_started", updated_at=now)
        return True

    _update_attempt_meta_in_tx(conn, card["attempt_id"], mark)


def _worker_terminal(job, now, tail=None):
    """冻结暂存与即时结转共用退出码、日志和产物口径。"""
    status = job["status"]
    rc = job.get("rc")
    if type(rc) is not int:
        rc = 0 if status == "done" else 1
    log, last = (tail, None) if tail else _extract_ephemeral_job_log(job)
    return dict(status=status, rc=rc, now=now, end_ts=job.get("end_ts"), worker=True, log_text=log, last_line=last,
                artifact_dir=str(job["artifact_dir"]) if job.get("artifact_dir") else None)


def start_excluded(slot):
    """没有任何执行可能的正面证据，且每一笔已登记派发都明确拒收。"""
    requests = slot.get("start_requests")
    return (slot.get("start_binding") is not None and requests is not None
            and all(v == "refused" for v in requests.values()) and slot.get("start_accepted_at") is None)


def confirm_cleanup(conn, aid, now):
    """预算与手动停止共用同一清理事实，按最新元数据推进，保留账单和停止意图。"""
    def confirm(meta):
        if not meta.get("budget_stopped") or meta.get("budget_stop_confirmed"):
            return False
        meta["budget_stop_confirmed"] = True
        return True

    _update_attempt_meta_in_tx(conn, aid, confirm)
    _set_attempt_kill_stage_in_tx(conn, aid, "cleaned", now=now)


def unstarted_job(conn, slot):
    """只接受仍在本槽的当前尝试。冻结时已按安全失败记过零时长的预约可继续结转。"""
    return conn.execute(
        "SELECT j.status,a.pool_id FROM colab_attempts a JOIN colab_jobs j ON j.current_attempt_id=a.attempt_id "
        "WHERE a.attempt_id=? AND j.job_id=? AND a.job_id=j.job_id AND a.status IN ('running','stopping') "
        "AND j.status IN ('running','stopping') AND (a.end_ts IS NULL OR (? AND a.end_ts=a.start_ts)) AND a.host_id=? AND a.instance_id IS ?",
        (slot["attempt_id"], slot["job_id"], bool((slot.get("start_binding") or {}).get("safe_failure")), slot["host_id"], slot.get("instance_id"))).fetchone()


def settle_unstarted(conn, vm, slot, now, *, safe_failure=False, lost=False):
    """派发证据独立于重置代次。停止意图由任务表裁决，未停止的预约按原任务回排。"""
    binding = slot.get("start_binding") or {}
    safe_failure = safe_failure or bool(binding.get("safe_failure"))
    if not binding or not slot.get("attempt_id") or slot.get("state") == "busy" or (not safe_failure and not start_excluded(slot)):
        return False
    aid = slot["attempt_id"]
    row = unstarted_job(conn, slot)
    if not row:
        return False
    stopped = row[0] == "stopping"
    if not stopped:
        conn.execute("UPDATE colab_jobs SET status='stopping',requeue_on_stop=1 WHERE current_attempt_id=?", (aid,))
    mark_not_started(conn, slot, now)
    record_compute_end(conn, aid, now, unexecuted=True)
    _record_attempt_finish_in_tx(conn, aid, status="killed", rc=143 if stopped else -1, now=now)
    if stopped:
        confirm_cleanup(conn, aid, now)
    if lost:
        # 实例已消失，不再等待撤销准备，也不改动供同一批次继续遍历的槽位列表。
        return True
    slot["lease_gen"] = binding.get("gen", slot["lease_gen"])
    clear_reset(slot)
    # Agent 上报安全失败时已认领本代，准备已被消费。派发前拒收才需要远端撤销。
    if not safe_failure:
        rollback_prepare(slot, vm=vm if binding.get("append") else None, pid=row[1], now=now, cancel=slot.get("sync_mode") == "auto")
    if slot is not vm:
        remove_cleaned_slot(vm, slot)
    else:
        if slot.get("hold_from") != "cancel_prepare":
            slot.update(state="warm_idle", idle_since=round(now, 3))
            refresh_idle_agent(slot, now)
            slot.pop("hold_from", None)
            slot.pop("reconcile_reason", None)
        DP.clear(slot)
        slot.update(job_id=None, attempt_id=None, result_state="not_required")
        if safe_failure:
            slot["cleaned_attempt_id"] = aid
            _consume_last_cleanup(slot)
        for key in START_FIELDS:
            slot.pop(key, None)
    return True


def _stop_lease_attempts(conn, lid, now, grab=None):
    """同事务推进物理租约下的所有任务及其槽位。调用方持有 grab 时直接更新该版本。"""
    rows = conn.execute(
        "SELECT a.attempt_id,l.pool_id FROM colab_leases l JOIN colab_attempts a ON a.host_id=l.host_id "
        "AND a.pool_id=l.pool_id AND (a.instance_id IS l.instance_id OR a.attempt_id=l.attempt_id) "
        "WHERE l.lease_id=? AND a.status IN ('running', 'stopping')", (lid,)).fetchall()
    if not rows:
        return
    aids = {r[0] for r in rows}
    for aid in aids:
        conn.execute("UPDATE colab_attempts SET status='stopping' WHERE attempt_id=? AND status='running'", (aid,))
        conn.execute("UPDATE colab_jobs SET status='stopping', updated_at=? WHERE current_attempt_id=? AND status='running'", (now, aid))

    pid = rows[0][1]
    pstate = None
    if grab is None:
        row = _provider_row(conn, pid)
        if not row:
            return
        pstate = _json_loads_dict(row[0])
        grab = _norm_colab_grab(pstate.get("grab"))
    changed = False
    for name, slot in list(slot_items(grab)):
        if (slot.get("lease_id") == lid and slot.get("attempt_id") in aids
                and may_have_started(slot)):
            if not settle_unstarted(conn, grab["warm_cards"][name], slot, now):
                _mark_card_resetting_in_tx(conn, slot, hid=slot["host_id"], now=now)
            changed = True
    if changed and pstate is not None:
        _save_grab_in_tx(conn, pid, pstate, grab, now)


def _slot_lease(conn, aid):
    row = conn.execute(
        "SELECT l.lease_id,l.meta_json,l.attempt_id,a.meta_json FROM colab_attempts a JOIN colab_leases l "
        "ON l.host_id=a.host_id AND l.pool_id=a.pool_id WHERE a.attempt_id=? AND l.state IN ('active','releasing')",
        (aid,)).fetchone()
    if row and (row[2] == aid or _json_loads_dict(row[3]).get("lease_id") == row[0]):
        return row[:2]
    return None


def _finish_slot_in_tx(conn, aid, now):
    """保留物理租约直到最后一个活跃尝试结束。旧标量列始终指向一个存活槽。"""
    row = _slot_lease(conn, aid)
    if not row:
        return
    lid, raw = row
    rest = conn.execute(
        "SELECT a.attempt_id,a.job_id,a.project,a.submitted_by,a.meta_json FROM colab_attempts a "
        "JOIN colab_leases l ON l.host_id=a.host_id AND a.instance_id IS l.instance_id AND a.pool_id=l.pool_id "
        "WHERE l.lease_id=? AND a.status IN ('running', 'stopping') ORDER BY a.start_ts, a.attempt_id", (lid,)).fetchall()
    if not rest:
        conn.execute("UPDATE colab_leases SET state='released', released_at=? WHERE lease_id=?", (now, lid))
        return
    meta = _json_loads_dict(raw)
    meta["reserved_cu"] = max(float(_json_loads_dict(r[4]).get("reserved_cu") or 0) for r in rest)
    conn.execute("UPDATE colab_leases SET attempt_id=?, job_id=?, project=?, holder=?, meta_json=? WHERE lease_id=?",
                 (*rest[0][:4], _json_dumps(meta), lid))


def stopping_lease(conn, aid, now):
    """按任务查物理租约。邻槽仍在时，停单不改变整机状态。"""
    row = _slot_lease(conn, aid)
    if not row:
        return None
    conn.execute("UPDATE colab_leases SET state='releasing', heartbeat_at=? WHERE lease_id=? AND state='active' "
                 "AND NOT EXISTS (SELECT 1 FROM colab_attempts a WHERE a.host_id=colab_leases.host_id "
                 "AND a.status IN ('running', 'stopping') AND a.attempt_id!=?)", (now, row[0], aid))
    return row[0]


def _expire_stale_leases_in_tx(conn: sqlite3.Connection, pool_id: str, now: float, *, grab=None) -> int:
    """将已超过 expires_at 的活跃租约统一按真实到期时刻置为 expired，并联动未结束尝试转 stopping（P1-4/P1-5）。"""
    exp_rows = conn.execute(
        "SELECT lease_id, attempt_id, expires_at FROM colab_leases "
        "WHERE pool_id = ? AND state = 'active' AND expires_at IS NOT NULL AND expires_at <= ?",
        (pool_id, now),
    ).fetchall()
    if not exp_rows:
        return 0
    for lid, aid, exp_at in exp_rows:
        eff_rel = float(exp_at) if exp_at is not None else now
        conn.execute(
            "UPDATE colab_leases SET state = 'expired', released_at = COALESCE(released_at, ?) WHERE lease_id = ?",
            (eff_rel, str(lid)),
        )
        _stop_lease_attempts(conn, lid, now, grab)
    DB.colab_bump_gen(conn, pool_id=pool_id)
    return len(exp_rows)


def _expire_stale_leases_committed(pool_id: str, now: float) -> int:
    """在独立小事务内先行提交到期租约与关联尝试的 stopping 收敛，防止后续签租抛 409 回滚导致永久占槽（终审 P1-1）。"""
    with DB.colab_write_tx("收敛已到期的 Colab 池卡槽租约") as conn:
        return _expire_stale_leases_in_tx(conn, pool_id, now)


def _check_pool_capacity_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    host_id: str,
    now: float,
    *,
    allow_upgrade_idle_host: bool = False,
    expected_launch_op_id: str | None = None,
    grab: Mapping[str, Any] | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> tuple[int, str | None]:
    """铁律 3 全池唯一容量守门（与 _occupied_pool_slots_in_conn 完全同源）：
    检查 effective_cap（计入 active/releasing 租约 + 未收尾尝试 + 无租约 releasing/launching 热卡 + 在途抢卡任务，P0-V04/P1-Q02）
    及同 host_id 唯一活跃租约约束（带 reserved/launch_op_id 的预留租约仅在 expected_launch_op_id 精确匹配时才允许升级，P1-02）。"""
    _expire_stale_leases_in_tx(conn, pool_id, now, grab=grab)
    return available_pool_capacity(conn, pool_id, host_id, now, grab=grab, exclude_task_ids=exclude_task_ids,
                                   allow_upgrade_idle_host=allow_upgrade_idle_host, expected_launch_op_id=expected_launch_op_id)


def _upgradeable_lease(existing_host, host_id, pool_id, allow_upgrade_idle_host, expected_launch_op_id):
    e_lid, e_pid, e_jid, e_st, e_meta_s = existing_host
    e_meta = _json_loads_dict(e_meta_s)
    res_op = str(e_meta.get("launch_op_id") or "").strip()
    is_reserved = bool(e_meta.get("reserved")) or bool(res_op)
    if allow_upgrade_idle_host and str(e_pid) == pool_id and e_jid is None and str(e_st) == "active":
        if (not is_reserved) or (expected_launch_op_id is not None and res_op == str(expected_launch_op_id)):
            return str(e_lid)
    raise ColabPoolError(409, f"实例 {host_id} 已有未释放租约（{e_lid}，状态 {e_st}），禁止重复签发")


class PoolCapacityFull(ColabPoolError):
    """容量已满，视图可给出不含执行标识的短提示。"""


def available_pool_capacity(conn, pool_id, host_id, now, *, grab, exclude_task_ids=frozenset(),
                            allow_upgrade_idle_host=False, expected_launch_op_id=None) -> tuple[int, str | None]:
    """容量与宿主唯一性检查只读。写事务先回收过期租约，再复核同一条件。"""
    prow = conn.execute("SELECT max_concurrent, provider_state FROM colab_pools WHERE pool_id = ?", (pool_id,)).fetchone()
    eff_grab = grab if grab is not None else (_norm_colab_grab(_json_loads_dict(prow[1]).get("grab")) if prow else _blank_colab_grab())

    max_c = effective_cap(int(prow[0]) if prow else DEFAULT_MAX_CONCURRENT, eff_grab)
    existing_att = conn.execute(
        "SELECT attempt_id, status FROM colab_attempts WHERE host_id = ? AND status IN ('running', 'stopping') LIMIT 1",
        (host_id,),
    ).fetchone()
    if existing_att is not None:
        raise ColabPoolError(
            409,
            f"实例 {host_id} 仍有未确认收尾的执行尝试（{existing_att[0]}，状态 {existing_att[1]}），禁止重复签发",
        )

    existing_host = conn.execute(
        "SELECT lease_id, pool_id, job_id, state, meta_json FROM colab_leases "
        "WHERE host_id = ? AND state IN ('active', 'releasing')",
        (host_id,),
    ).fetchone()
    if existing_host is not None:
        return max_c, _upgradeable_lease(existing_host, host_id, pool_id, allow_upgrade_idle_host, expected_launch_op_id)

    occupied = _occupied_pool_slots_in_conn(
        conn, pool_id, eff_grab, now,
        include_inflight_grabs=True,
        exclude_host_id=host_id,
        exclude_task_ids=exclude_task_ids,
    )
    if occupied >= max_c:
        raise PoolCapacityFull(409, f"Colab 池 {pool_id} 已达最大并发槽位上限（effective_cap={max_c}，含在途抢卡、释放中与未确认收尾热卡）")
    return max_c, None


def _build_kill_stages(stage: str, *, release: bool) -> dict[str, Any]:
    """构造保卡/释卡停单 4 态反馈（停止已受理 / 进程已退 / 收尾完成 / 释卡已确认，#1171）。"""
    order = ("accepted", "exited", "cleaned", "released") if release else ("accepted", "exited", "cleaned")
    cur = stage if stage in order else order[0]
    idx = order.index(cur)
    return {
        "current": cur,
        "label": KILL_STAGE_LABELS.get(cur, cur),
        "release": bool(release),
        "steps": [
            {"stage": s, "label": KILL_STAGE_LABELS[s], "done": i <= idx}
            for i, s in enumerate(order)
        ],
    }


def attempt_origin(job_id: int, lease_id: str) -> dict[str, Any]:
    """队列行可删除，物理租约的当前槽也会变化。签发时固定本次执行的来源。"""
    return dict(origin_job_id=job_id, origin_lease_id=lease_id)


def record_attempt_start(
    pool_id: str,
    project: str,
    jobs_name: str,
    job_name: str,
    *,
    host_id: str,
    instance_id: str | None = None,
    attempt_id: str | None = None,
    submitted_by: str | None = None,
    rate_delta: float | None = None,
    cu_rate: float | None = None,
    accel: str | None = None,
    expires_at: float | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """将池内 queued 任务原子 CAS 置为 running 并签发唯一 colab_attempts 与 colab_leases（P1-02/P1-06/P1-07/P1-18）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    now = util.now() if t is None else float(t)
    aid = attempt_id or f"att-{uuid.uuid4().hex[:12]}"
    lid = f"lease-{uuid.uuid4().hex[:12]}"
    meta: dict[str, Any] = {}
    if rate_delta is not None and rate_delta > 0:
        meta["rate_delta"] = float(rate_delta)
    if cu_rate is not None and cu_rate > 0:
        meta["cu_rate"] = float(cu_rate)
    if accel and isinstance(accel, str) and accel.strip():
        meta["accel"] = _ACCEL_CANON.get(accel.strip().lower(), accel.strip())

    with PJ._reg_locked():
        _require_project_active(project)
        _expire_stale_leases_committed(pid, now)
        with DB.colab_write_tx("记录 Colab 池任务启动") as conn:
            if why := project_pauses(now).reason(pid, project):
                raise ColabPoolError(409, why)
            qrow = conn.execute(
                "SELECT queue_id FROM colab_queues WHERE pool_id = ? AND project = ? AND jobs_name = ?",
                (pid, project, jobs_name),
            ).fetchone()
            if qrow is None:
                raise ColabPoolError(404, f"找不到 Colab 池队列 {pid} {jobs_name}")
            jrow = conn.execute(
                "SELECT job_id, submitted_by, status, hints_json FROM colab_jobs WHERE queue_id = ? AND name = ?",
                (int(qrow[0]), job_name),
            ).fetchone()
            if jrow is None:
                raise ColabPoolError(404, f"队列 {jobs_name} 中没有任务 {job_name}")
            job_id = int(jrow[0])
            sub = submitted_by or str(jrow[1] or colab_pool_owner(pid) or "")
            j_hints = _json_loads_dict(jrow[3])
            meta.update(slot_resources(j_hints))
            def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
            eff_tm, max_cu_v = _effective_job_limits(j_hints, default_timeout_min=def_tm, default_max_cu=def_cu)
            # 写事务内重新核对提交者当前仍是池成员（防止撤权后继续领跑）
            _require_member_in_tx(conn, pid, sub)
            cu_ok, res_cu, cu_why = _reserve_cu_check_in_conn(conn, pid, max_cu_v, now, submitted_by=sub, exclude_attempt_id=aid)
            if not cu_ok:
                raise ColabPoolError(409, cu_why)
            if eff_tm is not None:
                meta["timeout_min"] = eff_tm
            if max_cu_v is not None:
                meta["max_cu"] = max_cu_v
            if res_cu > 0.0:
                meta["reserved_cu"] = res_cu
            if "accel" not in meta:
                h_acc = j_hints.get("accel")
                if isinstance(h_acc, str) and h_acc.strip():
                    meta["accel"] = _ACCEL_CANON.get(h_acc.strip().lower(), h_acc.strip())
                elif _is_cpu_only_hints(j_hints):
                    meta["accel"] = "CPU"
            # 确认任务没有未释放租约与活跃尝试
            open_lease = conn.execute(
                "SELECT lease_id, state FROM colab_leases WHERE job_id = ? AND state IN ('active', 'releasing')",
                (job_id,),
            ).fetchone()
            if open_lease is not None:
                raise ColabPoolError(409, f"任务 {job_name} 仍有未释放旧租约（{open_lease[0]}，{open_lease[1]}），禁止重复启动")
            open_att = conn.execute(
                "SELECT attempt_id, status FROM colab_attempts WHERE job_id = ? AND status IN ('running', 'stopping')",
                (job_id,),
            ).fetchone()
            if open_att is not None:
                raise ColabPoolError(409, f"任务 {job_name} 已有未结束执行尝试（{open_att[0]}，{open_att[1]}），禁止重复启动")

            # 条件 CAS：仅允许 queued -> running
            cur = conn.execute(
                "UPDATE colab_jobs SET status = 'running', requeue_on_stop = 0, current_attempt_id = ?, "
                "last_host = ?, rc = NULL, start_ts = ?, end_ts = NULL, "
                "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                "WHERE job_id = ? AND status = 'queued'",
                (aid, host_id, now, now, job_id),
            )
            if cur.rowcount != 1:
                raise ColabPoolError(409, f"任务 {job_name} 当前状态为 {jrow[2]}，不能启动新尝试")

            _max_c, reuse_lid = _check_pool_capacity_in_tx(conn, pid, host_id, now, allow_upgrade_idle_host=True)
            meta.update(attempt_origin(job_id, reuse_lid or lid))
            try:
                conn.execute(
                    "INSERT INTO colab_attempts(attempt_id, job_id, pool_id, project, jobs_name, job_name, "
                    "host_id, instance_id, submitted_by, status, start_ts, meta_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                    (aid, job_id, pid, project, jobs_name, job_name, host_id, instance_id, sub, now, _json_dumps(meta)),
                )
            except sqlite3.IntegrityError as e:
                raise ColabPoolError(409, f"执行尝试 {aid} 或活跃尝试冲突：{e}") from e

            if reuse_lid is not None:
                lid = reuse_lid
                conn.execute(
                    "UPDATE colab_leases SET project = ?, job_id = ?, attempt_id = ?, instance_id = COALESCE(?, instance_id), "
                    "holder = ?, heartbeat_at = ?, expires_at = COALESCE(?, expires_at), meta_json = ? "
                    "WHERE lease_id = ? AND state = 'active'",
                    (project, job_id, aid, instance_id, sub, now, expires_at, _json_dumps(meta), reuse_lid),
                )
            else:
                conn.execute(
                    "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
                    "instance_id, holder, state, acquired_at, heartbeat_at, expires_at, meta_json) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
                    (lid, pid, project, job_id, aid, host_id, instance_id, sub, now, now, expires_at, _json_dumps(meta)),
                )
            DB.colab_bump_gen(conn, pool_id=pid)
    return {"attempt_id": aid, "lease_id": lid, "job_id": job_id, "pool_id": pid, "host_id": host_id}


def _restore_inferred_requeue(conn, aid, job_id, queued_at):
    """只接回本次推断产生的队列项。后继尝试即便也已回排，旧结果仍不得覆盖。"""
    conn.execute(
        "UPDATE colab_jobs SET status='killed',current_attempt_id=?,"
        "last_host=(SELECT host_id FROM colab_attempts WHERE attempt_id=?),"
        "start_ts=(SELECT start_ts FROM colab_attempts WHERE attempt_id=?) "
        "WHERE job_id=? AND status='queued' AND current_attempt_id IS NULL AND updated_at=? "
        "AND NOT EXISTS (SELECT 1 FROM colab_attempts WHERE job_id=? AND rowid>"
        "(SELECT rowid FROM colab_attempts WHERE attempt_id=?))",
        (aid, aid, aid, job_id, queued_at, job_id, aid))


def _record_attempt_finish_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    status: str,
    rc: int | None = None,
    log_text: str | None = None,
    last_line: str | None = None,
    artifact_dir: str | None = None,
    now: float,
    end_ts: float | None = None,
    inferred: str | None = None,
    worker: bool = False,
) -> dict[str, Any]:
    """在已有 SQLite 写事务内幂等 CAS 结束执行尝试并释放卡槽租约（供 record_attempt_finish 与终态热卡单事务原子回收共用，P1-N03）。"""
    arow = conn.execute(
        "SELECT job_id, pool_id, project, job_name, status, rc, meta_json FROM colab_attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if arow is None:
        raise ColabPoolError(404, f"找不到执行尝试 {attempt_id}")
    # 实例消失也可能先于解冻回调。已接收的真实结果优先于停机推断。
    meta = _json_loads_dict(arow[6])
    pending = meta.pop("pending_terminal", None)
    if pending:
        status, rc = pending["status"], pending["rc"]
        end_ts, worker, inferred = pending.get("end_ts", pending["now"]), True, False
        log_text, last_line, artifact_dir = pending["log_text"], pending["last_line"], pending["artifact_dir"]
    # 只有真实 worker 结果能替换一次缺少退出记录时的推断，不重复释放物理租约。
    old_st = str(arow[4])
    correcting = worker and old_st == "killed" and bool(meta.get("inferred_source"))
    if old_st not in ("running", "stopping") and not correcting:
        # 停止期间的失败按已存停止意图折算，重复上报仍可缩短同一尝试的截止。
        if old_st == "killed" and status == "failed" and meta.get("kill_requested") and "timeout_requested_at" not in meta:
            status = "killed"
        if worker and old_st == status and end_ts is not None and record_compute_end(conn, attempt_id, now, end_ts=end_ts, correction=True) is not None:
            _reconcile_attempt_cu_in_tx(conn, attempt_id, now=now)
            DB.colab_bump_gen(conn, pool_id=arow[1])
        return dict(attempt_id=attempt_id, job_id=arow[0], status=old_st, rc=arow[5], already_finished=True)
    if correcting:
        meta.pop("inferred_source")
        if meta.pop("inferred_stopping", False) and status == "failed" and "timeout_requested_at" not in meta:
            status = "killed"
        queued_at = meta.pop("inferred_requeued_at", None)
        if queued_at is not None and status != "killed":
            _restore_inferred_requeue(conn, attempt_id, arow[0], queued_at)
    elif inferred:
        meta["inferred_source"] = inferred
        if old_st == "stopping":
            meta["inferred_stopping"] = True
    if pending or correcting or inferred:
        conn.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id=?", (_json_dumps(meta), attempt_id))
    cutoff = record_compute_end(conn, attempt_id, now, end_ts=end_ts)
    log_text, last_line = _extract_ephemeral_job_log({"log_text": log_text, "last_line": last_line})
    job_id = int(arow[0]) if arow[0] is not None else None
    conn.execute(
        "UPDATE colab_attempts SET status = ?, rc = ?, "
        "log_text = COALESCE(?, log_text), last_line = COALESCE(?, last_line), "
        "log_mtime = CASE WHEN ? IS NOT NULL THEN ? ELSE log_mtime END, "
        "artifact_dir = COALESCE(?, artifact_dir) WHERE attempt_id = ? AND status = ?",
        (status, rc, log_text, last_line, last_line, now, artifact_dir, attempt_id, old_st),
    )
    if not correcting:
        _finish_slot_in_tx(conn, attempt_id, now)
    final_job_st: str | None = None
    if job_id is not None:
        jrow = conn.execute(
            "SELECT status, requeue_on_stop, submitted_by FROM colab_jobs WHERE job_id = ? AND current_attempt_id = ?",
            (job_id, attempt_id),
        ).fetchone()
        if jrow is not None and (str(jrow[0]) in ("running", "stopping") or (correcting and jrow[0] == "killed")):
            sub_still_member = (not jrow[2]) or _is_member_in_conn(conn, str(arow[1]), str(jrow[2]))
            # 按已持久化停止意图（stopping + requeue_on_stop）统一折算终态，消除 worker 先报 failed 导致 --requeue 失效的竞态
            if str(jrow[0]) == "stopping" and status == "failed" and "timeout_requested_at" not in meta:
                status = "killed"
                conn.execute("UPDATE colab_attempts SET status = 'killed' WHERE attempt_id = ?", (attempt_id,))
            if str(jrow[0]) == "stopping" and int(jrow[1] or 0) == 1 and status == "killed" and sub_still_member:
                final_job_st = "queued"
                if inferred:
                    _update_attempt_meta_in_tx(conn, attempt_id, lambda m: m.update(inferred_requeued_at=now) or True)
                conn.execute(
                    "UPDATE colab_jobs SET status = 'queued', requeue_on_stop = 0, current_attempt_id = NULL, "
                    "last_host = NULL, rc = NULL, start_ts = NULL, end_ts = NULL, "
                    "log_tail = NULL, last_line = NULL, log_mtime = NULL, artifact_dir = NULL, updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ?",
                    (now, job_id, attempt_id),
                )
                _reparse_queued_job(conn, str(arow[1]), job_id)
            else:
                job_st = "verify" if status == "unknown" else status
                final_job_st = job_st
                conn.execute(
                    "UPDATE colab_jobs SET status = ?, requeue_on_stop = 0, rc = ?, end_ts = ?, "
                    "log_tail = COALESCE(?, log_tail), last_line = COALESCE(?, last_line), "
                    "log_mtime = CASE WHEN ? IS NOT NULL THEN ? ELSE log_mtime END, "
                    "artifact_dir = COALESCE(?, artifact_dir), updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ?",
                    (job_st, rc, cutoff, log_text, last_line, last_line, now, artifact_dir, now, job_id, attempt_id),
                )
    cu_rec = _reconcile_attempt_cu_in_tx(conn, attempt_id, now=now)
    DB.colab_bump_gen(conn, pool_id=arow[1])
    return {
        "attempt_id": attempt_id, "job_id": job_id, "status": status,
        "job_status": final_job_st or status, "rc": rc, "already_finished": False,
        **({"cu_reconcile": cu_rec} if cu_rec else {}),
    }


def record_attempt_finish(
    attempt_id: str,
    *,
    status: str,
    rc: int | None = None,
    log_text: str | None = None,
    last_line: str | None = None,
    artifact_dir: str | None = None,
    t: float | None = None,
    end_ts: float | None = None,
) -> dict[str, Any]:
    """幂等 CAS 结束执行尝试并释放对应卡槽租约（已终态尝试不可逆转或覆盖，P1-07/P1-16）。"""
    if status not in ("done", "failed", "killed", "unknown"):
        raise ColabPoolError(400, f"非法的尝试终态：{status}")
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("记录 Colab 池任务结束") as conn:
        return _record_attempt_finish_in_tx(
            conn, attempt_id,
            status=status, rc=rc, log_text=log_text, last_line=last_line, artifact_dir=artifact_dir, now=now, end_ts=end_ts,
        )


def _extract_ephemeral_job_log(job_rec: Mapping[str, Any] | None) -> tuple[str | None, str | None]:
    """从 EphemeralAgent 任务记录中提取并截断多行日志文本与最后一行（供运行中增量同步与终态落账共用，P2-2）。"""
    if not isinstance(job_rec, Mapping):
        return None, None
    raw_text = job_rec.get("log_text")
    if not isinstance(raw_text, str) or not raw_text:
        raw_tail = job_rec.get("log_tail")
        if isinstance(raw_tail, str) and raw_tail:
            raw_text = raw_tail
        else:
            tail_v = job_rec.get("tail")
            if isinstance(tail_v, list):
                lines = [str(x).rstrip("\r\n") for x in tail_v if x is not None and str(x).strip()]
                raw_text = "\n".join(lines) if lines else None
            elif isinstance(tail_v, str) and tail_v:
                raw_text = tail_v
            else:
                raw_text = None
    log_text: str | None = None
    if isinstance(raw_text, str) and raw_text.strip():
        log_text = log_snapshot(raw_text)
    raw_last = job_rec.get("last_line")
    last_line = log_snapshot(str(raw_last).strip())[:500] if isinstance(raw_last, str) and raw_last.strip() else None
    if last_line is None and log_text:
        for ln in reversed(log_text.splitlines()):
            s = ln.strip()
            if s:
                last_line = s[:500]
                break
    if log_text is None and last_line:
        log_text = last_line
    return log_text, last_line


def record_stage(conn, card, now):
    """交付确认必须同时出现供给端核验回执和本代看门狗确认。"""
    if card.get("sync_mode") != "auto" or not card.get("attempt_id"):
        return
    if card.get("result_state") == "confirmed" and card.get("drive_verified"):
        state = "confirmed"
    elif delivery_expired(card, now=now):
        state = "expired"
    elif card.get("sync_failed"):
        state = "rescuing"
    else:
        state = card.get("drive_stage", "running")
        if state not in ("running", "pushing_ckpt", "finalizing", "pushing_out"):
            return

    def merge(meta):
        old = meta.get("drive_result") or {}
        if old.get("state") in ("confirmed", "not_started", state):
            return False
        if old.get("state") == "expired" and state != "confirmed":
            return False
        if state == "confirmed" and not old.get("folder_id"):
            return False
        meta["drive_result"] = dict(old, version=1, state=state, updated_at=now)
        if state == "confirmed":
            meta["drive_result"].pop("error_code", None)
        if state in ("rescuing", "expired"):
            reason = card.get("guard_reason")
            if not reason or reason == "result_unconfirmed":
                reason = old.get("error_code") or "result_unconfirmed"
            meta["drive_result"]["error_code"] = reason
        return True

    _update_attempt_meta_in_tx(conn, card["attempt_id"], merge)


def _stopped_cards(conn, pids, host_id, instance_id, now):
    """停机先于供给侧移除时，用原绑定结转，提交前撤销已停实例的槽位权限。"""
    for pid in pids:
        row = _provider_row(conn, pid)
        if not row:
            continue
        state = _json_loads_dict(row[0])
        grab = _norm_colab_grab(state.get("grab"))
        for vm in grab["warm_cards"].values():
            if vm.get("host_id") == host_id and (not instance_id or vm.get("instance_id") == instance_id):
                yield vm
                if vm.get("slot_states") or (vm.get("attempt_id") and (vm.get("slot_batch") or vm.get("start_binding"))):
                    detach_stopped_slots(vm)
                    _save_grab_in_tx(conn, pid, state, grab, now)


def confirm_instance_stopped(
    host_id: str,
    instance_id: str | None = None,
    *,
    strict_read: bool = False,
    t: float | None = None,
) -> int:
    """实例终态/关闭确认回调：优先采用 ephemeral 记录中的真实完成终态（done/failed/rc）与任务日志，无终态才兜底 killed(143)，并释放全部活跃/释放中租约（P1-06/P1-N03/P1-V08/P2-2）。"""
    if not host_id or not LS.primary():
        return 0
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("同事务结转已停实例的所有尝试和租约") as conn:
        return settle_stopped_in_tx(conn, host_id, instance_id, now, strict_read=strict_read)


def settle_stopped_in_tx(conn, host_id, instance_id, now, *, strict_read=True, removed=None):
    """按实例消费真实结果、未执行证据和停机推断，补偿重试不能延后已确认的截止。"""
    scope = "host_id=? AND (? IS NULL OR instance_id IS NULL OR instance_id=?)"
    params = (host_id, instance_id, instance_id)
    rows = conn.execute("SELECT attempt_id,job_name,pool_id,status FROM colab_attempts WHERE " + scope, params).fetchall()
    current = {aid: name for aid, name, _, status in rows if status in ("running", "stopping")}
    ep_jobs_by_aid: dict[str, dict[str, Any]] = {}
    ep_any_jobs_by_aid: dict[str, dict[str, Any]] = {}
    if current:
        from .. import ephemeral as EP
        ep_path = EP._file(host_id)
        if strict_read:
            ep_rec: Any = None
            if ep_path.exists():
                ep_rec = json.loads(ep_path.read_text(encoding="utf-8"))
                if not isinstance(ep_rec, dict):
                    raise ValueError(f"ephemeral 记录格式损坏：{ep_path.name}")
        else:
            try:
                ep_rec = load_json(ep_path, None)
            except Exception:  # noqa: BLE001
                ep_rec = None
        if isinstance(ep_rec, dict) and (not instance_id or ep_rec.get("instance_id") == instance_id):
            for j in ep_rec.get("jobs") or []:
                if not isinstance(j, Mapping):
                    continue
                jaid = str(DB.row_attempt_id(j) or "").strip()
                # 实例停机确认仅按 attempt_id 精确匹配终态与日志，池任务严禁无身份按任务名回退防跨租约串账
                if jaid not in current:
                    continue
                ep_any_jobs_by_aid[jaid] = dict(j)
                if j.get("id", current[jaid]) == current[jaid] and j.get("status") in ("done", "failed", "killed"):
                    ep_jobs_by_aid[jaid] = dict(j)
    finished = len(current)
    cards = [removed] if removed is not None else _stopped_cards(conn, {r[2] for r in rows}, host_id, instance_id, now)
    for vm in cards:
        for slot in card_slots(vm):
            aid = slot.get("attempt_id")
            if aid in current and aid not in ep_jobs_by_aid and settle_unstarted(conn, vm, slot, now, lost=True):
                del current[aid]
            elif slot.get("drive_stage") == "preparing":
                mark_not_started(conn, slot, now)
            else:
                record_stage(conn, dict(slot, drive_stage="expired"), now)
    for aid in current:
        job = ep_jobs_by_aid.get(aid)
        if job:
            _record_attempt_finish_in_tx(conn, aid, **_worker_terminal(job, now))
        else:
            log_t, last_l = _extract_ephemeral_job_log(ep_any_jobs_by_aid.get(aid))
            _record_attempt_finish_in_tx(conn, aid, status="killed", rc=143, log_text=log_t,
                                         last_line=last_l, now=now, inferred="instance_stopped")
    affected = conn.execute("SELECT DISTINCT pool_id FROM colab_leases WHERE state IN ('releasing','active') AND " + scope, params).fetchall()
    cur = conn.execute("UPDATE colab_leases SET state='released', released_at=COALESCE(released_at, ?) "
                       "WHERE state IN ('releasing','active') AND " + scope, (now, *params))
    for aid, _, _, _ in rows:
        _set_attempt_kill_stage_in_tx(conn, aid, "released", now=now, require_stop_intent=True)
    if cur.rowcount > 0:
        for pid, in affected:
            DB.colab_bump_gen(conn, pool_id=pid)
    return finished


def acquire_lease(
    pool_id: str,
    project: str,
    host_id: str,
    *,
    holder: str = "",
    instance_id: str | None = None,
    job_id: int | None = None,
    attempt_id: str | None = None,
    expires_at: float | None = None,
    cu_rate: float | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """为池内 VM 签发卡槽租约（强制校验成员、项目非归档、effective_cap 与同主机唯一活跃租约，P1-02/P1-07/P1-18）。"""
    ensure_migrated()
    pid = canonical_pool_id(pool_id)
    owner = colab_pool_owner(pid)
    assert owner is not None
    now = util.now() if t is None else float(t)
    lid = f"lease-{uuid.uuid4().hex[:12]}"
    meta = {"cu_rate": float(cu_rate)} if cu_rate is not None and cu_rate > 0 else {}
    eff_holder = holder or owner
    with PJ._reg_locked():
        _require_project_active(project)
        _expire_stale_leases_committed(pid, now)
        with DB.colab_write_tx("获取 Colab 池卡槽租约") as conn:
            _ensure_pool_row_in_tx(conn, owner, t=now)
            _require_member_in_tx(conn, pid, eff_holder)
            _check_pool_capacity_in_tx(conn, pid, host_id, now)
            conn.execute(
                "INSERT INTO colab_leases(lease_id, pool_id, project, job_id, attempt_id, host_id, "
                "instance_id, holder, state, acquired_at, heartbeat_at, expires_at, meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
                (lid, pid, project, job_id, attempt_id, host_id, instance_id, eff_holder, now, now, expires_at, _json_dumps(meta)),
            )
            DB.colab_bump_gen(conn, pool_id=pid)
    return {"lease_id": lid, "pool_id": pid, "project": project, "host_id": host_id, "state": "active"}


def release_lease(lease_id: str, *, state: str = "released", t: float | None = None) -> bool:
    """幂等 CAS 转换卡槽租约状态（已 released/expired 不可逆转回 releasing，释放/过期时联动未结束尝试转 stopping，P1-4/P1-5）。"""
    if state not in ("released", "expired", "releasing"):
        raise ColabPoolError(400, f"非法租约状态：{state}")
    now = util.now() if t is None else float(t)
    with DB.colab_write_tx("释放 Colab 池卡槽租约") as conn:
        if state == "releasing":
            cur = conn.execute(
                "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                "WHERE lease_id = ? AND state = 'active'",
                (now, lease_id),
            )
        else:
            lrow = conn.execute(
                "SELECT attempt_id, expires_at FROM colab_leases WHERE lease_id = ? AND state IN ('active', 'releasing')",
                (lease_id,),
            ).fetchone()
            if lrow is None:
                return False
            aid = str(lrow[0]) if lrow[0] else None
            exp_at = float(lrow[1]) if lrow[1] is not None else None
            eff_rel = min(now, exp_at) if (state == "expired" and exp_at is not None) else now
            cur = conn.execute(
                "UPDATE colab_leases SET state = ?, released_at = COALESCE(released_at, ?), heartbeat_at = ? "
                "WHERE lease_id = ? AND state IN ('active', 'releasing')",
                (state, eff_rel, now, lease_id),
            )
            if cur.rowcount > 0 and aid:
                _stop_lease_attempts(conn, lease_id, now)
        if cur.rowcount > 0:
            lease_pool, = conn.execute("SELECT pool_id FROM colab_leases WHERE lease_id=?", (lease_id,)).fetchone()
            DB.colab_bump_gen(conn, pool_id=lease_pool)
            return True
    return False


def active_pool_hosts_map(*, t: float | None = None) -> dict[str, dict[str, Any]]:
    """一次加载全部活跃和释放中的租约。"""
    with DB.colab_read_conn() as conn:
        return instance_leases(conn, util.now() if t is None else t) if conn else {}


def active_lease_for_host(host_id: str, *, t: float | None = None) -> dict[str, Any] | None:
    if not host_id:
        return None
    with DB.colab_read_conn() as conn:
        return instance_leases(conn, util.now() if t is None else t, host_id).get(host_id) if conn else None


def registration_pool(raw, who):
    if raw is None:
        return None
    try:
        return need_pool_member(raw, who)
    except ColabPoolError as exc:
        raise EphemeralError(exc.code, exc.msg) from exc


def update_binding(rec, *, project, job_id, attempt_id, lease_id, materialized_job, clear_stale_jobs):
    """仅修改锁内记录。换尝试时只保留带新尝试编号的任务。"""
    changed = False
    if project and rec.get("project") != project:
        rec["project"] = str(project)
        changed = True
    if job_id is not None and rec.get("pool_job_id") != job_id:
        rec["pool_job_id"] = int(job_id)
        changed = True
    ids = (("attempt_id", attempt_id), ("lease_id", lease_id), ("materialized_job", materialized_job))
    return _update_binding_ids(rec, ids, clear_stale_jobs) or changed


def _update_binding_ids(rec, ids, clear_stale_jobs):
    changed = False
    for key, value in ids:
        if value is None or rec.get(key) == value:
            continue
        rec[key] = str(value) if value else None
        changed = True
        if key == "attempt_id" and clear_stale_jobs and value:
            rec["jobs"] = _bound_jobs(rec, value)
    return changed


def _bound_jobs(rec, attempt_id):
    return [j for j in (rec.get("jobs") or []) if isinstance(j, dict) and DB.row_attempt_id(j) == attempt_id]


def _target_match(target, current):
    """缺少任一编号表示没有证据，和明确冲突分开处理。"""
    if not target or not current:
        return None
    return current == str(target)


def stop_target_error(rec, hid, instance_id, attempt_id):
    """任一编号冲突即拒绝。至少一个编号须正向匹配。"""
    rec_iid = str(rec.get("instance_id") or "")
    instance_match = _target_match(instance_id, rec_iid)
    if instance_match is False:
        return f"实例编号不匹配（当前 {rec_iid} != 目标 {instance_id}），已拒绝误停新实例"
    rec_aid = str(rec.get("attempt_id") or "")
    attempt_match = _target_match(attempt_id, rec_aid)
    if attempt_match is False:
        return f"执行尝试编号不匹配（当前 {rec_aid} != 目标 {attempt_id}）"
    if instance_match or attempt_match:
        return None
    return f"缺少匹配的实例编号或执行尝试编号（无法核实 {hid} 仍为目标执行），已拒绝停机防误杀"


def merge_slot_jobs(rec, projects, project_jobs):
    """其他槽位只并入池事务副本，避免将邻槽日志写入原项目的临时实例记录。"""
    jobs = list(rec.get("jobs") or [])
    for pid in set(projects.values()) - {rec["project"]}:
        source = dict(rec, jobs=[])
        rows = project_jobs(pid, source)
        jobs.extend(row for row in rows if projects.get(DB.row_attempt_id(row)) == pid)
    rec["jobs"] = jobs


def valid_attempt_interval(start, end):
    return math.isfinite(start) and math.isfinite(end) and start <= end


def keep_terminal(prev, new_st, start, end, *, pooled_attempt):
    """池内同次执行同终态取最早有效截止，普通同名任务取最新。"""
    if prev is None:
        return False
    prev_st = prev.get("status")
    if prev_st in ("done", "failed") and new_st == "unknown":
        return True
    prev_end = float(prev.get("end_ts") or 0)
    if pooled_attempt and prev_st == new_st and new_st != "unknown":
        return start <= prev_end <= end
    return (prev_st == "unknown") == (new_st == "unknown") and prev_end > end


def register_instance(rec, old, now, *, materialized_job=None):
    from .. import users as U
    from .ownership import registration

    hid = rec["host_id"]
    return registration(rec, {hid: active_lease_for_host(hid, t=now)}, U.owner_of,
                        old=old, materialized_job=materialized_job)


def record_instance_end(rec, ended_at):
    """只为实际计费池保留待结算区间，普通临时机不写入池状态。"""
    from .. import users as U
    from .billing import record_ended_instance
    from .ownership import instance_pool, is_colab_instance, matching_lease

    et = round(_fnum(ended_at) or 0., 3)
    if et <= 0 or not LS.primary():
        return
    hid = rec["host_id"]
    lease = matching_lease(rec, {hid: active_lease_for_host(hid, t=et)})
    if not is_colab_instance(rec, lease):
        return
    pid = instance_pool(rec, lease, U.owner_of)
    if not pid:
        return
    acc = U.account(colab_pool_owner(pid))
    if not acc:
        return
    start = _fnum(rec.get("started_at") or rec.get("first_seen")) or et
    managed = bool(lease or rec.get("colab_pool"))
    span = dict(host_id=hid, instance_id=rec.get("instance_id"), project=rec.get("project"),
                colab_pool=pid if managed else None, billing_kind="pool" if managed else "personal",
                started_at=round(min(start, et), 3), ended_at=et, cu_rate=rec.get("cu_rate"))
    record_ended_instance(acc["name"], span, last_ended_at=et, create_if_missing=True, t=et)


def backfill_rate(user, observed, saved, t, wake):
    """结算后复核当前样本、唯一在线实例和租约。只改最新记录的空单价。"""
    from .. import ephemeral as EP
    from . import model
    with EP._locked():
        records = EP._load_all_unlocked()
        with DB.colab_read_conn() as conn:
            if conn is None:
                return
            with conn:
                conn.execute("BEGIN")
                row = model._provider_row(conn, model.colab_pool_id(user))
                current = model._json_loads_dict(row[0]) if row else {}
                if any(current.get(k) != saved.get(k) for k in ("active_at", "metrics_updated", "rate", "active")):
                    return
                obs = model.observe_instances(user, records, model.instance_leases(conn, t))
        if len(obs.online) != 1:
            return
        candidate = obs.online[0]
        if any(candidate.get(k) != observed.get(k) for k in ("host_id", "instance_id", "project", "first_seen")):
            return
        rec = next(r for r in records if r["host_id"] == candidate["host_id"])
        if rec.get("cu_rate") is None:
            EP.save_json(EP._file(rec["host_id"]), dict(rec, cu_rate=saved["rate"]))
            if wake is not None and rec.get("project"):
                wake.append(rec["project"])


def active_pool_hosts(pool_id: str) -> set[str]:
    """返回当前持有该 Colab 池未过期活跃/释放中租约的 VM host_id 集合。"""
    if not is_colab_pool_id(pool_id):
        return set()
    pid = canonical_pool_id(pool_id)
    now = util.now()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return set()
        rows = conn.execute(
            "SELECT DISTINCT host_id FROM colab_leases WHERE pool_id = ? "
            "AND (state = 'releasing' OR (state = 'active' AND (expires_at IS NULL OR expires_at > ?)))",
            (pid, now),
        ).fetchall()
        return {str(r[0]) for r in rows if r[0]}


def pool_for_project(pid: str, owner: str | None = None) -> str | None:
    """查找项目 pid 关联的 Colab 池 ID（优先项目队列所在池，其次项目主人默认池）。"""
    ensure_migrated()
    with DB.colab_read_conn() as conn:
        if conn is not None:
            row = conn.execute(
                "SELECT pool_id FROM colab_queues WHERE project = ? ORDER BY updated_at DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if row and row[0]:
                return str(row[0])
            lrow = conn.execute(
                "SELECT pool_id FROM colab_leases WHERE project = ? ORDER BY acquired_at DESC LIMIT 1",
                (pid,),
            ).fetchone()
            if lrow and lrow[0]:
                return str(lrow[0])
    if owner and USER_ID_RE.fullmatch(owner):
        return colab_pool_id(owner)
    return None


@dataclass(frozen=True)
class _LogSource:
    """日志所属的物化清单与尝试。"""

    host: str | None
    instance: str | None
    attempt: str | None
    jobs: str
    meta: dict[str, Any]


def _read_live_tail(
    log_source: _LogSource,
    raw_text: str,
    t: float | None,
    live_log_fn: Callable[..., dict[str, Any]] | None,
    jname: str,
    n_lines: int,
    project: str,
    *, snapshot: bool = False,
) -> tuple[str, bool, bool, str]:
    """仅传输异常允许退回已保存的尾日志。"""
    from .. import queuectl as QCTL
    source = "sqlite_cache" if raw_text else "offline"
    online = False
    live_truncated = False
    if log_source.attempt and log_source.host:
        ep_host = _online_pool_agent_host(log_source.host, log_source.instance, t=t, attempt_id=log_source.attempt)
        if ep_host is not None or live_log_fn is not None:
            eff_jobs_rel = str(log_source.meta.get("jobs_name") or log_source.jobs or "jobs.txt").strip() or "jobs.txt"
            lease_work = str(log_source.meta.get("work_dir") or "").strip()
            ep_dr = str(ep_host.get("data_root") or "").strip() if ep_host is not None else ""
            if not lease_work:
                if ep_dr and not log_source.meta.get("warm_reuse"):
                    lease_work = f"{ep_dr.rstrip('/')}/work"
                else:
                    lease_work = lease_work_dir(log_source.attempt)
            log_spec: dict[str, Any] = {
                "root": lease_work,
                "jobs": eff_jobs_rel,
                "job": jname,
                "lines": n_lines,
                "max_bytes": SNAPSHOT_BYTES if snapshot else LOG_MAX_BYTES,
                "attempt_id": log_source.attempt,
            }
            if ep_dr and not log_source.meta.get("warm_reuse"):
                _, _, slug = QCTL.external_run_dirs(ep_dr, project, lease_work, eff_jobs_rel)
                log_spec["data_root"] = ep_dr
                log_spec["ext_run_rel"] = f"runs/{project}/{slug}"
            from .. import link as LK
            try:
                if live_log_fn is not None:
                    lres = live_log_fn(log_source.host, log_spec, instance_id=log_source.instance)
                else:
                    assert ep_host is not None
                    lres = LK.link_for(ep_host).op("job_log", log_spec, timeout=4.0 if snapshot else 15.0, need_primary=False)
                if isinstance(lres, Mapping) and lres.get("ok") is not False:
                    llines = lres.get("lines")
                    if isinstance(llines, list) and any(llines):
                        raw_text = "\n".join(str(x) for x in llines)
                        live_truncated = bool(lres.get("truncated"))
                        source = "live"
                        online = True
                    elif isinstance(lres.get("text"), str) and lres["text"]:
                        raw_text = lres["text"]
                        live_truncated = bool(lres.get("truncated"))
                        source = "live"
                        online = True
                elif isinstance(lres, Mapping) and int(lres.get("code") or 0) in (400, 403):
                    raise ColabPoolError(int(lres["code"]), str(lres.get("error") or "尾日志读取被目录围栏拒绝"))
            except ColabPoolError:
                raise
            except LK.LinkTransportError:
                # 仅明确传输异常/离线回落缓存或离线提示
                online = False
            except LK.LinkError as le:
                if le.code in (400, 403):
                    raise ColabPoolError(le.code, le.msg) from le
                online = False
            except Exception:  # noqa: BLE001 — 其余非预期传输异常回落离线
                online = False
    return source, online, live_truncated, raw_text


def capture_attempt_tail(pid: str, hid: str, iid: str | None, aid: str, now: float) -> str | None:
    """清理目录前只读一次当前尝试。远端读取在事务外，失败时仍可用已同步的心跳。"""
    if not iid or not aid:
        return None
    with DB.colab_read_conn() as conn:
        if conn is None:
            return None
        row = conn.execute(
            "SELECT a.project, a.jobs_name, a.job_name, a.meta_json FROM colab_attempts a "
            "JOIN colab_jobs j ON j.current_attempt_id = a.attempt_id AND j.job_id = a.job_id "
            "WHERE a.attempt_id = ? AND a.pool_id = ? AND a.host_id = ? AND a.instance_id = ? "
            "AND a.status IN ('running', 'stopping')", (aid, pid, hid, iid),
        ).fetchone()
    if not row:
        return None
    src = _LogSource(hid, iid, aid, row[1], _json_loads_dict(row[3]))
    try:
        _, _, truncated, text = _read_live_tail(src, "", now, None, row[2], SNAPSHOT_LINES, row[0], snapshot=True)
    except ColabPoolError:
        # 自动收尾不得因日志拒读阻塞。交互读取仍透传目录围栏错误。
        return None
    return log_snapshot(text, truncated=truncated) if text.strip() else None


def save_before_stop(pid: str, hid: str, iid: str | None, aid: str, now: float) -> None:
    """主动停单和预算止损会先清理目录，不能等终态心跳再读取。"""
    tail = capture_attempt_tail(pid, hid, iid, aid, now)
    if tail:
        with DB.colab_write_tx("保留 Colab 停单前尾日志") as conn:
            if _save_tail_in_tx(conn, aid, tail, tail.splitlines()[-1][:500], now):
                DB.colab_bump_gen(conn, pool_id=pid)


def _save_tail_in_tx(conn: sqlite3.Connection, aid: str, text: str, last: str | None, now: float) -> int:
    """只同步仍在执行的尝试，重跑后不得覆盖新任务的末行。"""
    cur = conn.execute(
        "UPDATE colab_attempts SET log_text = ?, last_line = COALESCE(?, last_line), log_mtime = ? "
        "WHERE attempt_id = ? AND status IN ('running', 'stopping')",
        (text, last, now, aid),
    )
    if cur.rowcount:
        conn.execute(
            "UPDATE colab_jobs SET log_tail = ?, last_line = COALESCE(?, last_line), log_mtime = ?, updated_at = ? "
            "WHERE job_id = (SELECT job_id FROM colab_attempts WHERE attempt_id = ?) "
            "AND current_attempt_id = ? AND status IN ('running', 'stopping')",
            (text, last, now, now, aid, aid),
        )
    return cur.rowcount


def _update_attempt_meta_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    mutator: Callable[[dict[str, Any]], bool],
) -> dict[str, Any] | None:
    """在当前写事务内基于最新 meta_json 原子合并更新，避免旧快照覆盖中间写入字段（Lost Update）。"""
    if not attempt_id:
        return None
    row = conn.execute("SELECT meta_json,pool_id FROM colab_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if row is None:
        return None
    am = _json_loads_dict(row[0])
    if mutator(am):
        DB.colab_bump_gen(conn, pool_id=row[1])
        conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), attempt_id))
    return am


def _set_attempt_kill_stage_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    stage: str,
    *,
    release: bool | None = None,
    stop_op_id: str | None = None,
    now: float,
    require_stop_intent: bool = True,
) -> str | None:
    """持久化推进并记录 attempt 的停止阶段（accepted -> exited -> cleaned -> released，P2-03 / P2-C）：
    - 仅对存在明确独立停止操作意图（stop_op_id/kill_requested/budget_stopped/stopping）或首次 accepted 推进阶段，
      自然结束后的空闲释卡绝不误标 cleaned；
    - 相同阶段重复上报保持原 kill_stage_at 不变。"""
    if not attempt_id or stage not in KILL_STAGE_LABELS:
        return stop_op_id
    ar = conn.execute("SELECT meta_json, status FROM colab_attempts WHERE attempt_id = ?", (attempt_id,)).fetchone()
    if ar is None:
        return stop_op_id
    am = _json_loads_dict(ar[0])
    a_st = str(ar[1] or "")
    has_intent = bool(
        am.get("stop_op_id")
        or am.get("kill_requested")
        or am.get("budget_stopped")
        or a_st == "stopping"
    )
    if require_stop_intent and stage != "accepted" and not has_intent:
        return str(am.get("stop_op_id") or "") or None
    eff_op = str(am.get("stop_op_id") or "").strip() or (str(stop_op_id).strip() if stop_op_id else "")
    if stage == "accepted" and not eff_op:
        eff_op = f"stop-{uuid.uuid4().hex[:12]}"
    order = ("accepted", "exited", "cleaned", "released")
    prev = str(am.get("kill_stage") or "")
    if prev in order and order.index(stage) <= order.index(prev):
        changed_meta = False
        if release is True and not am.get("kill_release"):
            am["kill_release"] = True
            changed_meta = True
        elif release is False and am.get("kill_release") is None:
            am["kill_release"] = False
            changed_meta = True
        if eff_op and not am.get("stop_op_id"):
            am["stop_op_id"] = eff_op
            changed_meta = True
        if changed_meta:
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), attempt_id))
        return eff_op or None
    if stage == "accepted":
        am["kill_requested"] = True
    if eff_op:
        am["stop_op_id"] = eff_op
    am["kill_stage"] = stage
    if release is True:
        am["kill_release"] = True
    elif release is False and am.get("kill_release") is None:
        am["kill_release"] = False
    am["kill_stage_at"] = round(now, 3)
    conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), attempt_id))
    return eff_op or None


def _prefetch_board_deps_for_pool(pid: str, now: float) -> dict[tuple[str, str], Mapping[str, Any]]:
    """在开启 SQLite 写事务之前预取本池 queued 任务引用的外部跨机/跨池依赖，彻底杜绝写事务内调用 waits 产生锁序反转（P1-N07）。"""
    needed_projs: set[str] = set()
    pool_keys: set[tuple[str, str]] = set()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return {}
        for proj, name in conn.execute("SELECT project, name FROM colab_jobs WHERE pool_id = ?", (pid,)).fetchall():
            pool_keys.add((str(proj), str(name)))
        qrows = conn.execute(
            "SELECT project, hints_json FROM colab_jobs WHERE pool_id = ? AND status = 'queued'",
            (pid,),
        ).fetchall()
    for proj, hj in qrows:
        p_s = str(proj)
        for dp, dn, _any_ok in WP.dep_keys(_json_loads_dict(hj), p_s):
            if (dp, dn) not in pool_keys:
                needed_projs.add(dp)
    if not needed_projs:
        return {}
    try:
        from .. import waits as W
        from ..state import snapshot as _board_snapshot
        return dict(W.board_deps_snapshot(_board_snapshot(), projects=needed_projs, t=now).get("jobs") or {})
    except Exception:  # noqa: BLE001 — 跨机快照读取异常时保守视为未满足
        return {}


def _pool_dep_status_maps_in_conn(
    conn: sqlite3.Connection,
    pid: str,
) -> tuple[dict[tuple[int, str], str], dict[tuple[str, str], str]]:
    """加载池内所有任务状态映射用于依赖判断（同队列优先；跨清单同名严格复用 waits_deps_overlay 的 updated_at/end_ts 最新裁决语义，P1-N07）。"""
    by_q: dict[tuple[int, str], str] = {}
    by_proj: dict[tuple[str, str], str] = {}
    rank_by_proj: dict[tuple[str, str], tuple[int, float, int]] = {}
    rows = conn.execute(
        "SELECT queue_id, project, name, status, updated_at, end_ts FROM colab_jobs WHERE pool_id = ?",
        (pid,),
    ).fetchall()
    for qid, proj, jname, st, upd_at, end_ts in rows:
        qi = int(qid)
        qs = (qi, str(jname))
        ps = (str(proj), str(jname))
        st_s = str(st)
        by_q[qs] = st_s
        upd = float(upd_at or 0.0)
        if st_s in ("running", "stopping"):
            cand_rank = (2, upd, -qi)
        elif st_s in ("queued", "verify"):
            cand_rank = (1, upd, -qi)
        else:
            t_end = float(end_ts) if end_ts is not None else upd
            cand_rank = (0, t_end, -qi)
        prev_r = rank_by_proj.get(ps)
        if prev_r is None or cand_rank > prev_r:
            rank_by_proj[ps] = cand_rank
            by_proj[ps] = st_s
    return by_q, by_proj


def _deps_satisfied_for_job(
    qid: int,
    proj: str,
    hints: Mapping[str, Any],
    by_q: Mapping[tuple[int, str], str],
    by_proj: Mapping[tuple[str, str], str],
    *,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> bool:
    """校验任务 hints 中的 after=/afterany= 前置依赖是否已全部满足（事务内纯查表，零锁序反转，P1-08/P1-N07）。"""
    deps = WP.dep_keys(dict(hints), proj)
    if not deps:
        return True
    for dp, dn, any_ok in deps:
        st = by_q.get((qid, dn)) if dp == proj else None
        if st is None:
            st = by_proj.get((dp, dn))
        if st is not None:
            if any_ok:
                if st not in ("done", "failed", "killed"):
                    return False
            elif st != "done":
                return False
            continue
        entry = (board_jobs or {}).get((dp, dn))
        est = str(entry.get("st") or "") if isinstance(entry, Mapping) else ""
        if any_ok:
            if est not in ("done", "failed"):
                return False
        elif est != "done":
            return False
    return True


def _queue_busy_counts_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    grab: Mapping[str, Any] | None = None,
    *,
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
) -> dict[int, int]:
    """统一统计池内每条队列当前占用数：running/stopping + launching + 可选在途 submitting/running/needs_reconcile 抢卡（P1-08/P1-N07）。"""
    busy: dict[int, int] = {}
    for qid, cnt in conn.execute(
        "SELECT queue_id, COUNT(*) FROM colab_jobs WHERE pool_id = ? AND status IN ('running', 'stopping') GROUP BY queue_id",
        (pid,),
    ).fetchall():
        busy[int(qid)] = int(cnt)
    if grab is not None:
        for qid, cnt in _launching_queue_counts(grab).items():
            busy[qid] = busy.get(qid, 0) + cnt
        if include_inflight_grabs:
            _add_inflight(conn, pid, grab, busy, exclude_task_id)
    return busy


def _add_inflight(conn, pid, grab, busy, exclude_task_id):
    inflight_jids = {int(gt["job_id"]) for gt in grab.get("tasks") or []
                     if isinstance(gt, Mapping) and gt.get("status") in INFLIGHT_GRAB_STATES
                     and isinstance(gt.get("job_id"), int)
                     and not (exclude_task_id and str(gt.get("id") or "") == exclude_task_id)}
    if inflight_jids:
        qs = ",".join("?" for _ in inflight_jids)
        for qid, cnt in conn.execute(
            f"SELECT queue_id, COUNT(*) FROM colab_jobs WHERE pool_id = ? AND status = 'queued' AND job_id IN ({qs}) GROUP BY queue_id",
            [pid, *inflight_jids],
        ):
            busy[int(qid)] = busy.get(int(qid), 0) + int(cnt)


def _row_to_sched_job(r: tuple[Any, ...], pid: str) -> dict[str, Any]:
    sub = str(r[7] or "")
    opts = job_resource_hints(r[11], str(r[6]))
    if "public=" in str(r[6]) or not ("drive" in opts or "pull" in opts):
        try:
            opts.update(_drive_hints(str(r[6])))
        except ColabPoolError:
            opts["invalid_drive"] = True
    return {
        "job_id": int(r[0]),
        "queue_id": int(r[1]),
        "project": str(r[2]),
        "jobs_name": str(r[3]),
        "job_name": str(r[4]),
        "line": str(r[5]),
        "cmd": str(r[6]),
        "submitted_by": sub or (colab_pool_owner(pid) or ""),
        "created_at": float(r[8] or 0),
        "pos": int(r[9] or 0),
        "est_min": float(r[10]) if r[10] is not None else None,
        "hints": opts,
        "par": int(r[12] or 1),
    }


def _replaceable_grab_task_ids_for_job(
    pid: str,
    grab: Mapping[str, Any] | None,
    job_id: int,
    *,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    """返回指定 job 对应可由在线热卡原子撤销的未投递在途抢卡任务 ID 集合（供候选筛选与最终预约共用，P1-G）。"""
    if not isinstance(grab, Mapping):
        return set()
    from .. import agent as AG
    prov_st = AG.provider_status(pid)
    prov_inflight = frozenset(str(x) for x in (prov_st.get("inflight_ops") or []) if x)
    out: set[str] = set()
    for gt in grab.get("tasks") or []:
        if not isinstance(gt, Mapping) or gt.get("job_id") != job_id:
            continue
        gt_id = str(gt.get("id") or "")
        if not gt_id or gt_id in exclude_task_ids:
            continue
        if str(gt.get("status") or "") not in ("submitting", "running"):
            continue
        if not _grab_already_delivered(pid, gt, prov_inflight):
            out.add(gt_id)
    return out


def _job_schedulable_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    job_id: int,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_job_ids: set[int] | frozenset[int] = frozenset(),
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    card: Mapping[str, Any] | None = None,
    history=None,
    check_cu_budget: bool = True,
    context: _QueueRound | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """复核指定 queued 任务当前是否合法且可立即调度（成员、项目未归档、队列 par、硬件兼容、CU 余额预留与前置依赖，P1-08/P1-N07/#1171）。"""
    excl = set(exclude_job_ids)
    if grab is not None:
        excl |= _launching_job_ids(grab)
    if job_id in excl:
        return None
    row = conn.execute(
        "SELECT j.job_id, j.queue_id, j.project, q.jobs_name, j.name, j.line, j.cmd, j.submitted_by, "
        "j.created_at, j.pos, j.est_min, j.hints_json, q.par "
        "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
        "WHERE j.job_id = ? AND j.pool_id = ? AND j.status = 'queued'",
        (job_id, pid),
    ).fetchone()
    if row is None:
        return None
    job = _row_to_sched_job(row, pid)
    if DP.plan_for(job, DP.policy(conn, pid, now)) is None:
        return None
    if _is_project_archived(job["project"]) or project_pauses(now).reason(pid, job["project"]):
        return None
    if job["submitted_by"] and not _is_member_in_conn(conn, pid, job["submitted_by"]):
        return None
    estimate_job(job, history)
    pool = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
    allowed = _pool_effective_targets(pool, grab if grab is not None else _mapping_or_empty(_json_loads_dict(pool[9]).get("grab")))
    job["targets"], job["target_block_reason"] = job_targets(job["hints"], allowed)
    if not _job_matches_card(job, card, util.now() if now is None else now):
        return None
    if check_cu_budget:
        def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
        _, max_cu = _effective_job_limits(job["hints"], default_timeout_min=def_tm, default_max_cu=def_cu)
        excl_tids = set(exclude_task_ids)
        if exclude_task_id:
            excl_tids.add(exclude_task_id)
        if not include_inflight_grabs and grab is not None:
            excl_tids |= _replaceable_grab_task_ids_for_job(pid, grab, job_id, exclude_task_ids=excl_tids)
        ok_cu, _, _ = _reserve_cu_check_in_conn(
            conn, pid, max_cu, util.now() if now is None else float(now),
            submitted_by=job["submitted_by"], grab=grab, exclude_task_ids=excl_tids,
        )
        if not ok_cu:
            return None
    q_busy = context.busy if context is not None else _queue_busy_counts_in_conn(
        conn, pid, grab,
        include_inflight_grabs=include_inflight_grabs,
        exclude_task_id=exclude_task_id,
    )
    if q_busy.get(job["queue_id"], 0) >= job["par"]:
        return None
    by_q, by_proj = context.deps if context is not None else _pool_dep_status_maps_in_conn(conn, pid)
    if not _deps_satisfied_for_job(job["queue_id"], job["project"], job["hints"], by_q, by_proj, board_jobs=board_jobs):
        return None
    return job


def _next_queued_job_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_job_ids: set[int] | frozenset[int] = frozenset(),
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    card: Mapping[str, Any] | None = None,
    history=None,
    fresh: bool = False,
    check_cu_budget: bool = True,
    now: float | None = None,
    context: _QueueRound | None = None,
    targets: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """真实选单只取统一排位中的首个可运行候选。"""
    plan = _queue_plan_in_conn(
        conn, pid, grab=grab, context=context, exclude_job_ids=exclude_job_ids, include_inflight_grabs=include_inflight_grabs,
        exclude_task_id=exclude_task_id, board_jobs=board_jobs, card=card, history=history, fresh=fresh, check_cu_budget=check_cu_budget, now=now, targets=targets,
    )
    return plan[0] if plan else None


def _warm_jobs_in_conn(conn, pid, grab, card, now, board_jobs, history, context, held=0.):
    if not context.loaded:
        _load_queue_in_conn(conn, pid, grab, now, board_jobs, history, context, replace=True)
    return context.warm_jobs(conn, pid, card, now, held)


def idle_eligibility_in_conn(conn, pid, grab, card, now, board_jobs, history, context, *, occupied=False):
    """保卡和投递复核共用本轮热卡候选，包括成员、依赖、清单并发和可替换预留。"""
    decision = card_eligibility(card, now=now, occupied=occupied)
    if decision.reason != "no_job":
        return decision
    job = next(_warm_jobs_in_conn(conn, pid, grab, card, now, board_jobs, history, context), None)
    return job_eligibility(job, card, now) if job else decision


def current_release_permit_in_conn(conn, pid, grab, card, now, idle_s, board_jobs, history, context, occupied):
    """重派和实际领取都按当前队列复核。只有自然空闲许可受新任务影响。"""
    if card.get("cancel_release"):
        from .. import agent
        if not verified_cancel(conn, pid, grab, card, now, agent.provider_status(pid, t=now), releasing=True):
            return None
    kind = release_permit(card, grab, now, idle_s=idle_s)
    if card.get("unstarted_op_id") and occupied.intersection((card.get("host_id"), card.get("instance_id"))):
        return None
    if kind == "idle" or (kind == "lifetime" and card.get("state") == "warm_idle"):
        conflict = card.get("host_id") in occupied or card.get("instance_id") in occupied
        idle = idle_projection(card) if card.get("state") == "releasing" else card
        eligibility = idle_eligibility_in_conn(conn, pid, grab, idle, now, board_jobs, history, context, occupied=conflict)
        if eligibility.outcome != "releasable":
            return None
    return kind


def _load_queue_in_conn(conn, pid, grab, eff_now, board_jobs, history, context, *, replace,
                        targets=None, exclude_task_id=None, check_cu_budget=True, fairness=None, provider_state=None, pause_at=None):
    """只加载不随选卡变化的条件。清单占用、在途自占和余额在取队首时判断。"""
    rows = conn.execute(
        "SELECT j.job_id, j.queue_id, j.project, q.jobs_name, j.name, j.line, j.cmd, j.submitted_by, "
        "j.created_at, j.pos, j.est_min, j.hints_json, q.par, j.last_host, j.current_attempt_id, j.gpu_n "
        "FROM colab_jobs j JOIN colab_queues q ON j.queue_id = q.queue_id "
        "WHERE j.pool_id = ? AND j.status = 'queued' "
        "ORDER BY j.queue_id ASC, j.pos ASC, j.job_id ASC",
        (pid,),
    ).fetchall()
    context.loaded = True
    if not rows:
        return
    context.busy = _queue_busy_counts_in_conn(conn, pid, grab, include_inflight_grabs=False)
    context.deps = _pool_dep_status_maps_in_conn(conn, pid)
    excl = _launching_job_ids(grab) if grab is not None else set()
    # 单次候选筛选仅预取一次池余额、预留总量、可撤销抢卡自占预留与池默认配置，杜绝 N+1 与自占预算误拒
    excl_tids = {exclude_task_id} if exclude_task_id else frozenset()
    def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
    ps = provider_state
    if ps is None or targets is None:
        prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id=?", (pid,)).fetchone()
        ps = _json_loads_dict(prow[9]) if prow else {}
        if targets is None:
            targets = _pool_effective_targets(prow, grab if grab is not None else _mapping_or_empty(ps.get("grab")))
    bal_cu = _pool_balance_cu_in_conn(conn, pid, ps=ps) if check_cu_budget else None
    self_grab_cu_by_jid: dict[int, float] = {}
    if bal_cu is not None and replace and isinstance(grab, Mapping):
        from .. import agent as AG
        prov_inflight_s = frozenset(str(x) for x in (AG.provider_status(pid).get("inflight_ops") or []) if x)
        for gt in grab.get("tasks") or []:
            if not isinstance(gt, Mapping) or gt.get("job_id") is None:
                continue
            gt_id = str(gt.get("id") or "")
            if gt_id in excl_tids or str(gt.get("status") or "") not in ("submitting", "running"):
                continue
            att_g = _mapping_or_empty(gt.get("attempt"))
            if att_g.get("refused"):
                continue
            if not _grab_already_delivered(pid, gt, prov_inflight_s):
                rcu_g = _positive_finite_float(att_g.get("reserved_cu"))
                if rcu_g:
                    gjid = int(gt["job_id"])
                    self_grab_cu_by_jid[gjid] = self_grab_cu_by_jid.get(gjid, 0.0) + rcu_g

    policy = DP.policy(conn, pid, eff_now, ps)
    if fairness is None:
        members = [binding["user"] for binding in policy[1].values()]
        if not any(is_owner(pid, member) for member in members):
            members.append(colab_pool_owner(pid) or "")
        fairness = _member_fairness(conn, pid, eff_now, members, ps)
    weights = {k.lower(): w for k, w in fairness["member_weights"].items()}
    usage = {k.lower(): u for k, u in fairness["member_cu_7d"].items()}
    if check_cu_budget:
        context.budget = _QueueBudget(ps, bal_cu, usage, replaceable=self_grab_cu_by_jid)
        if bal_cu is not None:
            context.budget.reserved = _reserved_cu_in_conn(
                conn, pid, eff_now, grab=grab, exclude_task_ids=excl_tids, budget=context.budget)
    archived = PJ.archived()
    pauses = project_pauses(eff_now if pause_at is None else pause_at)
    for r in rows:
        job = _row_to_sched_job(r, pid)
        jid, qid, project = job["job_id"], job["queue_id"], job["project"]
        user = job["submitted_by"].lower()
        estimate_job(job, history)
        timeout, max_cu = _effective_job_limits(job["hints"], default_timeout_min=def_tm, default_max_cu=def_cu)
        job["targets"], job["target_block_reason"] = job_targets(job["hints"], targets)
        job["pause_reason"] = pauses.reason(pid, project)
        eligible = (not job["pause_reason"] and DP.plan_for(job, policy) is not None and jid not in excl and user in weights
                    and project not in archived and _job_matches_card(job, None)
                    and _deps_satisfied_for_job(qid, project, job["hints"], *context.deps, board_jobs=board_jobs))
        job.update(eligible=eligible, timeout_min=timeout, member_weight=weights.get(user, 1.0),
                   member_cu_7d=usage.get(user, 0.0), last_host=r[13], attempt_id=r[14], gpu_n=r[15])
        context.jobs[jid] = job
        context.limits[jid] = max_cu


def _queue_plan_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_job_ids: set[int] | frozenset[int] = frozenset(),
    include_inflight_grabs: bool = True,
    exclude_task_id: str | None = None,
    board_jobs: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
    card: Mapping[str, Any] | None = None,
    history=None,
    provider_state=None,
    fresh: bool = False,
    check_cu_budget: bool = True,
    now: float | None = None,
    held_cu: float = 0.0,
    forecast: _Forecast | None = None,
    pause_at: float | None = None,
    fairness: Mapping[str, Any] | None = None,
    include_blocked: bool = False,
    context: _QueueRound | None = None,
    targets: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """批量判定准入。真放行按当前容量筛选，预览额外保留受阻任务并模拟队列并行度。"""
    excl = set(exclude_job_ids)
    if grab is not None:
        excl |= _launching_job_ids(grab)
    eff_now = util.now() if now is None else float(now)
    ctx = context or _QueueRound()
    if not ctx.loaded:
        _load_queue_in_conn(conn, pid, grab, eff_now, board_jobs, history, ctx, targets=targets,
                            replace=context is not None or not include_inflight_grabs, exclude_task_id=exclude_task_id,
                            check_cu_budget=check_cu_budget, fairness=fairness, provider_state=provider_state, pause_at=pause_at)
    if not ctx.jobs:
        return []
    q_busy = ctx.busy.copy()
    if include_inflight_grabs and grab is not None:
        _add_inflight(conn, pid, grab, q_busy, exclude_task_id)
    jobs = []
    for jid, base in ctx.jobs.items():
        job = base.copy() if context is not None else base
        par_blocked = forecast is None and q_busy.get(job["queue_id"], 0) >= job["par"]
        if include_blocked:
            job["par_blocked"] = job["eligible"] and par_blocked
        eligible = (job["eligible"] and jid not in excl and not par_blocked
                    and (card is None or _job_matches_card(job, card, eff_now, fresh=fresh)))
        if ctx.budget and (eligible or forecast is not None):
            ok = ctx.budget.allows(conn, pid, eff_now, job, ctx.limits[jid], replace=not include_inflight_grabs,
                                   held=held_cu, preview=forecast is not None, explain=include_blocked)
            eligible = eligible and ok
        if eligible or forecast is not None or include_blocked:
            job["eligible"] = eligible
            jobs.append(job)
    return _rank_and_forecast(jobs, eff_now, forecast, q_busy, excl)


def _occupied_pool_slots_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    grab: Mapping[str, Any],
    now: float,
    *,
    include_inflight_grabs: bool = True,
    include_idle_web: bool = True,
    exclude_host_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
) -> int:
    """铁律 3 全池唯一并发槽位占用计算（活跃/释放中租约 + 未确认收尾尝试 + 无租约 releasing/launching 热卡 + 可选在途抢卡任务，P0-R03/P0-V04/P1-Q02）。"""
    lease_hosts = {str(host or aid) for host, aid, _ in physical_occupancy(conn, pid, now)}
    inflight_grab_n = (
        sum(
            1 for t in (grab.get("tasks") or [])
            if isinstance(t, Mapping)
            and t.get("status") in INFLIGHT_GRAB_STATES
            and str(t.get("id") or "") not in exclude_task_ids
        )
        if include_inflight_grabs
        else 0
    )
    # 尚未收到两阶段 stop 确认消失的 releasing 热卡以及 launching 热卡必须持续占槽，杜绝旧卡未停先开新卡或预留第二张热卡
    extra_card_n = 0
    for c in (grab.get("warm_cards") or {}).values():
        if not isinstance(c, Mapping):
            continue
        # 网页卡收编时即占名额。推演会单独添加可复用的待命槽。
        idle_web = include_idle_web and c.get("attach_by") == "endpoint" and c.get("state") == "warm_idle"
        if not idle_web and not c.get("slot_states") and str(c.get("state") or "") not in ("releasing", "draining_release", "launching", "resetting", "start_pending", "reconcile_hold"):
            continue
        chid = str(c.get("host_id") or "").strip()
        if exclude_host_id and chid == exclude_host_id:
            continue
        if chid and chid in lease_hosts:
            continue
        extra_card_n += 1
    return len(lease_hosts) + inflight_grab_n + extra_card_n


def stop_recovered(pid, card, events):
    """回执和可信列表均可确认消失。只有重试过的本轮停卡需要恢复事件。"""
    if card.get("state") == "releasing" and card.get("stop_fail_count"):
        events.append(dict(kind="grab", host=pid, who=colab_pool_owner(pid),
                           msg=f"Colab 池 {pid} 会话 {card.get('session_name')} 重试后已确认停卡"))


def _release_decision(card, grab, now, manual, idle_s, generation):
    from .card_lifecycle import recovery_protected
    if recovery_protected(card) and generation is None:
        return None
    if generation is None and result_release_decision(card, now=now) == "rescue":
        enter_result_rescue(card, now=now, reason="result_unconfirmed")
        return None
    kind = release_permit(card, grab, now, idle_s=idle_s, manual=manual, recovery_generation=generation)
    if not kind:
        return None
    if generation is not None:
        decision = transition(card, "recovery_cancel_release", policy=kind, now=now,
                              evidence=dict(generation=generation, release_ready=True))
        if not decision.allowed:
            return None
        card["cancel_release"] = card.pop("recovery")
        card["cancel_release"]["release_confirmed"] = True
        card.pop("recovery_keep", None)
        return kind, decision.state
    if kind != "idle":
        return kind, "releasing"
    decision = transition(card, "idle_stop", policy=kind, now=now)
    if not decision.allowed:
        return None
    if card.get("state") == "warm_idle":
        card["stop_delivered"] = False
    return kind, decision.state


def _enter_releasing_in_tx(
    pid: str,
    owner: str,
    sname: str,
    card: dict[str, Any],
    grab: dict[str, Any],
    now: float,
    *,
    reason: str,
    events: list[dict[str, Any]],
    release_base: Mapping[str, Any] | None = None,
    manual: bool = False,
    idle_s: int | None = None,
    recovery_generation: int | None = None,
) -> str | None:
    """将托管/已收编热卡原子置为 releasing 并在同事务登记唯一 stop 指令（记录供给侧同源 release_prov_base 并作废旧 stop_op_id，P0-Q03/P1-05/P1-2）。"""
    if card.get("shared_slot") or not is_pool_owned_session(sname, grab, pool_id=pid):
        return None
    result = _release_decision(card, grab, now, manual, idle_s, recovery_generation)
    if not result:
        return None
    kind, next_state = result
    retry = card.get("state") == "releasing"
    prev_stop_op = str(card.get("stop_op_id") or "").strip() or None
    if not retry:
        for key in STOP_RETRY_FIELDS:
            card.pop(key, None)
    elif prev_stop_op and prev_stop_op not in grab["processed_ops"]:
        # 已有失败回执的操作在回执处计数。无回执的操作只在被替换时计一次。
        card["stop_fail_count"] = int(card.get("stop_fail_count") or 0) + 1
        card["stop_timeout_count"] = int(card.get("stop_timeout_count") or 0) + 1
        card["last_stop_error"] = "停卡回执超时"
    stop_op = f"stop-{secrets.token_hex(6)}"
    rel_ts = round(float(now), 6)
    eff_rel_base = _merge_provider_baseline(
        card.get("release_prov_base"),
        release_base if release_base is not None else _provider_sample_baseline(pid, grab),
    )
    card["state"] = next_state
    card["release_reason"] = reason
    card["release_kind"] = kind
    if not card.get("releasing_since"):
        card["releasing_since"] = rel_ts
    card["releasing_at"] = rel_ts
    if _has_provider_baseline(eff_rel_base):
        card["release_prov_base"] = eff_rel_base
    card["stop_op_id"] = stop_op
    card["stop_fail_count"] = int(card.get("stop_fail_count") or 0)
    card["next_stop_retry_at"] = round(now + 60.0, 3)
    card.pop("pending_job", None)
    card.pop("launch_deadline", None)
    launch_op = card.pop("launch_op_id", None)
    if launch_op:
        _queue_cancel_in_tx(grab, launch_op)
    card.pop("process_started", None)
    grab["control_gen"] = int(grab.get("control_gen") or 0) + 1
    _queue_outbox_in_tx(
        grab,
        "stop",
        {
            "pool_id": pid,
            "session_name": sname,
            "host_id": card.get("host_id"),
            "instance_id": card.get("instance_id"),
            "reason": reason,
            "release_kind": card.get("release_kind", "automatic"),
            "managed": is_managed_session_name(sname, owner=owner),
            "origin_op_id": card.get("origin_op_id"),
            "endpoint": card.get("endpoint"),
            **project_vm_identity(card),
            "orphan": bool(card.get("orphan")),
            "guard_version": card.get("guard_version"),
            "adopted": bool(card.get("adopted")), "attach_by": card.get("attach_by", "name"),
        },
        stop_op,
        now,
        cancel_op_id=prev_stop_op,
    )
    if not retry:
        events.append(dict(kind="grab", host=str(card.get("host_id") or pid), who=owner,
                           msg=f"Colab 池 {pid} 对托管会话 {sname} 发起停卡：{reason}"))
    return stop_op
