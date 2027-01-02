"""项目与看板只读投影、权限裁剪、等待快照与历史趋势。"""
from __future__ import annotations

import copy
import re
import sqlite3
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Dict, List, Sequence, Tuple

from .. import projects as PJ
from .. import store as DB
from .. import util
from ..config import project_pauses
from ..state import snapshot, file_sig, read_rows_since, state_dir
from ..worker import pure as WP

from . import budgets, ownership, personal, quota, contributions, dispatch_queue, pool_cache, sharing, recovery
from .attempts import PoolCapacityFull, available_pool_capacity, _occupied_pool_slots_in_conn, _prefetch_board_deps_for_pool, _queue_plan_in_conn, active_pool_hosts_map
from .grab_history import split_history, ended
from .grab_policy import NOTES as WAIT_NOTES, HARD_REASONS, _try_count, account_blocked, attention_title, backoff_stage, trip_kind
from .grab import (
    _web_guide, _visible_next_check, _waiting_intents, _manual_target, existing_adoption, need_free_attempt,
    need_grab_control, need_try_provider, need_try_now, need_warm_release, need_sync,
)
from .schedule import card_deadline, draining, packing_histories, packing_history, _forecast_slots, _ordered_intents, _running_end
from .billing import (
    _shared_seconds, _slot_vram, _vm_segments, _eval_running_cu_budget, _live_budget_rates, _merge_spans, _obs_rates_from_ep_map, _overlap_s,
    _pool_balance_cu_in_conn, _reserved_cu_in_conn, _reserve_cu_check_in_conn, _pool_observed_cu_rates_in_conn, _resolve_running_cu_rate,
)
from .provider import launch_holds
from .guard import result_release_decision, release_permit, guard_view, isolation_ready, provider_health, RESCUE_KEYS
from .ownership import is_colab_pool_id
from .model import (
    GRAB_TERMINAL, effective_idle_release_s, _new_host_id_for_session, _refresh_unsubmitted_task_targets,
    COLAB_ACCEL_SPECS, POOL_CU_LIMITS, _is_cpu_only_hints, _ACCEL_CANON,
    slot_items, card_slots, slot_resources, ColabPoolError, USER_ID_RE, WARM_CARD_ACTIVE_STATES, _actor_name, _find_legacy_file, _json_loads_dict,
    _pending_submission, _concurrency_summary, _card_attempt_id, _card_attempts, _card_submitter, _mapping_or_empty, _norm_colab_grab, _pool_effective_targets, _pool_requires_drive_sync_from_ps,
    _provider_row, canonical_pool_id, colab_pool_id, colab_pool_owner, is_colab_pool_entry,
    CREATE_CONFLICTS, manual_endpoint_short, valid_endpoint, web_replacement_task,
    manual_sessions, session_key, unnamed_session_count, grab_attention_reason, is_quiet_reconciling_task, lease_work_dir, normalize_colab_grab_settings, normalize_colab_targets, task_targets, target_allowed,
)
from .pools import (
    launch_diagnostics, project_launch_card,
    _POOL_SELECT, _is_member_in_conn, ensure_migrated, is_owner, _list_pools_for_user, need_card_release, need_pool_member, need_pool_owner, need_pool_read, pool_host_summary,
    get_pool, user_pool_ids, _pool_usage_fields,
)
from . import reservations as R
from .queue import reservation_fields, _action, _queue_denial, waiting_actions, checked_kill_target, matches_stop_target, need_slot_stop, _check_queue_cycle, _load_queue_rows_in_conn

if TYPE_CHECKING:
    from ..config import Actor


def _match_group(name: str, groups: list[dict[str, Any]], auto_groups: bool) -> str | None:
    """复用 collect._group_of 唯一分组实现（P2-09：确保自动分组如 x1_hi -> x1_ 完全一致）。"""
    from .. import collect as CL
    return CL._group_of(name, groups, auto_groups)


def _build_pool_host_entry(pool_id: str, label: str, t: float) -> dict[str, Any]:
    """构造虚拟 Colab 池主机快照条目（明确带 colab_pool + ephemeral + pool 标记，与 caps.py 等价，P2-03）。"""
    return {
        "id": pool_id,
        "label": label or pool_id,
        "pool": True,
        "ephemeral": True,
        "colab_pool": pool_id,
        "type": "colab_pool",
        "ok": True,
        "error": None,
        "stale": False,
        "last_ok": t,
        "returned": None,
        "gpus": [],
        "mounts": [],
        "checks": [],
    }


def strip_materialized_lanes(
    snap: dict[str, Any],
    mat_targets: set[Any],
    *,
    eph_recs: Sequence[Mapping[str, Any]] = (),
    running_keys: set[str] | None = None,
) -> None:
    """按 (host_id, instance_id, job_name, attempt_id[, start_ts, end_ts]) 精确去除已物化到临时机的重复单任务（P1-6/R2 P2-3）：
    - 严禁仅凭 host_id + job_name 去重：若租约带有 instance_id，必须与目标临时实例的 instance_id 一致才去重；
    - 历史终态尝试按 attempt_id 或其唯一租约目录匹配；两者皆缺时须同实例、已处终态且时间窗吻合，绝不误删同实例更晚启动或仍在运行的同名普通任务；
    - 仅当非池车道内全部任务均被去重时才隐藏该车道，绝不误删同机其他任务或新复用实例。"""
    if not mat_targets:
        return
    inst_by_host: dict[str, str] = {}
    for r in eph_recs:
        if isinstance(r, Mapping) and r.get("host_id") and r.get("instance_id"):
            inst_by_host[str(r["host_id"])] = str(r["instance_id"])
    for h in snap.get("hosts") or ():
        if isinstance(h, Mapping) and h.get("id") and h.get("instance_id"):
            inst_by_host.setdefault(str(h["id"]), str(h["instance_id"]))

    lane_by_id = {
        str(ln["id"]): ln for ln in (snap.get("lanes") or ())
        if isinstance(ln, Mapping) and ln.get("id") and ln.get("type") != "colab_pool"
    }

    # Agent 探针只报清单和标记文件时没有 attempt_id、开始时间，租约目录仍唯一标识本次执行。
    by_job: dict[tuple[str, str], list[tuple]] = {}
    lease_roots = set()
    for target in mat_targets:
        hid, _, name, aid = target[:4]
        by_job.setdefault((hid, name), []).append(target)
        if aid:
            lease_roots.add((hid, lease_work_dir(aid)))

    def _is_mat_job(j: Mapping[str, Any]) -> bool:
        lid = str(j.get("lane") or "")
        ln = lane_by_id.get(lid)
        if ln is None:
            return False
        jh = str(j.get("host") or ln.get("host") or "")
        jid = str(j.get("id") or "")
        jaid = str(j.get("attempt_id")) if j.get("attempt_id") else None
        jinst = str(j.get("instance_id") or ln.get("instance_id") or inst_by_host.get(jh) or "")
        for target in by_job.get((jh, jid), ()):
            if len(target) == 6:
                mh, minst, mj, maid, m_start, m_end = target
                is_hist = True
            else:
                mh, minst, mj, maid = target
                m_start = m_end = None
                is_hist = False
            if maid is not None and jaid is not None and maid != jaid:
                continue
            if minst is not None and jinst and minst != jinst:
                continue
            # 必须具备明确的 instance_id 或 attempt_id 正向匹配证据，严禁降级为仅凭 (host_id, job_name) 去重
            att_ok = bool(maid is not None and jaid is not None and maid == jaid)
            if att_ok or (maid and ln.get("root") == lease_work_dir(maid)):
                return True
            inst_ok = bool(minst is not None and jinst and minst == jinst)
            if not is_hist:
                if inst_ok and jaid is None:
                    return True
                if inst_ok and maid is None:
                    return True
                continue
            # 历史终态尝试且上报 job 缺 attempt_id：须同实例、job 已终态且时间窗命中，绝不去重 running 或更晚启动的同名普通任务
            if jaid is not None or not inst_ok or m_end is None:
                continue
            jst = str(j.get("status") or "")
            if jst in ("running", "queued", "stopping", ""):
                continue
            j_s0 = j.get("start_ts")
            if not isinstance(j_s0, (int, float)) or isinstance(j_s0, bool):
                continue
            tol_s = 60.0
            if m_start is not None and float(j_s0) < float(m_start) - tol_s:
                continue
            if float(j_s0) > float(m_end):
                continue
            j_s1 = j.get("end_ts")
            if isinstance(j_s1, (int, float)) and not isinstance(j_s1, bool) and float(j_s1) > float(m_end) + tol_s:
                continue
            return True
        return False

    lane_total: dict[str, int] = {}
    lane_dropped: dict[str, int] = {}
    kept_jobs: list[Mapping[str, Any]] = []
    dropped_keys: set[str] = set()
    for j in snap.get("jobs") or ():
        lid = str(j.get("lane") or "") if isinstance(j, Mapping) else ""
        if lid in lane_by_id:
            lane_total[lid] = lane_total.get(lid, 0) + 1
            if _is_mat_job(j):
                lane_dropped[lid] = lane_dropped.get(lid, 0) + 1
                dropped_keys.add(f"{lid}/{j.get('id')}")
                continue
        kept_jobs.append(j)
    drop_lids = {
        lid for lid, tot in lane_total.items()
        if tot > 0 and lane_dropped.get(lid, 0) == tot
    }
    drop_lids.update(lid for lid, ln in lane_by_id.items() if lid not in lane_total
                     and (ln.get("host"), ln.get("root")) in lease_roots)
    if dropped_keys or drop_lids:
        snap["jobs"] = kept_jobs
        if "alerts" in snap:
            snap["alerts"] = [a for a in snap["alerts"]
                              if f"{a.get('lane')}/{a.get('job')}" not in dropped_keys]
        kept_lanes = [ln for ln in (snap.get("lanes") or ()) if str(ln.get("id") or "") not in drop_lids]
        snap["lanes"] = kept_lanes
        if "attempts" in snap:
            snap["attempts"] = [a for a in snap["attempts"] if a.get("lane") not in drop_lids and not _is_mat_job({
                "lane": a.get("lane"), "id": a.get("name"), "host": a.get("host"), "attempt_id": a.get("attempt_id"),
                "status": "failed", "start_ts": a.get("t0"), "end_ts": a.get("t1"),
            })]
        # 混合车道仅裁剪掉部分物化任务时，复用 collect.summarize_lane_jobs 唯一实现同步重算保留车道的聚合计数
        partial_lids = {lid for lid, cnt in lane_dropped.items() if cnt > 0 and lid not in drop_lids}
        if partial_lids:
            from .. import collect as CL
            jobs_by_lane: dict[str, list[Mapping[str, Any]]] = {}
            for j in kept_jobs:
                jlid = str(j.get("lane") or "") if isinstance(j, Mapping) else ""
                if jlid in partial_lids:
                    jobs_by_lane.setdefault(jlid, []).append(j)
            for ln in kept_lanes:
                if isinstance(ln, dict) and str(ln.get("id") or "") in partial_lids:
                    CL.summarize_lane_jobs(ln, jobs_by_lane.get(str(ln["id"]), ()))
        if running_keys is not None:
            running_keys.difference_update(
                {k for k in running_keys if k in dropped_keys or k.split("/", 1)[0] in drop_lids}
            )


def _project_consumers_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    t: float,
    eph_recs: Sequence[Mapping[str, Any]],
    allowed: set[str],
) -> tuple[dict[str, list[str]], set[Any], dict[str, Mapping[str, Any]]]:
    """按实例和尝试身份关联物化任务，排除已换实例的旧租约。"""
    active_leases = conn.execute(
        "SELECT l.pool_id, l.host_id, COALESCE(a.job_id,l.job_id), COALESCE(a.attempt_id,l.attempt_id), l.instance_id, a.job_name "
        "FROM colab_leases l LEFT JOIN colab_attempts a ON l.host_id=a.host_id AND l.pool_id=a.pool_id "
        "AND (a.attempt_id=l.attempt_id OR (a.instance_id IS l.instance_id AND a.status IN ('running', 'stopping'))) "
        "WHERE COALESCE(a.project,l.project) = ? AND (l.state = 'releasing' OR (l.state = 'active' AND (l.expires_at IS NULL OR l.expires_at > ?)))",
        (pid, t),
    ).fetchall()
    # 活跃消费者严格仅取 active/releasing 租约；物化去重目标独立查询 colab_attempts（含租约已释放的终态尝试及时间窗）
    attempt_rows = conn.execute(
        "SELECT pool_id, host_id, instance_id, job_name, attempt_id, status, start_ts, end_ts "
        "FROM colab_attempts "
        "WHERE project = ? AND host_id IS NOT NULL AND host_id != '' AND job_name != ''",
        (pid,),
    ).fetchall()

    eph_by_hid = {str(r.get("host_id")): r for r in eph_recs if isinstance(r, Mapping) and r.get("host_id")}
    consumers_by_pool: dict[str, list[str]] = {}
    materialized_targets: set[Any] = set()
    active_lease_att_by_triple: dict[tuple[str, str | None, str], str | None] = {}

    for lpid, lhid, ljid, laid, linst, ajname in active_leases:
        lp = str(lpid)
        lh = str(lhid)
        if lp not in allowed:
            continue
        linst_s = str(linst) if linst else None
        er_cur = eph_by_hid.get(lh)
        cur_iid = str(er_cur.get("instance_id") or "") if er_cur is not None else ""
        # 若同名 host_id 已被新 instance_id 复用，旧租约不得认领新实例为消费者或去重目标
        if linst_s and cur_iid and linst_s != cur_iid:
            continue
        consumers_by_pool.setdefault(lp, [])
        if lh not in consumers_by_pool[lp]:
            consumers_by_pool[lp].append(lh)
        # 仅当租约绑定了具体任务与尝试（非空转租约），才将其登记为精准物化去重目标
        if ljid is not None and ajname:
            att_s = str(laid) if laid else None
            materialized_targets.add((lh, linst_s, str(ajname), att_s))
            active_lease_att_by_triple[(lh, linst_s, str(ajname))] = att_s

    for apid, ahid, ainst, ajname, aaid, astatus, astart, aend in attempt_rows:
        ap = str(apid)
        ah = str(ahid)
        if ap not in allowed:
            continue
        ainst_s = str(ainst) if ainst else None
        er_cur = eph_by_hid.get(ah)
        cur_iid = str(er_cur.get("instance_id") or "") if er_cur is not None else ""
        # 若同名 host_id 已被新 instance_id 复用，历史尝试不得认领新实例为去重目标（P1-6/R2 P2-3）
        if ainst_s and cur_iid and ainst_s != cur_iid:
            continue
        att_s = str(aaid) if aaid else None
        if str(astatus or "") in ("running", "stopping"):
            materialized_targets.add((ah, ainst_s, str(ajname), att_s))
            active_lease_att_by_triple.setdefault((ah, ainst_s, str(ajname)), att_s)
        else:
            st_f = float(astart) if isinstance(astart, (int, float)) else None
            en_f = float(aend) if isinstance(aend, (int, float)) else None
            materialized_targets.add((ah, ainst_s, str(ajname), att_s, st_f, en_f))

    for r in eph_recs:
        rp = r.get("colab_pool")
        rh = str(r.get("host_id") or "")
        if isinstance(rp, str) and rp and rh and is_colab_pool_id(rp):
            canon_rp = canonical_pool_id(rp)
            if canon_rp in allowed:
                if r.get("state") == "online":
                    consumers_by_pool.setdefault(canon_rp, [])
                    if rh not in consumers_by_pool[canon_rp]:
                        consumers_by_pool[canon_rp].append(rh)
                # 仅针对活跃租约/活跃尝试补齐实例物化标记，严禁残留 materialized_job 为非活跃历史尝试生成 attempt_id=None 通配目标
                mj = r.get("materialized_job")
                r_inst = str(r.get("instance_id")) if r.get("instance_id") else None
                if isinstance(mj, str) and mj:
                    if (rh, r_inst, mj) in active_lease_att_by_triple:
                        act_att = active_lease_att_by_triple[(rh, r_inst, mj)]
                        materialized_targets.add((rh, r_inst, mj, str(r.get("attempt_id")) if r.get("attempt_id") else act_att))
                    elif (rh, None, mj) in active_lease_att_by_triple:
                        act_att = active_lease_att_by_triple[(rh, None, mj)]
                        materialized_targets.add((rh, r_inst, mj, str(r.get("attempt_id")) if r.get("attempt_id") else act_att))
    return consumers_by_pool, materialized_targets, eph_by_hid


def _lane_wait(counts, paused, cycle, online):
    if counts["running"] or not counts["unfinished"]:
        return None, cycle
    if paused:
        return paused, None
    return None, cycle or (None if online else "暂无在线 Colab VM，等待分配")


def project_lanes_and_jobs(
    pid: str,
    *,
    owner: str | None,
    groups: list[dict[str, Any]],
    auto_groups: bool,
    eph_recs: Sequence[Mapping[str, Any]],
    t: float,
    allowed_pools: set[str] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], set[Any]]:
    """为项目快照构造 Colab 池统一只读投影（#1169）：
    - 严格权限收口：优先使用调用者实时 `allowed_pools`；未指定时仅投影项目主人当前所属池（无主项目不展开任何私人池，防管理员间串池，P1-03）；
    - 返回 `(pool_hosts, lanes, jobs, materialized_targets)`：
      `materialized_targets` 为精确匹配的 `(host_id, instance_id, job_name, attempt_id)` 集合，仅去除同实例物化单任务而不误删同机其他车道、空转租约或复用新实例（P1-6/P2-02）。"""
    ensure_migrated()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return [], [], [], set()
        qrows = conn.execute(
            "SELECT q.queue_id, q.pool_id, q.jobs_name, q.root, q.par, p.label "
            "FROM colab_queues q JOIN colab_pools p ON q.pool_id = p.pool_id "
            "WHERE q.project = ? ORDER BY q.pool_id ASC, q.queue_id ASC",
            (pid,),
        ).fetchall()
        if not qrows:
            return [], [], [], set()

        if allowed_pools is not None:
            allowed = set(allowed_pools)
        elif owner:
            allowed = user_pool_ids(owner)
        else:
            # 无主项目预生成快照不写入任何私人 Colab 池，读取时由当前查看者按自身成员集合实时叠加
            allowed = set()

        consumers_by_pool, materialized_targets, eph_by_hid = _project_consumers_in_conn(conn, pid, t, eph_recs, allowed)

        pool_hosts_map: dict[str, dict[str, Any]] = {}
        lanes: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []

        pauses = project_pauses(t)
        for qid, pool_id, jname, qroot, par, plabel in qrows:
            p_str = str(pool_id)
            if p_str not in allowed:
                continue
            if p_str not in pool_hosts_map:
                pool_hosts_map[p_str] = _build_pool_host_entry(p_str, str(plabel or p_str), t)
            jrows = _load_queue_rows_in_conn(conn, int(qid))
            lid = f"{p_str}:{jname}"
            lane_jobs, counts = _project_lane_jobs(
                pid, lid, jrows, groups=groups, auto_groups=auto_groups, eph_by_hid=eph_by_hid, t=t,
            )
            cyc_err = _check_queue_cycle(pid, int(par), [(r["name"], r["line"], r["status"]) for r in jrows])
            paused, waiting = _lane_wait(counts, pauses.reason(p_str, pid), cyc_err, consumers_by_pool.get(p_str))
            lanes.append({
                "id": lid,
                "label": str(jname),
                "host": p_str,
                "type": "colab_pool",
                "root": str(qroot),
                "queue": str(jname),
                "pool": True,
                "shared": p_str,
                "managed": True,
                "alive": counts["running"] > 0,
                "missing": False,
                "stale": False,
                "started": bool(jrows),
                "paused": paused,
                "waiting": waiting,
                "dep": "cycle" if cyc_err else None,
                "par": int(par),
                "running_n": counts["running"],
                "bad": {},
                "cycles": [],
                "holding": False,
                "has_hold": any(j["hold"] and j["status"] in ("running", "queued") for j in lane_jobs),
                "prep": False,
                "overrun": False,
                "consumers": list(consumers_by_pool.get(p_str) or []),
                "total": len(lane_jobs),
                "done": counts["done"],
                "failed": counts["failed"],
                "unfinished": counts["unfinished"],
                "no_gpu": counts["no_gpu"],
                "eta_ts": None,
            })
            jobs.extend(lane_jobs)

        return list(pool_hosts_map.values()), lanes, jobs, materialized_targets


def _project_lane_jobs(
    pid: str,
    lid: str,
    jrows: list[dict[str, Any]],
    *,
    groups: list[dict[str, Any]],
    auto_groups: bool,
    eph_by_hid: dict[str, Mapping[str, Any]],
    t: float,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    lane_jobs: list[dict[str, Any]] = []
    counts = {"running": 0, "done": 0, "failed": 0, "unfinished": 0, "no_gpu": 0}
    for jr in jrows:
        raw_st = jr["status"]
        killed_rc = None
        verify_flag = False
        stopping_flag = False
        if raw_st == "killed":
            st_proj = "failed"
            killed_rc = jr["rc"] if jr["rc"] is not None else 143
        elif raw_st == "stopping":
            st_proj = "running"
            stopping_flag = True
        elif raw_st == "verify":
            st_proj = "queued"
            verify_flag = True
        else:
            st_proj = raw_st

        if st_proj == "running":
            counts["running"] += 1
            counts["unfinished"] += 1
        elif st_proj == "queued":
            counts["unfinished"] += 1
        elif st_proj == "done":
            counts["done"] += 1
        elif st_proj == "failed":
            counts["failed"] += 1

        hints = jr.get("hints") or {}
        is_h = WP.is_hold(jr["name"])
        ng = jr.get("gpu_n")
        if st_proj in ("running", "queued") and (is_h or ng == 0):
            counts["no_gpu"] += 1

        live_j = None
        if jr["host"] and jr["host"] in eph_by_hid and st_proj == "running":
            er = eph_by_hid[jr["host"]]
            er_inst = str(er.get("instance_id") or "")
            jr_inst = str(jr.get("instance_id") or "")
            if not (er_inst and jr_inst and er_inst != jr_inst):
                for ej in er.get("jobs") or []:
                    if isinstance(ej, Mapping) and ej.get("id") == jr["name"]:
                        # 若两边都有 attempt_id，须一致才合并实时进度
                        ej_aid = ej.get("attempt_id")
                        if ej_aid and jr["attempt_id"] and str(ej_aid) != str(jr["attempt_id"]):
                            continue
                        live_j = ej
                        break

        start_ts = jr["start_ts"]
        end_ts = jr["end_ts"]
        est_min = jr["est_min"]
        actual_min = round((end_ts - start_ts) / 60.0, 2) if (start_ts is not None and end_ts is not None and end_ts >= start_ts) else None
        elapsed_min = round(max(0.0, t - start_ts) / 60.0, 2) if (st_proj == "running" and start_ts is not None) else None
        eta_ts = None
        rem_min = None
        if st_proj == "running" and start_ts is not None and est_min is not None and est_min > 0:
            eta_ts, _ = _running_end(t, start_ts, est_min, (live_j or {}).get("eta_ts"), None)
            rem_min = round(max(0.0, eta_ts - t) / 60.0, 2)

        deps_list: list[list[Any]] = []
        for dp, dn, any_ok in WP.dep_keys(hints, pid):
            deps_list.append([dp, dn, "any"] if any_ok else [dp, dn])

        j_obj: dict[str, Any] = {
            "id": jr["name"], "job_id": jr["job_id"],
            "lane": lid,
            "group": _match_group(jr["name"], groups, auto_groups),
            "status": st_proj,
            "stopping": stopping_flag,
            "host": jr["host"],
            "hold": is_h,
            "killed": killed_rc,
            "suspended": False,
            "verify": verify_flag,
            "frozen": False,
            "submitted_by": jr["submitted_by"],
            "est_min": est_min,
            "start_ts": start_ts,
            "end_ts": end_ts,
            "actual_min": actual_min,
            "elapsed_min": elapsed_min,
            "remaining_min": rem_min,
            "eta_ts": eta_ts,
            "progress": list(live_j["progress"]) if (live_j and live_j.get("progress")) else None,
            "last_line": (live_j.get("last_line") if live_j else None) or jr["last_line"],
            "log_mtime": (live_j.get("log_mtime") if live_j else None) or jr["log_mtime"],
            "artifact_dir": (live_j.get("artifact_dir") if live_j else None) or jr["artifact_dir"],
            "deps": deps_list or None,
        }
        if jr["attempt_id"]:
            j_obj["attempt_id"] = jr["attempt_id"]
            if jr.get("instance_id"):
                j_obj["instance_id"] = jr["instance_id"]
        if ng is not None:
            j_obj["gpu_n"] = int(ng)
        lane_jobs.append(j_obj)
    return lane_jobs, counts


def _filter_pool_entries(allowed: set[str], snap: dict[str, Any], out: dict[str, Any], hidden_hids: set[str]) -> tuple[set[str], set[str]]:
    # 1. 过滤 hosts（含虚拟池主机及绑定了未授权池的物理临时主机；复用唯一 target_allowed）
    from .. import caps as CP
    kept_hosts: list[dict[str, Any]] = []
    for h in snap.get("hosts") or ():
        if not isinstance(h, Mapping):
            continue
        hid = str(h.get("id") or "")
        cp = h.get("colab_pool")
        if (
            hid in hidden_hids or not target_allowed(hid, allowed)
            or (isinstance(cp, str) and cp and not target_allowed(cp, allowed))
            or (not cp and CP.caps_of_entry(h).tenancy == "colab_pool")
        ):
            hidden_hids.add(hid)
            continue
        entry = dict(h)
        if not target_allowed(entry.get("personal_pool"), allowed):
            entry.pop("personal_pool", None)
        kept_hosts.append(entry)
    out["hosts"] = kept_hosts
    if hidden_hids:
        for key in ("history", "quiet"):
            if isinstance(snap.get(key), list):
                out[key] = [row for row in snap[key] if row.get("host") not in hidden_hids]
        for key in ("util_hourly", "cpu_hourly"):
            if isinstance(snap.get(key), dict):
                out[key] = {h: rows for h, rows in snap[key].items() if h not in hidden_hids}

    # 2. 过滤 lanes & jobs
    kept_lanes: list[dict[str, Any]] = []
    hidden_lids: set[str] = set()
    for ln in snap.get("lanes") or ():
        if not isinstance(ln, Mapping):
            continue
        lh = str(ln.get("host") or "")
        sh = ln.get("shared")
        if lh in hidden_hids or not target_allowed(lh, allowed) or (isinstance(sh, str) and is_colab_pool_entry(sh) and not target_allowed(sh, allowed)):
            hidden_lids.add(str(ln.get("id") or ""))
            continue
        lane = dict(ln)
        if isinstance(ln.get("consumers"), list):
            lane["consumers"] = [h for h in ln["consumers"] if h not in hidden_hids and target_allowed(h, allowed)]
        kept_lanes.append(lane)
    out["lanes"] = kept_lanes

    kept_jobs: list[dict[str, Any]] = []
    for j in snap.get("jobs") or ():
        if not isinstance(j, Mapping):
            continue
        jl = str(j.get("lane") or "")
        jh = str(j.get("host") or "")
        if jl in hidden_lids or jh in hidden_hids or not target_allowed(jh, allowed) or not target_allowed(jl, allowed):
            continue
        kept_jobs.append(dict(j))
    out["jobs"] = kept_jobs
    if "attempts" in snap:
        out["attempts"] = [a for a in snap["attempts"] if a.get("lane") not in hidden_lids and a.get("host") not in hidden_hids]
    return hidden_hids, hidden_lids


def _clip_project_ends(snap, out, hidden_lids):
    """裁掉未完工作后，即使剩余行数恰好等于旧总数，也不能恢复原版估时。空池不影响覆盖。"""
    def active(rows):
        return sum(j.get("status") in ("queued", "running") for j in rows)

    jobs = snap.get("jobs") or ()
    hidden = any(ln.get("id") in hidden_lids and ln.get("unfinished") for ln in snap.get("lanes") or ())
    if hidden or (len(jobs) != len(out["jobs"]) and active(jobs) != active(out["jobs"])):
        if out.get("_project_ends"):
            out["_project_ends"] = dict.fromkeys(out["_project_ends"], (None, None))
        return True
    return False


def _restore_visible_pools(
    out: dict[str, Any],
    proj_id: object,
    allowed: set[str],
    snap: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    kept_hosts, kept_lanes, kept_jobs = out["hosts"], out["lanes"], out["jobs"]
    # 3. 无主项目或多成员项目：补建预生成快照中缺失的当前查看者有权 Colab 池车道与任务
    added_pool_data = False
    loaded_pcfg: dict[str, Any] | None = None
    if isinstance(proj_id, str) and proj_id and allowed:
        present_pools = {
            canonical_pool_id(ln.get("host"))
            for ln in kept_lanes
            if ln.get("type") == "colab_pool" and is_colab_pool_id(ln.get("host"))
        }
        # 已归档快照可能同时带有池车道和临时车道。优先按快照本身的执行身份归并，
        # 即使热卡已清理、同名主机被复用或当前队列已重跑也不依赖在线记录。
        if present_pools and any(ln.get("type") != "colab_pool" for ln in kept_lanes):
            logical = {ln["id"] for ln in kept_lanes if ln.get("type") == "colab_pool"}
            instances = {h["id"]: h["instance_id"] for h in kept_hosts
                         if h.get("id") and h.get("instance_id") and h.get("colab_pool") in present_pools}
            targets = set()
            for job in kept_jobs:
                if job.get("lane") in logical and job.get("host") and job.get("attempt_id"):
                    key = (job["host"], job.get("instance_id") or instances.get(job["host"]), job["id"], job["attempt_id"])
                    targets.add(key + (job.get("start_ts"), job["end_ts"]) if job.get("end_ts") else key)
            strip_materialized_lanes(out, targets)
            added_pool_data = len(out["jobs"]) != len(kept_jobs) or len(out["lanes"]) != len(kept_lanes)
            kept_lanes, kept_jobs = out["lanes"], out["jobs"]
        missing_pools: set[str] = set()
        with DB.colab_read_conn() as conn:
            if conn is not None:
                q_pids = conn.execute(
                    "SELECT DISTINCT pool_id FROM colab_queues WHERE project = ?",
                    (proj_id,),
                ).fetchall()
                for (qp,) in q_pids:
                    qs = str(qp)
                    if qs in allowed and qs not in present_pools:
                        missing_pools.add(qs)
        if missing_pools:
            snap_ts = float(snap.get("generated") or snap.get("ts") or util.now())
            groups: list[dict[str, Any]] = []
            auto_groups = False
            try:
                loaded_pcfg = PJ.load_cfg(proj_id)
                groups = list(loaded_pcfg.get("groups") or [])
                auto_groups = bool(loaded_pcfg.get("auto_groups"))
            except Exception:  # noqa: BLE001 — 合成快照测试可能未落盘项目配置
                pass
            from .. import ephemeral as EP
            eph_recs = [r for r in EP._load_all_cached() if r.get("project") == proj_id]
            p_hosts, p_lanes, p_jobs, p_mat = project_lanes_and_jobs(
                proj_id,
                owner=None,
                groups=groups,
                auto_groups=auto_groups,
                eph_recs=eph_recs,
                t=snap_ts,
                allowed_pools=missing_pools,
            )
            if p_mat:
                strip_materialized_lanes(out, p_mat, eph_recs=eph_recs)
                kept_lanes = out["lanes"]
                kept_jobs = out["jobs"]
            if p_lanes or p_hosts:
                added_pool_data = True
                exist_hids = {str(h.get("id") or "") for h in kept_hosts}
                for ph in p_hosts:
                    if ph["id"] not in exist_hids:
                        kept_hosts.append(ph)
                        exist_hids.add(ph["id"])
                exist_lids = {str(ln.get("id") or "") for ln in kept_lanes}
                for pl in p_lanes:
                    if pl["id"] not in exist_lids:
                        kept_lanes.append(pl)
                        exist_lids.add(pl["id"])
                kept_jobs.extend(p_jobs)
                out["hosts"] = kept_hosts
                out["lanes"] = kept_lanes
                out["jobs"] = kept_jobs
    return added_pool_data, loaded_pcfg


def _filter_budget_for_viewer(
    viewer: Actor | str,
    allowed: set[str],
    snap: dict[str, Any],
    out: dict[str, Any],
    added_pool_data: bool,
    proj_id: object,
) -> None:
    # 6. 过滤与脱敏 colab_budget（按查看者执行池主/普通成员共享字段白名单，绝不向非池主泄露 subscription/drive 等个人明细）
    _SHARED_BUDGET_KEYS = (
        "user", "pool_id", "balance", "effective_expire_at", "run_end", "queued_n", "queued_cu",
        "queued_unknown", "short", "low",
    )

    def _sanitize_budget_pool(entry: Mapping[str, Any]) -> dict[str, Any]:
        ep = entry.get("pool_id")
        if not ep and isinstance(entry.get("user"), str) and USER_ID_RE.fullmatch(entry["user"]):
            ep = colab_pool_id(entry["user"])
        if ep and is_colab_pool_id(ep) and is_owner(ep, viewer):
            return dict(entry)
        # 过期速率及按它推算的续航只留给池主核对。
        keys = _SHARED_BUDGET_KEYS if entry.get("sync_stale") else (*_SHARED_BUDGET_KEYS, "rate", "updated", "until")
        return {k: entry[k] for k in keys if k in entry}

    def _sanitize_budget(raw_cb: Mapping[str, Any] | None) -> dict[str, Any] | None:
        if not isinstance(raw_cb, Mapping):
            return None
        cb_pools = raw_cb.get("pools")
        if isinstance(cb_pools, list):
            vis_pools = [
                _sanitize_budget_pool(p) for p in cb_pools
                if isinstance(p, Mapping) and target_allowed(p.get("pool_id"), allowed)
            ]
            return personal.summarize_colab_budget_pools(vis_pools)
        if raw_cb.get("pool_id") and not target_allowed(raw_cb.get("pool_id"), allowed):
            return None
        return _sanitize_budget_pool(raw_cb)

    cb = snap.get("colab_budget")
    if isinstance(cb, Mapping):
        out["colab_budget"] = _sanitize_budget(cb)
    elif added_pool_data and isinstance(proj_id, str) and proj_id:
        snap_ts = float(snap.get("generated") or snap.get("ts") or util.now())
        out["colab_budget"] = _sanitize_budget(budgets.colab_budget(proj_id, out, snap_ts))


def _filter_pool_alerts_and_events(
    snap: dict[str, Any],
    allowed: set[str],
    hidden_hids: set[str],
    hidden_lids: set[str],
    out: dict[str, Any],
) -> None:
    # 7. 过滤与未授权池相关的告警与事件（P1-9：普通 wait 与页面均立即收敛）
    if isinstance(snap.get("alerts"), list):
        def _alert_allowed(al: object) -> bool:
            if not isinstance(al, Mapping):
                return True
            ah = str(al.get("host") or "")
            alane = str(al.get("lane") or "")
            apool = str(al.get("pool_id") or "")
            if ah and (ah in hidden_hids or not target_allowed(ah, allowed)):
                return False
            if alane and (alane in hidden_lids or not target_allowed(alane, allowed)):
                return False
            if apool and not target_allowed(apool, allowed):
                return False
            akey = str(al.get("key") or "")
            if akey:
                for pref in ("colab_budget:", "ephemeral_unmonitored:"):
                    if akey.startswith(pref):
                        rest = akey[len(pref):].split(":", 1)[0].strip()
                        if rest and USER_ID_RE.fullmatch(rest) and colab_pool_id(rest) not in allowed:
                            return False
                m_cp = re.search(r"(?:^|:)(colab:[A-Za-z0-9][A-Za-z0-9._-]{0,31})(?:$|:)", akey, re.I)
                if m_cp and canonical_pool_id(m_cp.group(1)) not in allowed:
                    return False
                parts = akey.split(":")
                if len(parts) >= 2 and parts[1] in hidden_hids:
                    return False
                if any(hl and hl in akey for hl in hidden_lids):
                    return False
            return True

        out["alerts"] = [al for al in out["alerts"] if _alert_allowed(al)]

    if isinstance(snap.get("events"), list):
        out["events"] = [
            ev for ev in snap["events"]
            if not isinstance(ev, Mapping) or (str(ev.get("host") or "") not in hidden_hids and target_allowed(ev.get("host"), allowed))
        ]


def filter_project_snapshot_for_viewer(snap: dict[str, Any], viewer: Actor | str | None) -> dict[str, Any]:
    """项目快照读取时统一成员视图过滤与按需重建（P1-03/P1-9）：
    - 按查看者当前实时成员集合裁剪未授权 colab:<owner> 主机、车道、任务、告警、stale、compute、事件与 colab_budget；
    - 管理员排障保留项目关联的池，交付链接仍单独核对提交者和绑定；
    - 无主项目（或多成员项目）预生成快照缺失当前查看者有权池时，从 SQLite 实时叠加其已授权 Colab 池车道与任务。"""
    from .. import collect as CL
    if not isinstance(snap, dict):
        return snap
    if viewer is None:
        return CL.without_project_ends(snap)
    from .. import users as U
    allowed = user_pool_ids(viewer)
    if U.full_view(viewer):
        with DB.colab_read_conn() as conn:
            if conn is not None:
                allowed.update(str(row[0]) for row in conn.execute("SELECT pool_id FROM colab_pools"))
        for key in ("hosts", "lanes", "jobs"):
            for row in snap.get(key) or ():
                for val in (row.get("host"), row.get("id"), row.get("colab_pool"), row.get("shared")):
                    if isinstance(val, str) and is_colab_pool_id(val):
                        allowed.add(canonical_pool_id(val))
    out = dict(snap)
    # 基础版本可能包含不可见的任务。页面在本地化和公告投影后再合成，其他读取方不透传。
    out.pop("content_rev", None)
    out.pop("revisions", None)

    proj_id = snap.get("id") or snap.get("project")
    hidden: set[str] = set()
    if isinstance(viewer, U.Ident) and not U.full_view(viewer):
        projects = {str(proj_id)} if proj_id and U.can_write_project(viewer, str(proj_id)) else set()
        hidden, _ = U._host_visibility(viewer, snap, projects, my_colab_pools=allowed)
    if isinstance(viewer, U.Ident):
        snap = U.project_joint_view(snap, viewer, hidden)
        out.update({k: snap[k] for k in ("quiet", "compute") if k in snap})
    hidden_hids, hidden_lids = _filter_pool_entries(allowed, snap, out, hidden)
    clipped = _clip_project_ends(snap, out, hidden_lids)
    added_pool_data, loaded_pcfg = _restore_visible_pools(out, proj_id, allowed, snap)
    kept_lanes, kept_jobs = out["lanes"], out["jobs"]
    # 4. 过滤 stale
    if isinstance(snap.get("stale"), list):
        out["stale"] = [s for s in snap["stale"] if str(s) not in hidden_hids and target_allowed(s, allowed)]

    # 5. 过滤 compute 中的未授权 colab:<owner>（并补齐重建的池）
    comp = snap.get("compute")
    if isinstance(comp, Mapping):
        c2 = dict(comp)
        if isinstance(c2.get("configured"), list):
            c2["configured"] = [x for x in c2["configured"] if str(x) not in hidden_hids and target_allowed(x, allowed)]
        if isinstance(c2.get("effective"), list):
            c2["effective"] = [x for x in c2["effective"] if str(x) not in hidden_hids and target_allowed(x, allowed)]
        if isinstance(c2.get("stale"), list):
            c2["stale"] = [x for x in c2["stale"] if str(x) not in hidden_hids and target_allowed(x, allowed)]
        if isinstance(c2.get("colab_pools"), list):
            c2["colab_pools"] = [x for x in c2["colab_pools"] if target_allowed(x, allowed)]
        if isinstance(c2.get("options"), list):
            c2["options"] = [o for o in c2["options"] if not isinstance(o, Mapping) or (o.get("id") not in hidden_hids and target_allowed(o.get("id"), allowed))]
        if added_pool_data:
            cur_cp = list(c2.get("colab_pools") or [])
            for ln in kept_lanes:
                lh = str(ln.get("host") or "")
                if ln.get("type") == "colab_pool" and lh and lh not in cur_cp:
                    cur_cp.append(lh)
            c2["colab_pools"] = cur_cp
        out["compute"] = c2

    _filter_budget_for_viewer(viewer, allowed, snap, out, added_pool_data, proj_id)

    _filter_pool_alerts_and_events(snap, allowed, hidden_hids, hidden_lids, out)
    if added_pool_data and proj_id:
        CL.add_pool_failures(out, str(proj_id))

    # 8. 若有池被隐藏或补建，重算 summary 及派生项目状态（groups、no_work_since、跑空告警、all_done_ts）
    if hidden_lids or hidden_hids or added_pool_data or len(kept_jobs) != len(snap.get("jobs") or ()):
        if isinstance(out.get("summary"), Mapping):
            sm = dict(out["summary"])
            sm["total"] = len(kept_jobs)
            sm["running"] = sum(1 for j in kept_jobs if j.get("status") == "running")
            sm["queued"] = sum(1 for j in kept_jobs if j.get("status") == "queued")
            sm["done"] = sum(1 for j in kept_jobs if j.get("status") == "done")
            sm["failed"] = sum(1 for j in kept_jobs if j.get("status") == "failed")
            out["summary"] = sm
        if loaded_pcfg is None and isinstance(proj_id, str) and proj_id:
            try:
                loaded_pcfg = PJ.load_cfg(proj_id)
            except Exception:  # noqa: BLE001 — 合成快照测试可能未落盘项目配置
                loaded_pcfg = None
        snap_ts = float(out.get("generated") or out.get("ts") or util.now())
        CL.recompute_view_derived_state(out, loaded_pcfg, snap_ts)

    from .drive_plan import attach
    out["jobs"] = [dict(j) for j in kept_jobs]
    attach(out["jobs"], proj_id, viewer)
    return CL.without_project_ends(U.project_forecast(out, viewer) if not clipped and isinstance(viewer, U.Ident) else out)


def waits_deps_overlay(
    proj_filter: set[str] | None,
    *,
    t: float,
    allowed_pools: set[str] | None = None,
) -> tuple[dict[tuple[str, str], dict[str, Any]], list[dict[str, Any]]]:
    """为 waits.board_deps_snapshot 提供 Colab 池原生队列的跨机依赖状态与车道拓扑（P1-17）：
    - 对齐 worker/deps.py 契约：`deps` 存依赖全集（after= + afterany=），`deps_any` 存软依赖子集；
    - 跨清单重名按确定性规则消歧（活跃优先，同级按 updated_at DESC, queue_id ASC）；
    - 标明 `from_colab_sqlite=True` 供调用方确保最新 SQLite 终态不被旧项目快照 pending 覆盖。"""
    ensure_migrated()
    jobs_out: dict[tuple[str, str], dict[str, Any]] = {}
    rank_by_key: dict[tuple[str, str], tuple[int, float, int]] = {}
    lanes_out: list[dict[str, Any]] = []
    with DB.colab_read_conn() as conn:
        if conn is None:
            return jobs_out, lanes_out
        if proj_filter is not None:
            if not proj_filter:
                return jobs_out, lanes_out
            qs = ",".join("?" for _ in proj_filter)
            qrows = conn.execute(
                f"SELECT queue_id, pool_id, project, jobs_name, par FROM colab_queues "
                f"WHERE project IN ({qs}) ORDER BY queue_id ASC",
                sorted(proj_filter),
            ).fetchall()
        else:
            qrows = conn.execute(
                "SELECT queue_id, pool_id, project, jobs_name, par FROM colab_queues ORDER BY queue_id ASC"
            ).fetchall()

        for qid, pool_id, project, jname, par in qrows:
            p_str = str(pool_id)
            if allowed_pools is not None and p_str not in allowed_pools:
                continue
            proj = str(project)
            jlist = _load_queue_rows_in_conn(conn, int(qid))
            todo_names: list[str] = []
            deps_map: dict[str, list[list[str]]] = {}
            deps_any_map: dict[str, list[list[str]]] = {}
            for jr in jlist:
                k = (proj, jr["name"])
                st = jr["status"]
                hid = jr["host"] or p_str
                home = ("colab_pool", p_str)
                upd_ts = float(jr["updated_at"] or 0.0)
                if st in ("queued", "running", "stopping", "verify"):
                    todo_names.append(jr["name"])
                    # 契约对齐 worker/deps.py：deps 含全部依赖，deps_any 仅含软依赖子集
                    d_all: list[list[str]] = []
                    d_any: list[list[str]] = []
                    for dp, dn, any_ok in WP.dep_keys(jr.get("hints") or {}, proj):
                        d_all.append([dp, dn])
                        if any_ok:
                            d_any.append([dp, dn])
                    if d_all:
                        deps_map[jr["name"]] = d_all
                    if d_any:
                        deps_any_map[jr["name"]] = d_any
                    eta_v = None
                    if st in ("running", "stopping") and jr["start_ts"] is not None and jr["est_min"]:
                        eta_v = float(jr["start_ts"]) + float(jr["est_min"]) * 60.0
                    dep: dict[str, Any] = {
                        "st": "pending", "host": hid, "home": home,
                        "t1": None, "eta": eta_v, "held": None, "st_t": None,
                        "from_snap": True, "from_colab_sqlite": True, "updated_at": upd_ts,
                    }
                    if jr["attempt_id"]:
                        dep["attempt_id"] = jr["attempt_id"]
                    cand_rank = (2 if st in ("running", "stopping") else 1, upd_ts, -int(qid))
                    if k not in rank_by_key or cand_rank > rank_by_key[k]:
                        rank_by_key[k] = cand_rank
                        jobs_out[k] = dep
                elif st in ("done", "failed", "killed"):
                    t_end = float(jr["end_ts"]) if jr["end_ts"] is not None else (upd_ts or t)
                    dep_t: dict[str, Any] = {
                        "st": "done" if st == "done" else "failed",
                        "host": hid, "home": home,
                        "t1": t_end, "eta": None, "held": None, "st_t": None,
                        "from_snap": True, "from_colab_sqlite": True, "updated_at": upd_ts,
                    }
                    if jr["attempt_id"]:
                        dep_t["attempt_id"] = jr["attempt_id"]
                    cand_rank = (0, t_end, -int(qid))
                    if k not in rank_by_key or cand_rank > rank_by_key[k]:
                        rank_by_key[k] = cand_rank
                        jobs_out[k] = dep_t
            if todo_names:
                lanes_out.append({
                    "project": proj,
                    "host": p_str,
                    "home": ("colab_pool", p_str),
                    "jobs": todo_names,
                    "deps": deps_map,
                    "deps_any": deps_any_map,
                    "par": int(par),
                    "held": None,
                    "queue": str(jname),
                })
    return jobs_out, lanes_out


def waits_project_snapshot_overlay(
    pid: str,
    *,
    viewer_pools: set[str] | None = None,
    attempt_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """为 waits.job_state / JobWatch 提供实时 SQLite Colab 池任务、车道与历史尝试终态（P1-04/P1-16）。
    返回 `(lanes, jobs, attempts_by_id)`，严格按 viewer_pools 过滤。"""
    ensure_migrated()
    with DB.colab_read_conn() as conn:
        if conn is None:
            return [], [], {}
        qrows = conn.execute(
            "SELECT queue_id, pool_id, jobs_name, root, par FROM colab_queues WHERE project = ? ORDER BY queue_id ASC",
            (pid,),
        ).fetchall()
        lanes: list[dict[str, Any]] = []
        jobs: list[dict[str, Any]] = []
        attempts_by_id: dict[str, dict[str, Any]] = {}
        for qid, pool_id, jname, qroot, par in qrows:
            p_str = str(pool_id)
            if viewer_pools is not None and p_str not in viewer_pools:
                continue
            lid = f"{p_str}:{jname}"
            jlist = _load_queue_rows_in_conn(conn, int(qid))
            cyc = _check_queue_cycle(pid, int(par), [(r["name"], r["line"], r["status"]) for r in jlist])
            lanes.append({
                "id": lid, "label": str(jname), "host": p_str, "type": "colab_pool",
                "root": str(qroot), "queue": str(jname), "par": int(par),
                "dep": "cycle" if cyc else None, "waiting": cyc, "bad": {},
            })
            for jr in jlist:
                raw_st = jr["status"]
                if raw_st == "killed":
                    st_v = "failed"
                elif raw_st == "stopping":
                    st_v = "running"
                elif raw_st == "verify":
                    st_v = "unknown"
                else:
                    st_v = raw_st
                j_d: dict[str, Any] = {
                    "id": jr["name"], "job_id": jr["job_id"], "lane": lid, "host": jr["host"] or p_str,
                    "status": st_v, "start_ts": jr["start_ts"], "end_ts": jr["end_ts"],
                    "rc": jr["rc"],
                }
                if jr["attempt_id"]:
                    j_d["attempt_id"] = jr["attempt_id"]
                jobs.append(j_d)
        # 按需查询历史尝试终态（即使任务已重跑 A2，查旧 A1 仍可返回准确终态）
        if attempt_id:
            arow = conn.execute(
                "SELECT attempt_id, pool_id, job_name, host_id, status, rc, start_ts, end_ts, jobs_name "
                "FROM colab_attempts WHERE project = ? AND attempt_id = ?",
                (pid, attempt_id),
            ).fetchone()
            if arow is not None:
                ap_str = str(arow[1])
                if viewer_pools is None or ap_str in viewer_pools:
                    ast = str(arow[4])
                    st_map = "failed" if ast == "killed" else ("running" if ast == "stopping" else ast)
                    attempts_by_id[str(arow[0])] = {
                        "id": str(arow[2]),
                        "attempt_id": str(arow[0]),
                        "lane": f"{ap_str}:{arow[8]}" if arow[8] else ap_str,
                        "host": str(arow[3] or ap_str),
                        "status": st_map,
                        "rc": arow[5],
                        "start_ts": arow[6],
                        "end_ts": arow[7],
                    }
        return lanes, jobs, attempts_by_id


def _waiting_costs(plan, online, pool_obs, specs):
    """优先采用推演命中的实例，等抢卡时取首个兼容目标规格。无观测价不猜。"""
    for job in plan:
        minutes = job.get("est_min")
        if not minutes or job["hints"].get("max_cu"):
            continue
        if not job["targets"]:
            continue
        accel = job.get("est_accel") or job["targets"][0]["accel"]
        rate, _ = _resolve_running_cu_rate(
            ep_rec=online.get(job.get("est_slot_host_id")), instance_id=job.get("est_instance_id"), card_accel=accel,
            pool_obs_rates=pool_obs, spec_rates=specs,
        )
        if rate is not None:
            job["est_cu"] = round(rate * minutes / 60, 4)
            available = job.get("available_cu")
            job["budget_ddl"] = available is not None and job["est_cu"] > round(available, 4)


def _blocking_reason(job, visible, gt, gt_st):
    """只向有权查看任务的人说明项目自身的阻塞条件。"""
    blocked = "暂未满足调度条件"
    if job["pause_reason"]:
        return job["pause_reason"] if visible else blocked
    if visible and job.get("target_block_reason"):
        return job["target_block_reason"]
    if gt_st == "tripped":
        return "自动抢卡已暂停，等待池主核对后恢复"
    if gt_st == "paused":
        return HARD_REASONS.get(trip_kind(gt)) or "自动抢卡已暂停"
    if visible and job.get("drive_block_reason"):
        return "请检查供给端完整 Drive 授权与本人目录绑定"
    if visible and job.get("budget_block_reason"):
        return job["budget_block_reason"]
    return blocked if job["eta_state"] == "blocked" else None


def _pool_waiting_preview(
    conn: sqlite3.Connection | None,
    pid: str,
    label: str,
    grab: Mapping[str, Any],
    *,
    limit: int = 50,
    offset: int = 0,
    timeline: dict | None = None,
    viewer: Actor | str | None = None,
    pool: Mapping[str, Any] | None = None,
    now: float | None = None,
    online: Mapping[str, Mapping[str, Any]] | None = None,
    pool_obs=None, specs=None, histories=None, provider_state=None, pause_at=None,
) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
    """统一排位后再截取预览，保留全量按人计数；普通成员公开纯硬件规格并隐藏他人实验隐私。"""
    if conn is None:
        return [], 0, {}
    now = util.now() if now is None else now
    counts = pool["job_counts"] if pool is not None else {}
    has_queue = counts.get("queued", True)
    if not has_queue and (timeline is None or not counts["running"]):
        return [], 0, {}
    if pool is None:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if row is None:
            return [], 0, {}
        targets, max_concurrent = _pool_effective_targets(row, grab), int(row[3])
    else:
        targets = pool["effective_targets"] if provider_state is not None else _pool_effective_targets(pool, grab)
        max_concurrent = int(pool["max_concurrent"])
    occupied = _occupied_pool_slots_in_conn(conn, pid, grab, now, include_idle_web=False)
    forecast = _forecast_slots(conn, pid, grab, now, online or {}, targets, max_concurrent, occupied)
    if timeline is not None:
        timeline["ends"] = forecast.running_ends
    if not has_queue:
        return [], 0, {}
    plan = _queue_plan_in_conn(
        conn, pid, grab=grab, now=now, forecast=forecast, fairness=pool, targets=targets, include_inflight_grabs=False, pause_at=pause_at,
        board_jobs=_prefetch_board_deps_for_pool(pid, now), provider_state=provider_state,
        history=packing_history(pid, now) if histories is None else histories.get(pid),
    )
    if pool_obs is None:
        pool_obs = _pool_observed_cu_rates_in_conn(conn, pid, _obs_rates_from_ep_map(online or {}))
    if specs is None:
        specs = budgets.spec_cu_rates(now)
    page = plan[offset:offset + limit]
    projected = plan[:60] if timeline is not None else page
    _waiting_costs(projected, online or {}, pool_obs, specs)
    if timeline is not None:
        timeline["queued"] = projected
    queued_by_user: dict[str, int] = {}
    for job in plan:
        key = job["submitted_by"].lower()
        queued_by_user[key] = queued_by_user.get(key, 0) + 1
    reservations = DB.launching_jobs(grab)
    preparing = {c.get("job_id") for c in (grab.get("warm_cards") or {}).values() if c.get("drive_stage") == "preparing"}
    grab_by_job: dict[int, Mapping[str, Any]] = {}
    for t_item in grab.get("tasks") or []:
        if isinstance(t_item, Mapping) and t_item.get("status") not in GRAB_TERMINAL:
            jid = t_item.get("job_id")
            if isinstance(jid, int):
                grab_by_job[jid] = t_item
    idle_models = {_ACCEL_CANON.get(str(c.get("accel")).strip().lower())
                   for c in grab.get("warm_cards", {}).values() if c.get("state") == "warm_idle"}
    items: list[dict[str, Any]] = []
    for job in page:
        jid_i, hints, sub_by = job["job_id"], job["hints"], job["submitted_by"]
        visible = _can_view_all_jobs(pid, viewer) or sub_by.lower() == (_actor_name(viewer) or "").lower()
        gt = None if job["pause_reason"] else grab_by_job.get(jid_i)
        gt_st = str(gt.get("status") or "") if gt is not None else ""
        is_reserved = jid_i in reservations
        is_launching = is_reserved or gt_st in ("submitting", "running")
        accel = str(hints.get("gpu") or hints.get("accel") or (gt.get("accel") if gt else "") or "")
        mismatch = (visible and not is_launching and gt_st not in ("paused", "tripped") and job["eta_state"] == "waiting_grab"
                    and idle_models and None not in idle_models and job.get("targets")
                    and idle_models.isdisjoint(t["accel"] for t in job["targets"]))
        fields = reservation_fields(reservations.get(jid_i))
        if is_reserved:
            why = fields["reservation_reason"]
        elif is_launching:
            why = "正在申请新 Colab 实例"
        elif reason := _blocking_reason(job, visible, gt, gt_st):
            why = reason
        elif mismatch:
            why = "空闲卡型号不符，正在等匹配的卡"
        elif gt_st == "waiting":
            why = "正在退避，稍后自动重试" if backoff_stage(gt) else "正在自动巡检可用 Colab 实例"
        else:
            why = "等待可用 Colab 槽位"
        items.append({
            **({"targets": job["targets"]} if "targets" in job else {}),
            **({k: job[k] for k in ("lifetime_warning", "est_switch_ts", "budget_block_reason", "available_cu",
                                     "est_cu", "budget_ddl", "target_block_reason") if k in job} if visible else {}),
            **({"job_id": jid_i, "attempt_id": job["attempt_id"]} if visible else {}),
            **({"idle_model_mismatch": True} if mismatch else {}),
            **({"drive_stage": "preparing"} if visible and jid_i in preparing else {}),
            **({"drive_block_reason": job["drive_block_reason"]} if visible and job.get("drive_block_reason") else {}),
            "project": job["project"] if visible else None,
            "queue": job["jobs_name"] if visible else None,
            "name": job["job_name"] if visible else None,
            "user": str(sub_by or ""),
            "status": "launching" if is_launching else "queued",
            "state": "launching" if is_launching else "wait",
            **fields, "locked": is_reserved,
            "lock_reason": "已预约，暂不可移动或重排" if is_reserved else None,
            "pool_id": pid,
            "pool_label": label,
            "pool_rank": offset + len(items) + 1,
            **{key: job[key] for key in (
                "fair_rank", "rank_reason", "member_cu_7d", "member_weight", "wait_s", "eta_state",
                "est_start_ts", "est_end_ts", "est_slot_host_id", "est_accel", "eta_rough",
            )},
            "host": job["last_host"],
            "gpu_n": job["gpu_n"] if job["gpu_n"] is not None else 1,
            "accel": accel or None,
            "high_mem": bool(hints.get("high_mem")),
            "since": job["created_at"] or None,
            "why": why,
        })
    _waiting_actions(conn, pid, viewer, items, reservations)
    return items, len(plan), queued_by_user


def _warm_card_guard_metrics(
    c: Mapping[str, Any],
    *,
    st: str,
    is_idle: bool,
    pj: Mapping[str, Any],
    att: Mapping[str, Any] | None,
    aid: str | None,
    hid: str | None,
    iid: str | None,
    started_at: Any,
    cur_now: float,
    default_timeout_min: int | float | None,
    default_max_cu: float | None,
    led_by_aid: Mapping[str, float],
    ep_by_hid: Mapping[str, Mapping[str, Any]] | None,
    spec_rates: dict[str, float],
    pool_obs_rates: Mapping[str, float] | None = None,
) -> dict[str, Any]:
    """计算单张热卡的估算单价 CU/h 与运行期预算/超时保护余量（直接复用 billing 运行期预算唯一实现）。"""
    ep_r = ep_by_hid.get(hid) if (hid and ep_by_hid) else None
    att_meta = att["meta"] if att else {}
    att_hints = att["hints"] if att else {}
    card_accel = c.get("accel")
    if not is_idle and st in ("busy", "running", "stopping", "start_pending"):
        ev = _eval_running_cu_budget(
            att_meta=att_meta, charged_s=att.get("charged_s") if att else None,
            att_hints=att_hints,
            fallback_meta=pj,
            ep_rec=ep_r,
            instance_id=iid,
            card_accel=card_accel,
            pool_obs_rates=pool_obs_rates,
            start_ts=(att["start_ts"] if att and att.get("start_ts") is not None else started_at),
            now=min(cur_now, att["end_ts"]) if att and att.get("end_ts") is not None else cur_now,
            ledger_cu=(led_by_aid.get(aid, 0.0) if aid else 0.0),
            default_timeout_min=default_timeout_min,
            default_max_cu=default_max_cu,
        )
        cu_r = ev["cu_rate"]
        if cu_r is None:
            cu_r, _ = _resolve_running_cu_rate(att_meta=att_meta, ep_rec=ep_r, instance_id=iid, card_accel=card_accel, spec_rates=spec_rates)
        timeout_min = ev["timeout_min"]
        max_cu = ev["max_cu"]
        est_cu_v = ev["est_cu"]
        el_s = ev["elapsed_s"]
        return {
            "cu_rate": round(cu_r, 2) if (cu_r is not None and cu_r > 0) else None,
            "timeout_min": round(timeout_min, 1) if timeout_min is not None else None,
            "max_cu": round(max_cu, 2) if max_cu is not None else None,
            "est_cu": round(est_cu_v, 2) if est_cu_v is not None else None,
            "elapsed_s": int(round(el_s)) if el_s is not None else None,
        }
    cu_r, _ = _resolve_running_cu_rate(
        att_meta=att_meta,
        ep_rec=ep_r,
        instance_id=iid,
        card_accel=card_accel,
        pool_obs_rates=pool_obs_rates, spec_rates=spec_rates,
    )
    return {
        "cu_rate": round(cu_r, 2) if (cu_r is not None and cu_r > 0) else None,
        "timeout_min": None,
        "max_cu": None,
        "est_cu": None,
        "elapsed_s": None,
    }


def _card_admission(conn, pool, ps, cards, now):
    """全池停派原因附在卡上，成员提示仅附在有权查看的槽上。"""
    if not conn or not cards or not any(ps.get(k) for k in POOL_CU_LIMITS):
        return
    pid = pool["pool_id"]
    balance = _pool_balance_cu_in_conn(conn, pid, ps=ps)
    reserved = _reserved_cu_in_conn(conn, pid, now) if ps.get("min_balance_cu") else 0
    usage = {k.lower(): v for k, v in pool["member_cu_7d"].items()}

    def reason(user=""):
        return _reserve_cu_check_in_conn(
            conn, pid, None, now, ps=ps, balance_cu=balance, reserved_cu=reserved,
            submitted_by=user, used_cu=usage.get(user.lower(), 0),
        )[2]

    floor_reason = reason()
    for card in cards:
        if floor_reason:
            card["budget_block_reason"] = floor_reason
        elif ps.get("member_cu_limit"):
            for slot in card["slots"]:
                if slot.get("job_name") and slot.get("owner") and (why := reason(slot["owner"])):
                    slot["budget_block_reason"] = why


def _slot_summary(card, attempts):
    slots = []
    live = {}
    if card.get("slot_states"):
        for host in snapshot().get("hosts") or ():
            if host.get("id") == card.get("host_id") and host.get("instance_id") == card.get("instance_id"):
                live = {r.get("attempt_id"): r for r in (host.get("status") or {}).get("running") or ()}
                break
    for c in card_slots(card):
        aid = _card_attempt_id(c)
        if not aid or c.get("state") == "warm_idle":
            continue
        att = attempts.get(aid, {})
        meta = att.get("meta", {})
        row = live.get(aid, {})
        used = (row.get("use") or {}).get("vram")
        progress = (row.get("prog") or {}).get("progress")
        minutes = att.get("hints", {}).get("est_min") or _mapping_or_empty(c.get("pending_job")).get("est_min")
        started = att.get("start_ts") or c.get("assigned_at")
        deadline = card_deadline(card)
        over = minutes and started and deadline and started + minutes * 60 > deadline
        slots.append(dict(attempt_id=aid, job_id=att.get("job_id") or c.get("job_id"),
                          project=att.get("project"), jobs_name=att.get("jobs_name"), job_name=att.get("job_name"),
                          used_vram_gb=round(used / 1024, 2) if WP._fin(used) else None,
                          progress=progress if isinstance(progress, (list, tuple)) and len(progress) == 2
                          and all(WP._fin(n) for n in progress) else None,
                          owner=_card_submitter(c, attempts), state=c.get("state") if c.get("state") != "busy" else att.get("status", "running"),
                          started_at=started,
                          **({"lifetime_warning": "预计越过收尾截止，可能中途需换卡或超时"} if over else {}),
                          **slot_resources({**att.get("hints", {}), **meta})))
    return dict(slots=slots, **{"reserved_" + key: sum(s[key] for s in slots) for key in ("vram_gb", "ram_gb", "cpus")})


def _ep_live_metrics(iid: str | None, ep_rec: Mapping[str, Any] | None,
                     snap_host: Mapping[str, Any] | None = None) -> dict[str, Any] | None:
    """只投影同一实例的物理数值。显存用 MiB，内存用 GiB，CPU 用核数。"""
    if not iid:
        return None

    def number(value):
        return value if WP._fin(value) and value >= 0 else None

    info = {}
    if snap_host and snap_host.get("instance_id") == iid:
        info = _mapping_or_empty(_mapping_or_empty(snap_host.get("status")).get("info"))
    if info:
        mem = _mapping_or_empty(info.get("mem"))
        mem_used = number(mem.get("used"))
        mem_total = number(mem.get("limit")) or number(mem.get("total"))
        cpu_used = number(info.get("cpu_used"))
        cpu_total = number(info.get("cpu_quota")) or number(info.get("nproc"))
        raw_gpus = info.get("gpus")
    elif ep_rec and ep_rec.get("instance_id") == iid and ep_rec.get("state", "online") == "online":
        mem = _mapping_or_empty(ep_rec.get("mem"))
        mem_used = number(mem.get("used_gb"))
        mem_total = number(mem.get("limit_gb"))
        cpu_total = number(ep_rec.get("cpu_count"))
        pct = number(ep_rec.get("cpu_pct"))
        cpu_used = round(pct / 100 * cpu_total, 2) if cpu_total and pct is not None and pct <= 100 else None
        raw_gpus = ep_rec.get("gpus")
    else:
        return None
    gpus = []
    for gpu in raw_gpus if isinstance(raw_gpus, list) else ():
        if not isinstance(gpu, Mapping):
            continue
        used = number(gpu.get("used" if info else "mem_used"))
        total = number(gpu.get("total" if info else "mem_total"))
        util_pct = number(gpu.get("util"))
        if util_pct is not None and util_pct > 100:
            util_pct = None
        if total or used or util_pct is not None:
            gpus.append({"used": used, "total": total, "util": util_pct})
    if not gpus and cpu_used is None and not cpu_total and mem_used is None and not mem_total:
        return None
    return {"gpus": gpus, "cpu_used": cpu_used, "cpu_total": cpu_total,
            "mem_used": mem_used, "mem_total": mem_total}


def _card_rescue_summary(c: Mapping[str, Any], st: str, cur_now: float) -> dict[str, Any]:
    """面向非池主的脱敏抢救/交付未确认只读摘要，不含原因详情、日志或控制字段。"""
    slots = card_slots(c)
    if c.get("drive_stage") == "expired" or any(s.get("drive_stage") == "expired" for s in slots):
        return {"delivery_unconfirmed": True}
    if st == "releasing" or not any(
        s.get("guard_state") == "rescuing" or s.get("rescue_until") is not None
        or s.get("drive_stage") == "rescuing" or s.get("sync_failed")
        for s in slots
    ):
        return {}

    def _num(slot: Mapping[str, Any], key: str) -> float | None:
        v = slot.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    etas: list[float] = []
    for s in slots:
        soft, hard = _num(s, "rescue_until"), _num(s, "rescue_hard_until")
        pick = soft if (soft is not None and soft > cur_now) else (hard if hard is not None else soft)
        if pick is not None:
            etas.append(pick)
    eta = min(etas) if etas else None
    return {"rescuing": True, **({"rescue_eta": eta} if eta is not None else {})}


def _cancel_preview(card):
    from .sync import cancel_message
    progress = card.get("cancel_progress")
    return {"cancel_message": cancel_message(progress)} if progress else {}


_CANCEL_REASONS = {
    "result_unconfirmed": "结果交付未确认，继续保卡",
    "provider_upgrade": "等待供给端升级后核验",
    "vm_upgrade": "原实例看门狗不支持取消核验，继续保卡",
    "provider_unverified": "等待供给端核对原实例",
    "identity_conflict": "原实例或租约已变化",
    "channel_busy": "等待原通道退出",
    "occupied": "实例仍有任务或租约",
    "unverified": "尚未确认计算退出和显存排空",
    "timeout": "原实例核验超时，等待重试",
    "stale": "核验已过期，等待重新核验",
}


def _recovery_preview(card):
    p = card.get("recovery") or {}
    if not p:
        return {}
    keys = ("phase", "retry_at", "retry_count", "last_error_code")
    if recovery.cancelled(p):
        keys += ("generation", "cancelled_at", "cancel_from", "cancel_reason", "cancel_after", "diagnostic", "release_verified_at",
                 "message", "blocked_by", "blocked_reason")
    return {"recovery": {k: p[k] for k in keys if k in p}}


def _cancel_reason(card, p, status, grab, now, why):
    code = p.get("last_error_code") or "awaiting_probe"
    if result_release_decision(card, now=now) != "allow" or card.get("rescue_owner"):
        code = "result_unconfirmed"
    elif not status.get("online") or not status.get("reconciled") or grab.get("lease_frozen"):
        code = "provider_unverified"
    elif not recovery.supports_cancel(status):
        code = "provider_upgrade"
    elif p["phase"] == "cancel_verified" and why:
        code = "stale"
    return code


def _cancel_action(conn, pid, grab, status, card, item, now, denial):
    p = card["recovery"]
    why = _checked(None, need_warm_release, pid, grab, card["session_name"], card, status,
                   conn=conn, now=now, sname_in=card["session_name"], hid_in=card.get("host_id"),
                   instance_id=card.get("instance_id"), confirm_recovery_cancel=True, recovery_generation=p["generation"])
    code = _cancel_reason(card, p, status, grab, now, why)
    message = "原实例已核实，可确认释卡" if not why else "正在取消保卡重接，仍在计费"
    reason = _CANCEL_REASONS.get(code, message) if why else None
    item.update(_recovery_preview(card))
    item["recovery_cancel_protocol"] = int(status.get("online", False) and recovery.supports_cancel(status) and recovery.supports_cancel(p))
    item["recovery"].update(message=message, blocked_by=code if why else None, blocked_reason=reason)
    item["actions"] = {"release": dict(_action(denial or reason, confirm=True, visible=not denial),
                                         result_risk=False, confirm_recovery_cancel=True, recovery_generation=p["generation"])}


def _pool_warm_cards_preview(
    conn: sqlite3.Connection | None,
    pid: str,
    grab: Mapping[str, Any],
    *,
    now: float | None = None,
    default_timeout_min: int | float | None = None,
    default_max_cu: float | None = None,
    idle_release_s: int | None = None,
    ep_by_hid: Mapping[str, Mapping[str, Any]] | None = None,
    obs_rates_by_accel: Mapping[str, float] | None = None,
    pool_obs: dict[str, float] | None = None,
    spec_rates: dict[str, float] | None = None,
    is_owner_view: bool = False,
    snap_hosts: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """提取在线/预热/运行中的热卡只读摘要列表（按真实 warm_cards 字段并关联 colab_attempts/账本补全单价与保护余量）。"""
    cur_now = util.now() if now is None else float(now)
    raw_cards = [
        c for c in (grab.get("warm_cards") or {}).values()
        if isinstance(c, Mapping) and str(c.get("state") or "") not in ("released", "closed", "ended")
    ]
    if not raw_cards:
        return []
    if ep_by_hid is None and obs_rates_by_accel is None:
        eff_ep_by_hid: Mapping[str, Mapping[str, Any]]
        eff_obs_rates: Mapping[str, float]
        eff_ep_by_hid, eff_obs_rates = _live_budget_rates(cur_now)
    else:
        eff_ep_by_hid = ep_by_hid or {}
        eff_obs_rates = obs_rates_by_accel if obs_rates_by_accel is not None else {}
        if pool_obs is None and obs_rates_by_accel is None:
            eff_obs_rates = _obs_rates_from_ep_map(eff_ep_by_hid)
    if pool_obs is None:
        pool_obs = _pool_observed_cu_rates_in_conn(conn, pid, eff_obs_rates)
    if spec_rates is None:
        spec_rates = budgets.spec_cu_rates(cur_now)
    att_by_id = _card_attempts(conn, pid, raw_cards)
    starts = [a["start_ts"] for a in att_by_id.values() if a["meta"].get("shared")]
    if conn and starts:
        for key, seconds in _shared_seconds(conn, pid, min(starts), cur_now).items():
            if key in att_by_id:
                att_by_id[key]["charged_s"] = seconds
    led_by_aid: dict[str, float] = {}
    reuse_by_inst: dict[str, int] = {}
    reuse_by_host: dict[str, int] = {}
    if conn is not None and raw_cards:
        aids = list(att_by_id)
        inst_ids: set[str] = set()
        host_ids: set[str] = set()
        for c in raw_cards:
            if c.get("instance_id"):
                inst_ids.add(str(c["instance_id"]))
            if c.get("host_id"):
                host_ids.add(str(c["host_id"]))
        if aids:
            qs = ",".join("?" for _ in aids)
            for aid_k, cu_sum in conn.execute(
                f"SELECT attempt_id, COALESCE(SUM(cu), 0.0) FROM colab_cu_ledger WHERE attempt_id IN ({qs}) GROUP BY attempt_id",
                aids,
            ).fetchall():
                if aid_k is not None:
                    led_by_aid[str(aid_k)] = float(cu_sum or 0.0)
        if inst_ids:
            qs = ",".join("?" for _ in inst_ids)
            for iid, cnt in conn.execute(
                f"SELECT instance_id, COUNT(*) FROM colab_attempts WHERE pool_id = ? AND instance_id IN ({qs}) GROUP BY instance_id",
                [pid, *inst_ids],
            ).fetchall():
                if iid:
                    reuse_by_inst[str(iid)] = int(cnt or 0)
        if host_ids:
            qs = ",".join("?" for _ in host_ids)
            for hid, cnt in conn.execute(
                f"SELECT host_id, COUNT(*) FROM colab_attempts WHERE pool_id = ? AND host_id IN ({qs}) GROUP BY host_id",
                [pid, *host_ids],
            ).fetchall():
                if hid:
                    reuse_by_host[str(hid)] = int(cnt or 0)
    out: list[dict[str, Any]] = []
    for c in raw_cards:
        st = str(c.get("state") or "") or "warm_idle"
        is_idle = st == "warm_idle"
        pj = _mapping_or_empty(c.get("pending_job"))
        aid = None if is_idle else (_card_attempt_id(c) or None)
        att = att_by_id.get(aid) if aid else None
        if is_idle:
            proj = jobs_n = job_n = sub_u = kstage = None
            att_st = None
        else:
            proj = c.get("project") or pj.get("project") or (att["project"] if att else None) or c.get("current_project")
            jobs_n = c.get("jobs_name") or pj.get("jobs_name") or (att["jobs_name"] if att else None) or c.get("current_jobs")
            job_n = c.get("job_name") or pj.get("job_name") or (att["job_name"] if att else None) or c.get("current_job")
            sub_u = _card_submitter(c, att_by_id)
            kstage = c.get("kill_stage") or (att["kill_stage"] if att else None)
            att_st = att["status"] if att else None
        hid = str(c["host_id"]) if c.get("host_id") else None
        iid = str(c["instance_id"]) if c.get("instance_id") else None
        explicit_rc = int(c.get("reuse_count") or 0)
        att_rc = reuse_by_inst.get(iid, 0) if iid else (reuse_by_host.get(hid, 0) if hid else 0)
        rc_val = max(explicit_rc, att_rc)
        started_at = c.get("assigned_at") or c.get("started_at") or (att["start_ts"] if att else None) or c.get("created_at")
        accel_s = str(c.get("accel") or "CPU")
        gm = _warm_card_guard_metrics(
            c, st=st, is_idle=is_idle, pj=pj, att=att, aid=aid, hid=hid, iid=iid,
            started_at=started_at, cur_now=cur_now,
            default_timeout_min=default_timeout_min, default_max_cu=default_max_cu,
            led_by_aid=led_by_aid, ep_by_hid=eff_ep_by_hid, pool_obs_rates=pool_obs, spec_rates=spec_rates,
        )
        out.append({
            "host_id": hid,
            "instance_id": iid,
            "metrics": _ep_live_metrics(iid, eff_ep_by_hid.get(hid), (snap_hosts or {}).get(hid)) if hid else None,
            "session_name": c.get("session_name"),
            "adopted": bool(c.get("adopted")), "attach_by": c.get("attach_by", "name"),
            "disk_block": c.get("disk_block") or "", "result_retained": bool(c.get("rescue_owner")),
            **({"endpoint": c["endpoint"]} if is_owner_view and c.get("attach_by") == "endpoint" and valid_endpoint(c.get("endpoint")) else {}),
            **({k: c.get(k) for k in ("guard_version", "guard_state", "result_state", "drive_stage", "guard_reason", "rescue_until",
                                      "rescue_hard_until", "rescue_started_at")} if is_owner_view
               else _card_rescue_summary(c, st, cur_now)),
            "accel": accel_s,
            "high_mem": bool(c.get("high_mem")),
            "state": st,
            **_cancel_preview(c), **_recovery_preview(c),
            "card_deadline": card_deadline(c), "draining": draining(c, cur_now),
            "reuse_count": rc_val,
            **_slot_summary(c, att_by_id),
            "project": proj,
            "jobs_name": jobs_n,
            "job_name": job_n,
            "submitted_by": sub_u,
            "current_project": proj,
            "current_jobs": jobs_n,
            "current_job": job_n,
            "current_user": sub_u,
            "attempt_id": aid,
            "attempt_status": att_st,
            "kill_stage": kstage,
            "started_at": started_at,
            "idle_since": c.get("idle_since"),
            "idle_release_s": effective_idle_release_s(c, idle_release_s) if idle_release_s is not None else None,
            **gm,
        })
    return out


def _write_denial(pid, who, guard, *, account=False):
    from .. import lease, users
    if not isinstance(who, users.Ident):
        return "缺少登录身份，仅可查看"
    try:
        users._require_scope(who, users.ACCOUNT if account else users.COLAB_POOL_WRITE)
        if not lease.primary():
            return "备用看板仅可查看，请切换到主看板"
        guard(pid, who)
    except users.Denied as exc:
        return exc.msg
    except ColabPoolError as exc:
        return "仅池主可操作" if guard is need_pool_owner else exc.msg
    return None


def _checked(denial, check, *args, **kwargs):
    if denial:
        return denial
    try:
        check(*args, **kwargs)
    except ColabPoolError as exc:
        return exc.msg
    return None


def _manual_actions(conn, pid, who, grab, status, now, item, denial):
    def verify(stopping):
        name, live, _ = _manual_target(pid, grab, item["session_name"], item.get("endpoint"), status, stopping=stopping)
        if stopping:
            if item.get("stop_pending"):
                raise ColabPoolError(409, "手工实例正在停止")
            return
        if existing_adoption(pid, grab, name, live, not item["session_name"]):
            return
        hid = live.get("host_id") or _new_host_id_for_session(name)
        if conn is None:
            raise ColabPoolError(409, "暂时无法确认可用容量")
        if not item["session_name"]:
            replacement = web_replacement_task(grab, status, live["endpoint"])
            exclude = {replacement["id"]} if replacement else set()
            try:
                available_pool_capacity(conn, pid, hid, now, grab=grab, exclude_task_ids=exclude)
            except PoolCapacityFull:
                item["adoptable"] = False
                raise ColabPoolError(409, "已满额，暂不可收编") from None
            except ColabPoolError:
                item["adoptable"] = False
                raise ColabPoolError(409, "暂无可用槽位或实例仍被占用") from None
        try:
            need_free_attempt(conn, hid, name)
        except ColabPoolError:
            raise ColabPoolError(409, "该实例仍有运行任务") from None

    adopt = _action(_checked(denial, verify, False), visible=not denial)
    if denial and not is_owner(pid, who):
        adopt.update(reason_code="owner_only", reason="仅池主可收编")
    item["actions"] = dict(adopt=adopt,
                           stop=_action(_checked(denial, verify, True), confirm=True, visible=not denial))


def _waiting_actions(conn, pid, who, items, reservations):
    """按项目复用鉴权，启动预留与写事务共用 _launching_job_ids。"""
    decisions = {}
    for item in items:
        project = item.get("project")
        if project not in decisions:
            decisions[project] = _queue_denial(pid, who, project)
        card = reservations.get(item.get("job_id"))
        blocked = bool(card and R.has_dependents(conn, card))
        item["actions"] = waiting_actions(decisions[project], who, item["user"], item["reservation_state"], blocked=blocked)


def _stop_denial(conn, pid, who, grab, item, release):
    """与 /queue/kill 共用项目、目标主机、池与当前执行尝试校验。只对可见作业返回原因。"""
    project, jobs, name, aid = (item.get(k) for k in ("project", "jobs_name", "job_name", "attempt_id"))
    if not all((project, jobs, name, aid)) or conn is None:
        return "没有可操作的运行任务"
    if item.get("reservation_state") in ("reserved", "launching", "reconcile_hold", "cancel_pending"):
        return "撤单核验中" if item["reservation_state"] == "cancel_pending" else "尚未确认运行，请取消预约"
    denial = _queue_denial(pid, who, project, release)
    if denial:
        return denial
    try:
        target, *_ = checked_kill_target(conn, pid, who, project, name, jobs, aid, None, who.name, release)
    except ColabPoolError:
        return "无权停止该任务或任务已变更"
    for session, slot in slot_items(grab):
        if matches_stop_target(target, slot):
            return _checked(None, need_slot_stop, grab["warm_cards"][session], slot, release)
    return None


def _project_stops(conn, pid, who, grab, cards):
    for card in cards:
        vm = grab["warm_cards"].get(card.get("session_name"))
        if vm and DB.launch_reserved(vm):
            denial = _queue_denial(pid, who, card.get("project"))
            actions = waiting_actions(denial, who, vm.get("submitted_by") or "", card["reservation_state"],
                                      blocked=bool(conn and not denial and R.has_dependents(conn, vm)))
            card["actions"]["cancel_reservation"] = actions["cancel_reservation"]
        slots = card.get("slots", [])
        single = len(slots) <= 1
        for item in slots:
            item["actions"] = {"stop": _action(_stop_denial(conn, pid, who, grab, item, False), confirm=True)}
        job = slots[0] if single and slots else card
        if single:
            card["actions"]["stop"] = job["actions"]["stop"] if slots else _action(
                _stop_denial(conn, pid, who, grab, job, False), confirm=True)
            card["actions"]["stop_release"] = _action(_stop_denial(conn, pid, who, grab, job, True), confirm=True)


def _project_launch(item, card, holds):
    name = item.get("session_name")
    if card and (name in holds or card.get("state") == "launching"):
        for key in ("hold_from", "launch_probe_since", "launch_probe_at", "launch_probe_code",
                    "launch_probe_next_at", "launch_probe_first_error_at", "launch_probe_first_error_code"):
            if key in card:
                item[key] = card[key]
        item.update(launch_diagnostics(card))
        item.update(holds.get(name, {}))


def _project_reservation(item, card):
    if card and DB.launch_reserved(card):
        item.update(reservation_fields(card))
        if item.get("project"):
            item["job_id"] = card.get("job_id")
    elif card and card.get("cancel_running") and card["cancel_running"] == item.get("attempt_id"):
        item.update(reservation_fields(None, running=True))


def _warm_actions(conn, pid, who, grab, status, cards, now):
    denial = _write_denial(pid, who, need_card_release)
    owner_view = is_owner(pid, who)
    holds = launch_holds(grab, status) if owner_view else None
    for item in cards:
        name = item.get("session_name")
        card = grab["warm_cards"].get(name)
        _project_reservation(item, card)
        if holds is not None:
            _project_launch(item, card, holds)
        if card and recovery.cancelled(card.get("recovery")):
            _cancel_action(conn, pid, grab, status, card, item, now, denial)
            continue
        why = _checked(denial, need_warm_release, pid, grab, name, card, status)
        if card and card.get("state") == "releasing" and (not why or card.get("cancel_release")):
            why = "正在释放"
        risk = not why and result_release_decision(card, now=now) == "rescue"
        if not why and not risk and not release_permit(card, grab, now, manual=True):
            why = "会话归属或结果交付尚未确认，暂缓释放"
        item["actions"] = {"release": dict(_action(why, confirm=True, visible=not denial), result_risk=risk)}


def _task_actions(conn, pid, grab, task, refreshed, now, denial, try_denial):
    st = task.get("status")
    actions = {}
    for op in ("resume", "pause", "cancel", "reconcile"):
        why = _checked(denial, need_grab_control, conn, pid, op, task)
        actions[op] = _action(why, confirm=op in ("pause", "cancel"),
                              visible=not why and not (op == "pause" and st == "paused"))
    why = _checked(try_denial, need_try_now, grab, refreshed, task.get("id"), refreshed.get("status"),
                   _pending_submission(refreshed), now, True, paused=task.get("project_paused"))
    # 档位不匹配的原始原因可含其他项目参数，动作只留通用提示。
    if why and why == refreshed.get("target_block_reason"):
        why = "当前池没有匹配档位"
    actions["try_now"] = _action(why, visible=not denial and refreshed.get("status") == "waiting"
                                and not _pending_submission(refreshed) and not grab.get("lease_frozen"))
    return actions


def _try_preview(conn, pid, tasks, targets, now):
    # 写事务刷新档位时可撤回未被领取的旧申请。用独立的任务与发件箱预演，不落库。
    preview = [dict(task) for task in tasks]
    candidates = [t for t in preview if t.get("status") == "waiting" or
                  (t.get("status") == "submitting" and _mapping_or_empty(t.get("attempt")).get("op_id"))]
    _refresh_unsubmitted_task_targets(conn, pid, {"tasks": candidates}, targets, round(now))
    return preview


def _project_tasks(conn, pid, grab, status, targets, now, online, denial):
    tasks = grab["tasks"]
    try_denial = _checked(denial, need_try_provider, status)
    preview = _try_preview(conn, pid, tasks, targets, now) if not try_denial and conn is not None else tasks
    pauses = project_pauses(now)
    for task, refreshed in zip(tasks, preview):
        if task.get("status") == "waiting" and (why := pauses.reason(pid, task.get("project"))):
            task.update(project_paused=True, parked=True, next_retry_at=None, last_note=why, last_err=None)
        quiet = is_quiet_reconciling_task(task, now=now, provider_online=online, lease_frozen=bool(grab["lease_frozen"]))
        st = task.get("status")
        reason = grab_attention_reason(task, now=now, provider_online=online, lease_frozen=grab["lease_frozen"])
        task.update(attention=dict(required=bool(reason), reason=reason), terminal=st in GRAB_TERMINAL,
                    submit_sent=_pending_submission(task), reconciling_quiet=quiet,
                    backoff_stage=backoff_stage(task), trip_kind=trip_kind(task), try_count=_try_count(task),
                    actions=_task_actions(conn, pid, grab, task, refreshed, now, denial, try_denial))


def _submission_actions(conn, pid, who, public):
    if not public.get("public_submissions"):
        return
    denial = _write_denial(pid, who, need_pool_member)
    actor = (_actor_name(who) or "").lower()
    for item in public["public_submissions"]:
        actions = {}
        for op in ("approve", "reject", "withdraw"):
            reason = _checked(denial, contributions.check_submission, conn, pid, actor, op, item, public["public_policy"])
            actions[op] = _action(reason, confirm=op != "approve", visible=not reason)
        item["actions"] = actions


def _project_actions(conn, pid, who, grab, status, now, manual, public, *, cards=None, targets=None, online=False):
    """每次按已鉴权身份构造，原始心跳及作业号只在脱敏前参与判定。"""
    from .revocation import need_leave
    _submission_actions(conn, pid, who, public)
    owner = _write_denial(pid, who, need_pool_owner)
    leave = _write_denial(pid, who, need_leave, account=True)
    actions = {key: _action(owner) for key in ("edit_config", "save_policy", "manage_members", "manage_sharing", "grab_settings")}
    actions.update(provider_token=_action(owner, confirm=True), unfreeze=_action(owner, confirm=True, visible=bool(grab["lease_frozen"])),
                   sync=_action(_checked(owner, need_sync, status), visible=not owner), leave=_action(leave, confirm=True))
    for item in manual:
        _manual_actions(conn, pid, who, grab, status, now, item, owner)
    if cards is not None:
        _warm_actions(conn, pid, who, grab, status, cards, now)
        _project_tasks(conn, pid, grab, status, targets, now, online, owner)
    role = "owner" if is_owner(pid, who) else "observer"
    if role != "owner" and conn is not None and _is_member_in_conn(conn, pid, _actor_name(who) or ""):
        role = "admin" if getattr(who, "role", None) == "admin" else "member"
    return dict(actions=actions, viewer_role=role)


def _grab_progress_view(
    grab: Mapping[str, Any],
    targets: Sequence[Mapping[str, Any]],
    now: float,
    *,
    provider_online: bool = False,
) -> dict[str, Any]:
    """生成 #/colab 主卡直显的脱敏自动抢卡进度摘要（池主与共享成员均可见，零内部术语与凭据）。"""
    raw_tasks = [x for x in (grab.get("tasks") or []) if isinstance(x, (dict, Mapping))]
    active_raw = [x for x in raw_tasks if x.get("status") not in GRAB_TERMINAL]
    frozen = bool(grab.get("lease_frozen"))
    has_reconcile_block = any(x.get("status") == "needs_reconcile" for x in active_raw)
    has_reconcile_attention = any(
        x.get("status") == "needs_reconcile"
        and not is_quiet_reconciling_task(x, now=now, provider_online=provider_online, lease_frozen=frozen)
        for x in active_raw
    )
    history_cnt = len(raw_tasks) - len(active_raw)
    rl_until = grab.get("rate_limit_until")
    rl_val = float(rl_until) if isinstance(rl_until, (int, float)) and not isinstance(rl_until, bool) and float(rl_until) > now else None
    tier_cool: dict[str, float] = {}
    for tk, tv in (grab.get("tier_cool") or {}).items():
        if isinstance(tv, (int, float)) and not isinstance(tv, bool) and float(tv) > now:
            tier_cool[str(tk)] = float(tv)
    raw_inelig = _mapping_or_empty(grab.get("ineligible_tiers"))
    ineligible_tiers: dict[str, bool] = {str(tk): True for tk in raw_inelig.keys() if str(tk).strip()}
    nxt_chk = grab.get("next_check_at")
    nxt_val = float(nxt_chk) if isinstance(nxt_chk, (int, float)) and not isinstance(nxt_chk, bool) else None
    eff_targets = normalize_colab_targets(list(targets), strict=False) or [
        {"accel": str(t.get("accel") or "GPU"), "high_mem": bool(t.get("high_mem"))}
        for t in targets
        if isinstance(t, Mapping)
    ]
    tasks_out: list[dict[str, Any]] = []
    for t in active_raw[:10]:
        att = t.get("attempt") if isinstance(t.get("attempt"), Mapping) else None
        sent = _pending_submission(t)
        t_targets = task_targets(t, eff_targets)
        mt = t.get("matched_target") if isinstance(t.get("matched_target"), Mapping) else None
        try_n = _try_count(t)
        nretry = t.get("next_retry_at")
        exp_at = t.get("expires_at")
        tasks_out.append({
            "id": str(t.get("id") or ""),
            "status": str(t.get("status") or "waiting"),
            "job_name": t.get("job_name"),
            "project": t.get("project"),
            "targets": t_targets,
            "matched_target": {
                "accel": str(mt.get("accel") or ""),
                "high_mem": bool(mt.get("high_mem")),
                "tier": mt.get("tier"),
            } if mt and mt.get("accel") else None,
            **({"project_paused": True} if t.get("project_paused") else {}),
            **({"parked": True} if t.get("parked") and t.get("status") == "waiting" else {}),
            "try_count": try_n,
            "err_count": int(t.get("err_count") or 0),
            "backoff_stage": backoff_stage(t),
            "trip_kind": trip_kind(t),
            "next_retry_at": float(nretry) if isinstance(nretry, (int, float)) and not isinstance(nretry, bool) else None,
            "expires_at": float(exp_at) if isinstance(exp_at, (int, float)) and not isinstance(exp_at, bool) else None,
            "last_reason": t.get("last_reason"),
            "last_err": t.get("last_err"),
            "last_note": t.get("last_note"),
            **({"manual_accel": att.get("manual_accel"),
                "manual_endpoint_short": manual_endpoint_short(att.get("manual_endpoint"))}
               if att and "manual_endpoint" in att else {}),
            "updated_at": t.get("updated_at"),
            "actions": t.get("actions", {}), "attention": t.get("attention"), "terminal": False,
            "submit_sent": sent,
            "reconciling_quiet": is_quiet_reconciling_task(t, now=now, provider_online=provider_online, lease_frozen=frozen),
        })
    last_chk = grab.get("last_check") if isinstance(grab.get("last_check"), Mapping) else None
    is_active = bool(tasks_out or frozen or rl_val is not None or tier_cool or has_reconcile_block)
    return {
        "active": is_active,
        "lease_frozen": frozen,
        "has_reconcile_block": has_reconcile_block,
        "has_reconcile_attention": has_reconcile_attention,
        "settings": normalize_colab_grab_settings(grab.get("settings")),
        "targets": eff_targets,
        "next_check_at": nxt_val,
        "rate_limit_until": rl_val,
        "rate_limit_streak": int(grab.get("rate_limit_streak") or 0),
        "tier_cool": tier_cool,
        "ineligible_tiers": ineligible_tiers,
        "last_check": {
            "t": last_chk.get("t"),
            "accel": last_chk.get("accel"),
            "tier": last_chk.get("tier"),
        } if last_chk else None,
        "tasks": tasks_out,
        "history_count": history_cnt,
    }


_SHARED_CONFLICT_NOTE = "有实例需要池主确认归属，确认后才能继续申请"


def _grab_attention_view(
    grab: Mapping[str, Any],
    *,
    now: float | None = None,
    provider_online: bool = False,
    is_owner: bool = True,
) -> dict[str, Any] | None:
    """提炼需人工关注的抢卡暂停/切主冻结/待核对状态（无内部术语），正常态返回 None。"""
    cur_now = util.now() if now is None else float(now)
    raw_tasks = [x for x in (grab.get("tasks") or []) if isinstance(x, (dict, Mapping))]
    frozen = bool(grab.get("lease_frozen"))
    att_tasks = [
        x for x in raw_tasks
        if grab_attention_reason(x, now=cur_now, provider_online=provider_online, lease_frozen=frozen)
    ]
    paused_tasks = [x for x in raw_tasks if x.get("status") == "paused"]
    tasks = att_tasks + paused_tasks
    if not tasks and not frozen:
        return None
    tripped = sum(x.get("status") == "tripped" for x in att_tasks)
    waiting = [x for x in _waiting_intents(grab, cur_now) if not _pending_submission(x)]
    reconcile = any(x.get("status") in ("needs_reconcile", "cleanup_failed") for x in att_tasks)
    paused_only = (not att_tasks) and (not frozen) and bool(paused_tasks)
    title = attention_title(frozen, tripped, paused_tasks, reconcile, waiting)
    if is_owner:
        first_why = str((tasks[0].get("last_err") or tasks[0].get("last_note") or tasks[0].get("reason") or "") if tasks else "").strip()
        default_msg = (
            "主备切换后已暂缓自动申请，请打开状态抽屉核实后解冻"
            if frozen else ("可随时打开自动申请状态抽屉查看原因并恢复" if paused_only else "请打开抢卡状态抽屉查看详情并恢复")
        )
        msg = (HARD_REASONS.get(trip_kind(tasks[0])) if tasks else None) or first_why or default_msg
    elif tasks and tasks[0].get("last_reason") in CREATE_CONFLICTS:
        msg = _SHARED_CONFLICT_NOTE
    elif frozen:
        msg = "主备切换后已暂缓自动申请，等待池主核实处理"
    elif waiting and (tripped or paused_tasks):
        msg = "部分申请等待池主处理"
    elif paused_only:
        msg = "自动申请已暂停，等待池主核对处理"
    else:
        msg = "自动申请遇到异常，等待池主核对处理"
    return {
        "tripped": bool(tripped),
        "tripped_count": tripped,
        "account_blocked": account_blocked(grab),
        "waiting_count": len(waiting),
        "auto_backoff_count": sum(bool(backoff_stage(x)) for x in waiting),
        "needs_reconcile": reconcile,
        "frozen": frozen,
        "paused": bool(paused_tasks),
        "paused_only": paused_only,
        "count": max(1, len(tasks)),
        "title": title,
        "msg": msg,
    }


def _pool_member_stats(
    pool: Mapping[str, Any],
    queued_by_user: Mapping[str, int],
    warm_cards: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """汇总池内每位成员的当前占卡、全量排队数与累计 CU（支持任意人数，不限 2 人）。"""
    members, owner = pool["members"], pool["owner"]
    by_user = (pool.get("cu_summary") or {}).get("by_user") or {}
    run_cnt: dict[str, int] = {}
    for wc in warm_cards:
        users = {(s.get("owner") or "").lower() for s in wc.get("slots", [])}
        for u in users or {(_card_submitter(wc) or "").lower()}:
            if u and wc.get("state") in ("busy", "running", "start_pending", "launching"):
                run_cnt[u] = run_cnt.get(u, 0) + 1
    cu_by_low: dict[str, float] = {}
    for uk, uv in by_user.items():
        if isinstance(uv, Mapping):
            cu_by_low[str(uk).lower()] = round(float(uv.get("total") or 0.0), 4)
    seen: set[str] = set()
    rows: list[dict[str, Any]] = []
    for m in members:
        low = str(m).lower()
        if low in seen:
            continue
        seen.add(low)
        rows.append({
            "user": str(m),
            "role": "owner" if low == owner.lower() else "member",
            "cu_total": cu_by_low.get(low, 0.0),
            "running": run_cnt.get(low, 0),
            "queued": int(queued_by_user.get(low, 0)),
        })
    _member_shares(rows, pool)
    rows.sort(key=lambda x: (0 if x["role"] == "owner" else 1, -x["cu_total"], -x["running"], x["user"].lower()))
    return rows


def _timeline_start(now, days):
    return now - days * 86400


def _pool_timeline(conn, pid, who, now, cards, projection, *, days: int = 1, limit: int = 400):
    rows = []
    truncated = False
    if conn is not None:
        # 同一条查询读取历史和活动槽，避免尝试恰好结转时漏项。活动槽不占历史名额。
        base = ("SELECT host_id,status,start_ts,end_ts,submitted_by,project,job_name,attempt_id,meta_json "
                "FROM colab_attempts WHERE pool_id=:pid AND start_ts<=:now AND host_id<>'' AND ")
        query = (f"WITH history AS ({base}status IN ('done','failed') AND end_ts>=:start "
                 "ORDER BY start_ts DESC,attempt_id DESC LIMIT :n) "
                 f"SELECT * FROM history UNION ALL {base}status IN ('running','stopping') "
                 "ORDER BY start_ts DESC,attempt_id DESC")
        remaining = limit
        for row in conn.execute(query, dict(pid=pid, now=now, start=_timeline_start(now, days), n=limit + 1)):
            if row[1] in ("done", "failed"):
                if not remaining:
                    truncated = True
                    continue
                remaining -= 1
            rows.append(row)
        rows.reverse()
    return _timeline_view(pid, who, now, cards, rows, projection, days=days, truncated=truncated)


def _timeline_view(pid, who, now, cards, rows, projection, *, days: int = 1, truncated: bool = False):
    """只投影调度器选中的槽位与时段。输出白名单不携带尝试、任务或租约标识。"""
    lanes: dict[str, dict] = {}
    items: list[dict] = []
    full = _can_view_all_jobs(pid, who)

    def lane(hid, accel, state, deadline=None, virtual_id=None):
        key = virtual_id or hid
        if key not in lanes:
            lanes[key] = dict(id=key, host_id=hid, label=hid or f"预计槽位 {len(lanes) + 1}",
                              accel=accel or "", state=state, card_deadline=deadline, is_virtual=not hid)
        row = lanes[key]
        if state == "running":
            row["state"] = state
        if row["card_deadline"] is None and deadline is not None:
            row["card_deadline"] = deadline
        if not row["accel"] and accel:
            row["accel"] = accel
        return row

    def block(row, kind, lo, hi, owner, project, job, switch=None, over=False):
        mine = bool(owner and owner.lower() == who.name.lower())
        visible = full or mine
        items.append(dict(id=f"{kind}-{len(items)}", lane_id=row["id"], kind=kind, start_ts=lo, end_ts=hi,
                          owner=owner or "", project=(project or "") if visible else "", job=(job or "") if visible else "",
                          accel=row["accel"], est_switch_ts=switch if visible else None, over_budget=bool(over and visible),
                          is_mine=mine, redacted=not visible))

    for i, card in enumerate(cards):
        if card["state"] not in WARM_CARD_ACTIVE_STATES:
            continue
        hid = card.get("host_id") or ""
        state = "idle" if card["state"] == "warm_idle" else "running"
        lane(hid, card.get("accel"), state if hid else "planned", card.get("card_deadline"), None if hid else f"pending:{i}")

    for hid, kind, lo, hi, owner, project, job, aid, raw in rows:
        if not hid:
            continue
        meta = _json_loads_dict(raw)
        if kind == "stopping":
            kind = "running"
        row = lane(hid, meta.get("accel"), "running" if kind == "running" else "ended")
        if kind == "running":
            hi = projection.get("ends", {}).get(aid, now)
        block(row, kind, lo, hi, owner, project, job, over=meta.get("budget_stopped"))

    for job in projection.get("queued", ()):
        if job["est_start_ts"] is None:
            continue
        hid = job["est_slot_host_id"] or ""
        row = lane(hid, job["est_accel"], "planned", job["_slot_deadline"],
                   None if hid else f"planned:{job['_slot_index']}")
        block(row, "queued", job["est_start_ts"], job["_slot_end"], job["submitted_by"], job["project"],
              job["job_name"], job.get("est_switch_ts"), job.get("budget_ddl"))
    end = max([now] + [r["card_deadline"] or now for r in lanes.values()] + [r["end_ts"] for r in items])
    return dict(now=now, win_start=_timeline_start(now, days), win_end=end, days=days, truncated=truncated,
                lanes=list(lanes.values()), items=items)


FAIR_STATE_MIN_CU = 1.0


def _member_shares(rows: list[dict], pool: Mapping[str, Any]) -> None:
    entries = {r["user"]: (pool["member_cu_7d"][r["user"]], pool["member_weights"][r["user"]]) for r in rows}
    ranks = WP.fair_ranks(entries)
    total = sum(cu for cu, _ in entries.values())
    weights = sum(w for _, w in entries.values())
    for row in rows:
        user = row["user"]
        cu, weight = entries[user]
        due, actual = weight / weights, cu / total if total else 0.0
        state = "ok"
        if ranks and total >= FAIR_STATE_MIN_CU:
            if actual > due * 1.15:
                state = "over"
            elif actual < due * 0.85:
                state = "under"
        row.update(weight=weight, cu_7d=cu, member_cu_limit=pool.get("member_cu_limit"),
                   due_share=due, actual_share=actual, fair_rank=ranks.get(user), fair_state=state)


COLAB_SERIES_RANGES: dict[str, tuple[int, int]] = {
    "24h": (24, 3600),
    "7d": (28, 6 * 3600),
    "30d": (30, 86400),
}
_COLAB_ACCEL_VRAM_GIB = {
    alias: float(spec["vram_gb"])
    for name, spec in COLAB_ACCEL_SPECS.items() if spec["type"] == "GPU"
    for alias in (name, spec.get("model")) if alias
}


def _infer_vram_total_gib(rec: Mapping[str, Any]) -> float | None:
    """按 usage 记录的显式总量或卡型推算单卡显存容量（GiB），用于显存峰值百分比兜底。"""
    vtot = rec.get("vram_total")
    if isinstance(vtot, (int, float)) and not isinstance(vtot, bool) and float(vtot) > 0:
        return float(vtot)
    models = rec.get("gpu_models")
    for model in [rec.get("accel"), *(models if isinstance(models, list) else [])]:
        up = str(model or "").upper()
        if "A100" in up and "80" in up:
            return 80.0
        if "V100" in up:  # 历史型号，不在可申请列表中。
            return 16.0
        for k, v in _COLAB_ACCEL_VRAM_GIB.items():
            if k in up:
                return v
    return None


def _subtract_spans(
    spans: Sequence[tuple[float, float]],
    exclude: Sequence[tuple[float, float]],
) -> list[tuple[float, float]]:
    """将 spans 合并后扣除 exclude 区间，避免受管热卡同时出现于 usage/ephemeral 记录时双算。"""
    base = _merge_spans(spans)
    excl = _merge_spans(exclude)
    if not base or not excl:
        return base
    out: list[tuple[float, float]] = []
    for a, b in base:
        cur = a
        for ea, eb in excl:
            if eb <= cur:
                continue
            if ea >= b:
                break
            if ea > cur:
                out.append((cur, ea))
            cur = max(cur, eb)
            if cur >= b:
                break
        if cur < b:
            out.append((cur, b))
    return out


_SeriesSpans = Dict[str, List[Tuple[float, float]]]


def _pool_manual_colab_recs(
    owner: str, start: float, now: float, excluded: _SeriesSpans,
) -> tuple[dict[str, dict], dict[str, tuple[float, float]]]:
    """手工实例只用实际存续窗，排除不属于本池的实例时段。"""
    from .. import ephemeral as EP
    from .. import users as U

    pid = ownership.colab_pool_id(owner)
    leases = active_pool_hosts_map(t=now)
    matched = {}
    spans = {}
    for rec in EP._load_all_cached():
        hid = rec["host_id"]
        lo = rec.get("started_at") or rec.get("first_seen") or start
        hi = now if rec.get("state") == "online" else rec.get("down_at") or rec.get("last_seen") or lo
        if hi < start or lo > now:
            continue
        lease = ownership.matching_lease(rec, leases)
        if not ownership.is_colab_instance(rec, lease) or ownership.instance_pool(rec, lease, U.owner_of) != pid:
            excluded.setdefault(hid, []).append((lo, hi))
            continue
        matched[hid] = rec
        spans[hid] = (max(start, lo), min(now, hi))
    return matched, spans


def _pool_gpu_sources(
    owner: str, start: float, now: float, managed: list[tuple[Any, ...]], foreign: list[tuple[Any, ...]],
) -> tuple[dict[str, list[tuple[float, float, float]]], _SeriesSpans, dict[str, dict], list[tuple[str, dict]], _SeriesSpans]:
    """时长、主机采样、任务用量和实时兜底共用同一归属。优先按执行记录计时，独立租约和手工任务仅补缺口。"""
    from .. import ephemeral as EP
    from .. import users as U

    blocked_cpu: _SeriesSpans = {}
    for hid, lo, hi in foreign:
        blocked_cpu.setdefault(hid, []).append((lo, hi))
    recs, rec_windows = _pool_manual_colab_recs(owner, start, now, blocked_cpu)
    # CPU 和内存覆盖全部实例，GPU 时长与利用率另排除纯 CPU 时段。
    cpu_windows: _SeriesSpans = {hid: [span] for hid, span in rec_windows.items()}
    excluded = {hid: list(spans) for hid, spans in blocked_cpu.items()}
    for hid, rec in recs.items():
        if _is_cpu_only_hints(rec):
            excluded.setdefault(hid, []).append(rec_windows.pop(hid))
    windows: _SeriesSpans = {}
    by_user: dict[str, list[tuple[float, float, float]]] = {}
    shared = {}
    attempts: dict[str, tuple[str, float, float]] = {}
    occupied: _SeriesSpans = {}
    for lo, hi, user, meta, lease_meta, hints, hid, aid, iid in managed:
        hi = min(now, hi) if hi is not None else now
        lo = max(start, lo)
        if hid:
            cpu_windows.setdefault(hid, []).append((lo, hi))
        if any(_is_cpu_only_hints(_json_loads_dict(x)) for x in (meta, lease_meta, hints)):
            excluded.setdefault(hid, []).append((lo, hi))
            continue
        if aid:
            attempts[aid] = (hid, lo, hi)
        if hid:
            windows.setdefault(hid, []).append((lo, hi))
        # 没有物理主机的历史尝试按自身身份计时，不能互相抵消。
        seen = occupied.setdefault(hid, []) if hid else []
        if hi <= lo:
            continue
        info = _json_loads_dict(meta)
        if aid and info.get("shared"):
            shared.setdefault((hid, iid), []).append((lo, hi, user or owner, _slot_vram(info)))
            seen.append((lo, hi))
            continue
        spans = by_user.setdefault(user or owner, [])
        # SQL 各自按开始时间排序。连续复用同一热卡时直接追加，仅重叠或补旧租约才需扣减。
        if not seen or lo >= seen[-1][1]:
            spans.append((lo, hi, 1.0))
            seen.append((lo, hi))
        else:
            spans.extend((a, b, 1.0) for a, b in _subtract_spans([(lo, hi)], seen))
            occupied[hid] = _merge_spans([*seen, (lo, hi)])

    for (hid, _), rows in shared.items():
        occupied[hid] = _merge_spans(occupied[hid])
        for lo, hi, user, seconds, _ in _vm_segments(rows):
            by_user.setdefault(user, []).append((lo, hi, seconds / (hi - lo)))

    manual: _SeriesSpans = {}
    for hid, (lo, hi) in rec_windows.items():
        rec = recs[hid]
        windows.setdefault(hid, []).append((lo, hi))
        for job in rec.get("jobs") or []:
            if job.get("status") != "running" or job.get("attempt_id") or _is_cpu_only_hints(job):
                continue
            if job.get("start_ts") is not None:
                manual.setdefault(hid, []).append((max(lo, job["start_ts"]), hi))

    usage: list[tuple[str, dict]] = []
    project_owners: dict[str, str | None] = {}
    for hid, row in DB.query_usage(ephemeral_only=True, since_t=start):
        t = row["t"] if row.get("t") is not None else row["t1"]
        if t > now or any(a <= t <= b for a, b in excluded.get(hid, ())):
            continue
        # 推模式未报卡号时 ngpu 由空卡号列表推得 0，优先采用实例明确上报的卡型。
        inferred_zero = row.get("queue") == EP.EPHEMERAL_QUEUE and row.get("accel") and row.get("g") == [] and row.get("ngpu") == 0
        if _is_cpu_only_hints(dict(row, ngpu=None) if inferred_zero else row):
            continue
        aid = DB.row_attempt_id(row)
        if aid:
            att = attempts.get(aid)
            if att and att[0] == hid and att[1] <= t <= att[2]:
                usage.append((hid, row))
            continue
        proj = row.get("p", row.get("project"))
        lo = max(start, row["s"] if row.get("s") is not None else row["t0"])
        if hid in rec_windows and rec_windows[hid][0] <= t <= rec_windows[hid][1]:
            if proj != recs[hid].get("project"):
                continue
            lo = max(lo, rec_windows[hid][0])
        elif any(a <= t <= b for a, b in occupied.get(hid, ())):
            # 旧用量无执行编号，受管区间已有精确计时，只补利用率。
            usage.append((hid, row))
            continue
        else:
            # 实例记录先于 30 天用量清理，按项目主人恢复旧的手工任务。
            if hid in occupied or not proj or not ownership.is_colab_instance(dict(row, host_id=hid)):
                continue
            if proj not in project_owners:
                project_owners[proj] = U.owner_of(proj)
            if (project_owners[proj] or "").lower() != owner.lower():
                continue
        manual.setdefault(hid, []).append((lo, t))
        usage.append((hid, row))

    for hid, spans in manual.items():
        by_user.setdefault(owner, []).extend((a, b, 1.0) for a, b in _subtract_spans(spans, [*occupied.get(hid, ()), *excluded.get(hid, ())]))
    for hid, blocked in excluded.items():
        if hid in windows:
            windows[hid] = _subtract_spans(windows[hid], blocked)
    for hid, spans in cpu_windows.items():
        if hid in blocked_cpu:
            cpu_windows[hid] = _subtract_spans(spans, blocked_cpu[hid])
        elif len(spans) > 1:
            cpu_windows[hid] = _merge_spans(spans)
    return by_user, windows, recs, usage, cpu_windows


def _pool_series_gpu_vram(
    start: float, now: float, step_s: int, n_slots: int,
    windows: _SeriesSpans, recs: dict[str, dict], usage: list[tuple[str, dict]], cpu_windows: _SeriesSpans,
) -> tuple[list[float | None], list[float | None], dict, dict]:
    """每台主机每时段按指标独立选取曲线、用量或快照，先按主机平均，避免密集上报挤占其他实例的权重。"""
    samples: dict[tuple[str, int, str], tuple[int, list[float]]] = {}

    def add(hid: str, t: float, metric: str, val: float | None, priority: int) -> None:
        if val is None or not WP._fin(val) or not start <= t <= now:
            return
        idx = int((t - start) // step_s)
        rank, values = samples.setdefault((hid, idx, metric), (priority, []))
        if rank == priority:
            values.append(max(0.0, min(100.0, val)))

    def in_window(hid: str, t: float) -> bool:
        return any(a <= t <= b for a, b in windows.get(hid, ()))

    sdir = state_dir() / "series"
    scoped: dict[str, list[dict]] = {}
    for hid in sorted(cpu_windows):
        scoped[hid] = []
        for row in read_rows_since(sdir / f"{hid}.jsonl", start, ts_key="t"):
            t = row.get("t")
            if t is None or t > now or not any(a <= t <= b for a, b in cpu_windows[hid]):
                continue
            scoped[hid].append({k: row.get(k) for k in ("t", "cpu", "cpu_cap", "anon", "mem", "lim")})
            if not in_window(hid, t):
                continue
            for g in row.get("gpu") or ():
                if len(g) < 3:
                    continue
                add(hid, t, "gpu", g[3] if len(g) > 3 and g[3] is not None else g[2], 1)
                if g[0] is not None and g[1]:
                    add(hid, t, "vram", 100 * g[0] / g[1], 1)

    for hid, row in usage:
        t = row["t"] if row.get("t") is not None else row["t1"]
        add(hid, t, "gpu", row.get("u") if row.get("u") is not None else row.get("gpu_util"), 2)
        pct = row.get("vram_pct")
        if pct is None and row.get("vram_peak") is not None:
            total = _infer_vram_total_gib(row)
            if total:
                pct = 100 * row["vram_peak"] / (total * 1024)
        add(hid, t, "vram", pct, 2)

    for hid, rec in recs.items():
        t = rec.get("last_seen")
        if t is None or not in_window(hid, t):
            continue
        for gpu in rec.get("gpus") or ():
            add(hid, t, "gpu", gpu.get("util"), 3)
            if gpu.get("mem_total") and gpu.get("mem_used") is not None:
                add(hid, t, "vram", 100 * gpu["mem_used"] / gpu["mem_total"], 3)

    def means(metric: str) -> list[float | None]:
        slots: list[list[float]] = [[] for _ in range(n_slots)]
        for (_, idx, name), (_, values) in samples.items():
            if metric == name:
                slots[idx].append(sum(values) / len(values))
        return [round(sum(v) / len(v), 1) if v else None for v in slots]

    from ..pool import _aggregate_pool_metrics
    hosts = {hid: {"status": {"info": {"nproc": rec.get("cpu_count")}}} for hid, rec in recs.items()}
    metrics, summary, _, _ = _aggregate_pool_metrics(
        list(scoped), hosts, int(start), now, step_s, n_slots,
        [int(start) + i * step_s for i in range(n_slots)], scoped_rows=scoped)
    return means("gpu"), means("vram"), metrics, summary


def _load_series_rows(
    pid: str,
    now: float,
    start_ts: float,
) -> tuple[list[str], list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    members: list[str] = []
    led_rows: list[tuple[Any, ...]] = []
    att_rows: list[tuple[Any, ...]] = []
    lease_rows: list[tuple[Any, ...]] = []
    foreign: list[tuple[Any, ...]] = []
    with DB.colab_read_conn() as conn:
        if conn is not None:
            m_rows = conn.execute(
                "SELECT user FROM colab_pool_members WHERE pool_id = ? "
                "ORDER BY CASE WHEN role='owner' THEN 0 ELSE 1 END, LOWER(user) ASC",
                (pid,),
            ).fetchall()
            members = [str(r[0]) for r in m_rows]
            led_rows = conn.execute(
                "SELECT t0, t1, user, cu FROM colab_cu_ledger "
                "WHERE pool_id = ? AND t1 >= ? AND t0 <= ? ORDER BY t0, t1, id",
                (pid, start_ts, now),
            ).fetchall()
            att_rows = conn.execute(
                "SELECT a.start_ts, a.end_ts, a.submitted_by, a.meta_json, "
                "(SELECT l.meta_json FROM colab_leases l WHERE l.pool_id = a.pool_id AND l.attempt_id = a.attempt_id "
                "ORDER BY l.heartbeat_at DESC, l.acquired_at DESC, l.lease_id DESC LIMIT 1), "
                "j.hints_json, a.host_id, a.attempt_id, a.instance_id "
                "FROM colab_attempts a LEFT JOIN colab_jobs j ON j.job_id = a.job_id "
                "WHERE a.pool_id = ? AND a.start_ts <= ? AND (a.end_ts IS NULL OR a.end_ts >= ?) "
                "ORDER BY a.start_ts, a.attempt_id",
                (pid, now, start_ts),
            ).fetchall()
            lease_rows = conn.execute(
                "SELECT acquired_at, COALESCE(released_at, CASE WHEN state='active' THEN expires_at END), "
                "holder, meta_json, NULL, NULL, host_id, NULL, instance_id FROM colab_leases "
                "WHERE pool_id = ? AND (attempt_id IS NULL OR attempt_id = '') "
                "AND acquired_at <= ? AND (released_at IS NULL OR released_at >= ?) ORDER BY acquired_at, lease_id",
                (pid, now, start_ts),
            ).fetchall()
            foreign = conn.execute(
                "SELECT host_id, acquired_at, COALESCE(released_at, ?) FROM colab_leases "
                "WHERE pool_id != ? AND acquired_at <= ? AND (released_at IS NULL OR released_at >= ?) "
                "UNION ALL SELECT host_id, start_ts, COALESCE(end_ts, ?) FROM colab_attempts "
                "WHERE pool_id != ? AND start_ts <= ? AND (end_ts IS NULL OR end_ts >= ?)",
                (now, pid, now, start_ts, now, pid, now, start_ts),
            ).fetchall()
    return members, led_rows, att_rows, lease_rows, foreign


def colab_pool_series(
    pool_id: str,
    *,
    who: Actor | str | None = None,
    range_key: str = "24h",
    t: float | None = None,
) -> dict[str, Any]:
    """按需聚合 Colab 池 24h/7d/30d 历史趋势（按人 CU、总 CU、GPU、显存、CPU 和内存，严格按池成员鉴权）。"""
    ensure_migrated()
    if range_key not in COLAB_SERIES_RANGES:
        raise ColabPoolError(400, "range 参数仅支持 24h、7d 或 30d")
    pid = need_pool_read(pool_id, who)
    n_slots, step_s = COLAB_SERIES_RANGES[range_key]
    now = util.now() if t is None else float(t)
    tz_off = WP.local_tz_offset(now)
    end_ts = float(((now + tz_off) // step_s + 1) * step_s - tz_off)
    start_ts = end_ts - n_slots * step_s
    ts_list = [start_ts + i * step_s for i in range(n_slots)]

    members, led_rows, att_rows, lease_rows, foreign = _load_series_rows(pid, now, start_ts)
    owner = colab_pool_owner(pid) or ""
    if owner and owner.lower() not in {m.lower() for m in members}:
        members.insert(0, owner)
    member_low_map = {m.lower(): m for m in members}
    user_cu: dict[str, list[float]] = {m: [0.0] * n_slots for m in members}
    user_gh: dict[str, list[float]] = {m: [0.0] * n_slots for m in members}
    cu_tot = [0.0] * n_slots
    has_cu_slot = [False] * n_slots

    for r_t0, r_t1, r_u, r_cu in led_rows:
        t0, t1, cu_v = float(r_t0 or 0.0), float(r_t1 or 0.0), float(r_cu or 0.0)
        if cu_v <= 0 and t1 <= t0:
            continue
        raw_u = str(r_u or owner or "外部")
        uname = member_low_map.get(raw_u.lower(), raw_u)
        if uname not in user_cu:
            user_cu[uname] = [0.0] * n_slots
            user_gh[uname] = [0.0] * n_slots
        span = t1 - t0
        i0 = max(0, int((t0 - start_ts) // step_s))
        i1 = min(n_slots - 1, int((max(t0, t1) - start_ts) // step_s))
        for i in range(i0, i1 + 1):
            b0, b1 = ts_list[i], ts_list[i] + step_s
            ov = _overlap_s(t0, min(now, t1), b0, b1) if t1 > t0 else (1.0 if b0 <= t0 < b1 else 0.0)
            if ov <= 0:
                continue
            frac = min(1.0, ov / span) if t1 > t0 else 1.0
            part_cu = cu_v * frac
            user_cu[uname][i] += part_cu
            cu_tot[i] += part_cu
            has_cu_slot[i] = True

    by_user, windows, recs, usage, cpu_windows = _pool_gpu_sources(owner, start_ts, now, att_rows + lease_rows, foreign)
    for user, spans in by_user.items():
        uname = member_low_map.get(user.lower(), user)
        user_cu.setdefault(uname, [0.0] * n_slots)
        hours = user_gh.setdefault(uname, [0.0] * n_slots)
        for lo, hi, share in spans:
            first = int((lo - start_ts) // step_s)
            last = int((hi - start_ts) // step_s)
            for i in range(first, last + 1):
                hours[i] += share * _overlap_s(lo, hi, ts_list[i], ts_list[i] + step_s) / 3600

    gpu_vals, vram_vals, metrics, summary = _pool_series_gpu_vram(
        start_ts, now, step_s, n_slots, windows, recs, usage, cpu_windows)
    cu_vals: list[float | None] = [round(cu_tot[i], 3) if has_cu_slot[i] else None for i in range(n_slots)]

    mem_series: list[dict[str, Any]] = []
    for uname, arr in user_cu.items():
        tot_u = round(sum(arr), 3)
        tot_gh = round(sum(user_gh[uname]), 2)
        in_pool = uname.lower() in member_low_map
        if tot_u > 0 or tot_gh > 0 or in_pool:
            mem_series.append({
                "key": uname,
                "label": uname,
                "in_pool": in_pool,
                "cu": [round(v, 3) for v in arr],
                "gpu_h": [round(v, 3) for v in user_gh[uname]],
                "total_cu": tot_u,
                "total_gpu_h": tot_gh,
            })
    mem_series.sort(key=lambda x: (-x["total_cu"], 0 if x["in_pool"] else 1, x["label"].lower()))

    return _series_view(pid, range_key, step_s, ts_list, now, mem_series, cu_vals, sum(cu_tot),
                        gpu_vals, vram_vals, metrics, summary)


def _series_view(pid, range_key, step_s, ts_list, now, mem_series, cu_vals, total, gpu_vals, vram_vals, metrics, summary):
    for key in ("cpu", "mem"):
        summary[key]["peak_abs"] = summary[key]["peak_used"]

    def _agg(vals: list[float | None]) -> tuple[float | None, float | None, float | None]:
        valid = [(i, v) for i, v in enumerate(vals) if v is not None]
        if not valid:
            return None, None, None
        avg = round(sum(v for _, v in valid) / len(valid), 2)
        pk_i, pk_v = max(valid, key=lambda x: x[1])
        return avg, round(pk_v, 2), ts_list[pk_i]

    cu_avg, cu_pk, cu_pk_ts = _agg(cu_vals)
    g_avg, g_pk, g_pk_ts = _agg(gpu_vals)
    v_avg, v_pk, v_pk_ts = _agg(vram_vals)
    covered = sum(any(v is not None for v in bucket) for bucket in zip(
        cu_vals, gpu_vals, vram_vals, metrics["cpu_used"], metrics["mem_used"]))
    return {
        "pool_id": pid,
        "range": range_key,
        "bucket_s": step_s,
        "start": ts_list[0],
        "end": now,
        "covered_buckets": covered,
        "ts": ts_list,
        "members": mem_series,
        "metrics": {
            **{k: v for k, v in metrics.items() if k.startswith(("cpu_", "mem_"))},
            "cu": cu_vals,
            "gpu": gpu_vals,
            "vram_pct": vram_vals,
        },
        "summary": {
            "cpu": summary["cpu"], "mem": summary["mem"],
            "cu": {"total": round(total, 3), "avg": cu_avg, "peak": cu_pk, "peak_ts": cu_pk_ts},
            "gpu": {"avg": g_avg, "peak": g_pk, "peak_ts": g_pk_ts},
            "vram": {"avg_pct": v_avg, "peak_pct": v_pk, "peak_ts": v_pk_ts},
        },
    }


def pool_queue(pool_id: str, who: Actor, offset: int, limit: int) -> dict:
    pid = need_pool_read(pool_id, who)
    pool = get_pool(pid, default_if_missing=is_owner(pid, who), for_viewer=who)
    if pool is None:
        raise ColabPoolError(403, "无权查看此池")
    attach_pool_waiting([pool], who, offset=offset, limit=limit)
    items, total = pool["waiting"], pool["waiting_total"]
    return dict(items=items, total=total, offset=offset, limit=limit, has_more=offset + len(items) < total)


def attach_pool_waiting(pools: list[dict[str, Any]], who: Actor, *, offset: int = 0, limit: int = 50) -> None:
    """为列表和详情补齐动作与排队预览，原始供给状态仅在服务端使用。"""
    from .. import agent
    now = util.now()
    online = _live_budget_rates(now)[0] if any(p["job_counts"]["queued"] for p in pools) else {}
    with DB.colab_read_conn() as conn:
        for pool in pools:
            pid = pool["pool_id"]
            row = _provider_row(conn, pid) if conn is not None else None
            grab = _norm_colab_grab(_json_loads_dict(row[0] if row else "{}").get("grab"))
            pool.update(_project_actions(conn, pid, who, grab, agent.provider_status(pid, t=now), now,
                                         pool["host_summary"]["manual_sessions"], pool))
            pool["waiting"], pool["waiting_total"], _ = _pool_waiting_preview(
                conn, pid, pool["label"], grab, viewer=who, pool=pool, now=now, online=online, offset=offset, limit=limit,
            )


def _can_view_all_jobs(pid: str, viewer: Actor | str | None) -> bool:
    """判定查看者是否可查看该 Colab 池内全部成员的任务详情（管理员只读排障，普通池主仍须遵守项目隔离）。"""
    return viewer is None or getattr(viewer, "role", None) == "admin"


def _fold_grab_history(grab):
    # 脱敏会删掉作业号，必须先按作业折叠。
    active, history = split_history(grab, GRAB_TERMINAL)
    for task in active:
        reason = task.get("wait_reason")
        if task.get("status") == "waiting" and reason in WAIT_NOTES:
            # 已尝试过的档位保留具体回执和解冷时长。
            if reason != "tier_blocked" or not (_try_count(task) and task.get("last_note")):
                task["last_note"] = WAIT_NOTES[reason]
    grab["tasks"] = active + history
    return history


def _cancel_summary(card):
    card.update(_cancel_preview(card))
    for key in ("cancel_progress", "cancel_prepare", "append_cancel", "cancel_guard"):
        card.pop(key, None)


def _hide_other_jobs(cards: list[dict[str, Any]], grab: Mapping[str, Any], viewer: str,
                     attempts: Mapping[str, Mapping[str, Any]] | None = None,
                     *, hide_others: bool = True, provider: bool = False) -> None:
    for task in grab["tasks"]:
        conflict = task.get("last_reason") in CREATE_CONFLICTS
        if hide_others and str(task.get("submitted_by") or "").lower() != viewer.lower():
            system_note = provider and (conflict or (not task.get("submitted_by") and grab.get("lease_frozen")))
            for key in ("job_id", "attempt_id", "job_name", "project", "jobs_name", "last_err", "last_note", "reason", "target_block_reason",
                        "wait_reason", "old_rank", "new_rank", "keep", "max_c", "occupied"):
                if key != "last_note" or not system_note:
                    task.pop(key, None)
        if not provider:
            attempt = task.get("attempt") or {}
            for key in ("baseline_endpoints", "baseline_at", "manual_endpoint", "manual_accel"):
                attempt.pop(key, None)
            if conflict:
                task["last_note"] = _SHARED_CONFLICT_NOTE
    for card in cards:
        _cancel_summary(card)
        submitter = _card_submitter(card, attempts)
        if submitter:
            card["submitted_by"] = submitter
        for item in [card, *card.get("slots", [])]:
            for key in (() if provider else (*RESCUE_KEYS, "endpoint", "release_alerted", "last_stop_error", "origin_op_id", "guard_state", "result_state", "guard_version",
                        "drive_stage", "drive_verified", "sync_mode", "delivery_until", "cancel_prepare", "append_cancel", "cancel_progress", "cancel_guard",
                        "start_op_payload", "start_requests", "start_binding", "pending_job", "cleaned_attempt_id",
                        "last_cleanup", "previous_lease_id", "vm_init_attempt_id", "prepared_launch", "launch_claimed", "sync_protocol", "isolation_protocol", "isolation_gen", "rescue_owner")):
                item.pop(key, None)
            if hide_others:
                owner = submitter if item is card else item.get("owner")
                if not owner or owner.lower() != viewer.lower():
                    for key in ("start_op_payload", "start_requests", "start_binding", "pending_job", "prepared_launch",
                                "lifetime_warning", "budget_block_reason", "attempt_id", "job_id", "progress", "reset_attempt_id", "lease_id",
                                "reset_lease_id", "last_err", "last_note", "release_reason", "reconcile_reason", "last_launch_error"):
                        if key != "release_reason" or owner or not provider:
                            item.pop(key, None)
                    for key in ("project", "jobs_name", "job_name", "current_project", "current_jobs", "current_job"):
                        if item is card or key in item:
                            item[key] = None


def _overview_provider_state(conn: sqlite3.Connection | None, pool: Mapping[str, Any], is_own: bool) -> dict[str, Any]:
    """完整状态仅在服务端用于计算共享摘要，成员的池对象不含订阅和原始抢卡记录。"""
    if not is_own and conn is not None:
        row = _provider_row(conn, pool["pool_id"])
        if row:
            return _json_loads_dict(row[0])
    return dict(pool.get("provider_state") or {})


def _overview_owner_fields(item, p, raw_ps, lots, next_lot, pre_open):
    """仅池主可见的订阅、批次和已脱敏的个人 Drive 额度。"""
    item.update(
        pending_invites_count=int(p.get("pending_invites_count") or 0),
        revocations_count=int(p.get("revocations_count") or 0),
        has_custom_config=bool(p.get("has_custom_config")),
    )
    item["lots"] = lots
    item["next_lot"] = next_lot
    item["pre_open"] = pre_open
    if isinstance(raw_ps.get("subscription"), Mapping):
        item["subscription"] = dict(raw_ps["subscription"])
    if isinstance(raw_ps.get("drive"), Mapping):
        item["drive"] = dict(raw_ps["drive"])


def _overview_pool_fields(p, is_own, raw_ps, hsum) -> dict[str, Any]:
    """总览中可见的池配置、成员与队列摘要。"""
    eff_req_drive = _pool_requires_drive_sync_from_ps({**raw_ps, **hsum["provider_info"]})
    raw_req_drive = raw_ps.get("require_drive_sync") if isinstance(raw_ps.get("require_drive_sync"), bool) else None
    return {
        "pool_id": p["pool_id"],
        "owner": p["owner"],
        "role": p["role"],
        "label": p["label"],
        "members": p["members"],
        "member_weights": p["member_weights"],
        "member_cu_7d": p["member_cu_7d"],
        "members_ver": p.get("members_ver", 1),
        "shared": p["shared"],
        "is_owner": is_own,
        **_concurrency_summary(p["max_concurrent"], p),
        **{k: p[k] for k in ("effective_targets", "accel_specs", "gpu_order", "high_mem")},
        **{k: p[k] for k in (*POOL_CU_LIMITS, "default_timeout_min", "default_max_cu")},
        "idle_release_s": p["idle_release_s"],
        "require_drive_sync": raw_req_drive,
        "effective_require_drive_sync": eff_req_drive,
        "queues_count": p["queues_count"],
        "job_counts": p["job_counts"],
        "active_leases": p["active_leases"],
        "public_policy": p["public_policy"],
        "public_submissions": p["public_submissions"],
        "drive_summary": p["drive_summary"],
        "drive_storage": p["drive_storage"],
        "cu_summary": p.get("cu_summary"),
    }


def _pool_schedule_preview(conn, p, who, now, grab, ep_by_hid, obs_rates_by_accel, specs, snap_hosts, histories=None, provider_state=None,
                           *, pause_at=None):
    """总览与单池历史共用同一份排队推演和热卡视图。"""
    pid = p["pool_id"]
    is_own = is_owner(pid, who)
    pool_obs = _pool_observed_cu_rates_in_conn(conn, pid, obs_rates_by_accel)
    projection: dict = {}
    waiting, waiting_total, queued_by_user = _pool_waiting_preview(
        conn, pid, p["label"], grab, viewer=who, pool=p, now=now, online=ep_by_hid, pool_obs=pool_obs, specs=specs, timeline=projection,
        histories=histories, provider_state=provider_state, pause_at=pause_at)
    warm_cards = _pool_warm_cards_preview(
        conn, pid, grab,
        now=now,
        default_timeout_min=p.get("default_timeout_min"),
        default_max_cu=p.get("default_max_cu"),
        idle_release_s=p.get("idle_release_s"),
        ep_by_hid=ep_by_hid, snap_hosts=snap_hosts,
        pool_obs=pool_obs, spec_rates=specs, is_owner_view=is_own)
    return waiting, waiting_total, queued_by_user, warm_cards, projection, pool_obs


def pool_timeline(pool_id: str, who: Actor, snap: dict, days: int = 1) -> dict:
    from .. import users as U
    pid = need_pool_read(pool_id, who)
    now = U._occ_now(snap) if "generated" in snap else int(util.now() // 10) * 10
    own = is_owner(pid, who)
    pool = get_pool(pid, default_if_missing=own, for_viewer=who, t=now)
    if pool is None:
        raise ColabPoolError(403, "无权查看此池")
    hosts = _timeline_hosts(snap)
    online, rates = _live_budget_rates(now)
    specs = budgets.spec_cu_rates(now)
    with DB.colab_read_conn() as conn:
        grab = _norm_colab_grab(_overview_provider_state(conn, pool, own).get("grab"))
        _, _, _, cards, projection, _ = _pool_schedule_preview(conn, pool, who, now, grab, online, rates, specs, hosts)
        return _pool_timeline(conn, pid, who, now, cards, projection, days=days, limit=1500)


def _timeline_hosts(snap):
    return {h["id"]: h for h in snap.get("hosts") or () if h.get("id") and h.get("instance_id")}


def overview_pools_for_user(who: Actor, *, snap: dict | None = None, live_at: float | None = None) -> list[dict[str, Any]]:
    """供 users.view 投影到 /overview.json 的 colab_pools 列表（严格仅本人所属池，绝不向非池主泄露订阅与个人明细）。"""
    from .. import ephemeral as EP
    from .. import users as U
    # 同一快照跨凭据重建时，排队时长、推演和时间线须共用采集时刻。
    now = U._occ_now(snap) if snap is not None else util.now()
    # 实时总览复核此刻的供给与租约，离线快照按原采集时间重放。
    current = now if live_at is None else live_at
    states: dict = {}
    pools = _list_pools_for_user(who, include_ledger=True, t=current, overview_states=states)
    snap_hosts = _timeline_hosts(snapshot() if snap is None else snap) if pools else {}
    ep_recs = EP._load_all_cached()
    ep_by_hid, obs_rates_by_accel = _live_budget_rates(current, ep_recs)
    specs = budgets.spec_cu_rates(now) if pools else {}
    lease_map = active_pool_hosts_map(t=current)
    out: list[dict[str, Any]] = []
    with DB.colab_read_conn() as conn:
        histories = packing_histories(conn, [p["pool_id"] for p in pools if p["job_counts"]["queued"]], now)
        for p in pools:
            pid = p["pool_id"]
            is_own = is_owner(pid, who)
            raw_ps, grab, status = states[pid]
            hsum = p["host_summary"]
            manual = hsum.get("manual_sessions", [])
            waiting, waiting_total, queued_by_user, warm_cards, projection, pool_obs = _pool_schedule_preview(
                conn, p, who, now, grab, ep_by_hid, obs_rates_by_accel, specs, snap_hosts, histories, raw_ps, pause_at=current)
            eff_targets = p["effective_targets"]
            grab["next_check_at"] = _visible_next_check(conn, pid, grab, eff_targets, current, p["max_concurrent"], hsum["provider_online"])
            controls = _project_actions(conn, pid, who, grab, status, current, manual, p,
                                        cards=warm_cards, targets=eff_targets, online=hsum["provider_online"])
            _fold_grab_history(grab)
            if not is_own or not _can_view_all_jobs(pid, who):
                _hide_other_jobs(warm_cards, grab, who.name, hide_others=not _can_view_all_jobs(pid, who), provider=is_own)
            _project_stops(conn, pid, who, grab, warm_cards)
            _card_admission(conn, p, raw_ps, warm_cards, now)
            grab["tasks"] = _ordered_intents(grab["tasks"], waiting)
            prov_on = bool(hsum["provider_online"])
            grab_att = _grab_attention_view(grab, now=now, provider_online=prov_on, is_owner=is_own)
            grab_prog = _grab_progress_view(grab, eff_targets, now, provider_online=prov_on)
            if is_own:
                grab_prog["web_guide"] = _web_guide(conn, pid, raw_ps, grab, eff_targets, p["max_concurrent"], now,
                                                    prov_on, hsum["provider_info"]["reconciled"], hsum["provider_frozen"], manual)
            obs = ownership.observe(pid, ep_recs, lease_map, U.owner_of, [])
            warm_hids = {str(wc.get("host_id") or "").strip() for wc in warm_cards if wc.get("host_id")}
            manual_online: list[dict[str, Any]] = []
            for rec in obs.online:
                ehid = str(rec.get("host_id") or "").strip()
                if ehid and ehid not in warm_hids:
                    manual_online.append({
                        "host_id": ehid,
                        "instance_id": rec.get("instance_id"),
                        "metrics": _ep_live_metrics(rec.get("instance_id"), rec, snap_hosts.get(ehid)),
                        "label": rec.get("label") or ehid,
                        "accel": rec.get("accel"),
                        "spec": EP.rec_spec(rec),
                        "cu_rate": _resolve_running_cu_rate(ep_rec=rec, pool_obs_rates=pool_obs, spec_rates=specs)[0],
                        "started_at": rec.get("started_at") or rec.get("first_seen"),
                    })
            lots, next_lot, pre_open = quota.colab_lot_view(raw_ps, now)
            raw_expire_at = raw_ps.get("expire_at")
            item: dict[str, Any] = {
                **_overview_pool_fields(p, is_own, raw_ps, hsum), **controls,
                "balance": raw_ps.get("balance"),
                **_pool_usage_fields(raw_ps, grab, current, owner=is_own, obs=obs),
                "expire_at": raw_expire_at if is_own else None,
                "effective_expire_at": quota.colab_effective_expire_at(next_lot, raw_expire_at, pre_open),
                **{key: hsum.get(key) for key in ("provider_online", "provider_status", "provider_frozen", "lease_frozen")},
                **({key: hsum.get(key) for key in ("stats_health", "managed_unconfirmed", "rescue_count", "rescue_until", "rescue_hard_until", "supply_alert", "guarded_count")} if is_own
                   else ({"supply_block": hsum["supply_block"]} if hsum.get("supply_block") else {})),
                **sharing.capabilities(hsum["provider_info"]),
                "provider_info": hsum["provider_info"] if is_own else {k: v for k, v in hsum["provider_info"].items() if k not in ("colab_cli", "stats_health")},
                "warm_cards_count": hsum["warm_cards_count"],
                "warm_cards": warm_cards,
                "manual_online": manual_online,
                "manual_sessions": manual,
                "adoptable_sessions_count": hsum["adoptable_sessions_count"],
                "adoptable_sessions": hsum.get("adoptable_sessions") or [],
                "grab_summary": hsum["grab_summary"],
                "grab_attention": grab_att,
                "grab_progress": grab_prog,
                "waiting": waiting,
                "waiting_total": waiting_total,
                "member_stats": _pool_member_stats(p, queued_by_user, warm_cards),
                "timeline": _pool_timeline(conn, pid, who, now, warm_cards, projection),
            }
            if U.full_view(who):
                item.update(U.management_fields(p["owner"], U.can_manage_pool(who, pid)))
            if is_own:
                _overview_owner_fields(item, p, raw_ps, lots, next_lot, pre_open)
            out.append(item)
    attach_my_drive(out, who, links=False)
    return out


def viewer_pools_sig(who: Actor | str | None) -> tuple[Any, ...]:
    """查看者池成员版本与队列状态签名（不含余额噪声，供项目快照缓存键与 JobWatch 精准失效，P1-03/04/P2-08）。"""
    from .. import agent, users
    uname = _actor_name(who)
    if not uname or not USER_ID_RE.fullmatch(uname):
        return (DB.colab_queue_sig(), ())
    now = util.now()
    return pool_cache.viewer_sig(DB, uname, users.full_view(who), colab_pool_id(uname), agent.provider_status, sharing, now, project_pauses(now))


def colab_pools_sig(user: str, *, pools: tuple | None = None) -> tuple[Any, ...]:
    """在队列与成员签名上叠加可见池计费、邀请及旧文件。"""
    lf = _find_legacy_file(user) if isinstance(user, str) and USER_ID_RE.fullmatch(user) else None
    if pools is None:
        pools = viewer_pools_sig(user)
    return (pool_cache.balance_sig(DB, user, pools, util.now(), _json_loads_dict), pools, file_sig(lf) if lf is not None else None)


def colab_sig(user: str, *, pools: tuple | None = None) -> tuple:
    """个人 colab_view(user) 依赖状态与 SQLite 版本号的轻量签名（零 flock，供 /overview.json 响应缓存键精确失效，#511/#1169）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return ("invalid",)
    cp_sig = colab_pools_sig(user, pools=pools)
    obs = budgets._observed(user)
    ep_sig = bool(obs.records), obs.ended, len(obs.online)
    if budgets._has_saved_colab(user, DB.db_ident(), cp_sig):
        return ("pool", cp_sig, ep_sig)
    return ("hosts", cp_sig, ep_sig, DB.usage_sig())


def _project_guard(card, pstat):
    card.pop("slot_states", None)
    card.pop("slot_batch", None)
    card.pop("recovery_token", None)
    releasing = card.pop("cancel_release", None)
    progress = card.get("recovery")
    capability = card.pop("recovery_cancel_protocol", 0)
    card["recovery_cancel_protocol"] = int(pstat["online"] and recovery.supports_cancel(pstat)
                                           and (recovery.supports_cancel(progress or {}) or capability == 1))
    protocol = card.pop("recovery_protocol", None)
    card["recovery_ready"] = bool(card.pop("recovery_provider", False) and pstat["online"] and protocol == 1)
    if progress:
        card.update(_recovery_preview(card))
    if releasing or recovery.cancelled(progress):
        card["recovery_ready"] = False
    card["isolation_ready"] = bool(pstat["online"] and isolation_ready(pstat, card))
    card["result_retained"] = bool(card.pop("rescue_owner", None))


def get_pool_host_view(pool_id: str, *, who: Actor | str | None, t: float | None = None) -> dict[str, Any]:
    """返回 Colab 池供给侧与自动抢卡完整脱敏视图（仅池主与授权成员可见，不限成员人数；非成员 403）。"""
    ensure_migrated()
    pid = need_pool_read(pool_id, who)
    now = util.now() if t is None else float(t)
    from .. import agent as AG
    pstat = AG.provider_status(pid, t=now)
    is_own = is_owner(pid, who)
    with DB.colab_read_conn() as conn:
        row = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone() if conn is not None else None
        pstate = _json_loads_dict(row[9]) if row is not None else {}
        grab = _norm_colab_grab(pstate.get("grab"))
        targets = _pool_effective_targets(row, grab)
        public = contributions.view(conn, pid, pstate, None if is_own else _actor_name(who))
        if row:
            grab["next_check_at"] = _visible_next_check(conn, pid, grab, targets, now, row[3], pstat["online"] and pstat["reconciled"])
        cards = [dict(card) for card in grab["warm_cards"].values()]
        attempts = _card_attempts(conn, pid, cards)
        for card in cards:
            if row:
                card["idle_release_s"] = effective_idle_release_s(card, row[8])
            card.update(_slot_summary(card, attempts), card_deadline=card_deadline(card), draining=draining(card, now))
        summary = guard_view(pid, grab, provider_health(pstat, now=now), now=now, is_owner=is_own)
        manual = manual_sessions(pid, grab, pstat, conn=conn, targets=targets, owner=is_own)
        controls = _project_actions(conn, pid, who, grab, pstat, now, manual, public,
                                    cards=cards, targets=targets, online=summary["provider_online"])
        for card in cards:
            _project_guard(card, pstat)
            project_launch_card(card, is_own)
        history_tasks = _fold_grab_history(grab)
        if not is_own or not _can_view_all_jobs(pid, who):
            _hide_other_jobs(cards, grab, _actor_name(who) or "", attempts, hide_others=not _can_view_all_jobs(pid, who), provider=is_own)
        _project_stops(conn, pid, who, grab, cards)
        progress = _grab_progress_view(grab, targets, now, provider_online=summary["provider_online"])
        if is_own:
            summary["stats_health"] = pstat.get("stats_health")
            summary.update(_pool_usage_fields(pstate, grab, now, owner=True, conn=conn, user=colab_pool_owner(pid)))
            progress["web_guide"] = _web_guide(conn, pid, pstate, grab, targets, row[3] if row else 0, now,
                                               summary["provider_online"], pstat["reconciled"], summary["provider_frozen"], manual)
    sessions = pstat.get("sessions") or []
    active_tasks = [x for x in grab["tasks"] if not x["terminal"]]
    history_tasks.sort(key=ended, reverse=True)
    keys = ["online", "reconciled", "last_seen", "age_s", "sessions_complete", "guard_version", "isolation_protocol", "prepare_cancel_protocol", "recovery_cancel_protocol", "drive_available", *sharing.FIELDS]
    if is_own:
        keys.extend(("token", "configured", "host_label", "version", "os", "sessions_ok", "sessions_ambiguous", "sessions_error", "unnamed_session_count",
                     "last_valid_heartbeat_at", "last_reconciled_at", "unreconciled_since", "offline_latched",
                     "recovery_gen", "control_gen", "colab_cli", "stats_health"))
    provider_view = {k: pstat.get(k) for k in keys}
    if is_own:
        provider_view["failures"] = dispatch_queue.failures(pid)
        provider_view["pending_ops"] = dict(inflight=len(pstat.get("inflight_ops") or ()),
                                            outbox=AG.provider_outbox_count(pid, grab["pending_outbox"]), manual_stops=len(grab.get("manual_stops", {})))
        if pstat.get("sessions_ok"):
            provider_view["unnamed_session_count"] = unnamed_session_count(sessions, grab["warm_cards"])
        provider_view["sessions"] = []
        for s in sessions:
            name = session_key(s, grab["warm_cards"])
            provider_view["sessions"].append(dict(name=name, adopted=name in grab["adopted_sessions"],
                                                   **{k: s.get(k) for k in ("status", "accel", "high_mem", "managed")}))
    return {
        **summary,
        **controls,
        **public,
        "ok": True,
        "pool_id": pid,
        "is_owner": is_own,
        **{k: pstate.get(k) for k in POOL_CU_LIMITS},
        "pack_policy": grab["pack_policy"],
        "provider": provider_view,
        "accel_specs": COLAB_ACCEL_SPECS,
        "targets": targets,
        "warm_cards": cards,
        "manual_sessions": manual,
        "grab_progress": progress,
        "adoptable_sessions": [s for s in manual if s["source"] == "cli"],
        "grab": {
            "rev": grab["rev"],
            "settings_rev": grab["settings_rev"],
            "settings": grab["settings"],
            "explicit_targets": bool(grab.get("targets")),
            "lease_frozen": bool(grab.get("lease_frozen")),
            "control_gen": grab["control_gen"],
            "next_check_at": grab["next_check_at"],
            "last_check": grab["last_check"],
            "tier_cool": grab["tier_cool"],
            "ineligible_tiers": grab["ineligible_tiers"],
            "rate_limit_until": grab["rate_limit_until"],
            "rate_limit_streak": grab["rate_limit_streak"],
            "error_streak": grab["error_streak"],
            "tasks": active_tasks,
            "history": copy.deepcopy(history_tasks[:20]),
        },
    }


def _share_view(row, info, *, links=False):
    state, error, fid, link = row or ("needs_email", None, None, None)
    if state == "revoked":
        state = "needs_email"
    if state == "grant_pending":
        if not info.get("online"):
            state = "waiting_provider"
        elif not info.get("drive_share_ready"):
            state = "waiting_setup"
    view = dict(state=state, error_code=error, can_retry=state in ("grant_failed", "revoke_failed"))
    if links and state == "shared":
        view.update(folder_id=fid, webViewLink=link, can_fetch=None)
    return view


def attach_my_drive(pools, who, *, links=True):
    """仅对当前请求的新对象补本人状态，公共快照及主机列表不含链接。"""
    with DB.colab_read_conn() as conn:
        found = {}
        if conn is not None and DB._has_table(conn, "colab_drive_shares"):
            found = {pid: data for pid, *data in conn.execute("""
                SELECT s.pool_id,s.state,s.error_code,s.folder_id,s.web_view_link FROM colab_pool_members m
                JOIN colab_drive_shares s ON m.pool_id=s.pool_id AND m.user=s.user COLLATE NOCASE
                WHERE LOWER(m.user)=?""", ((_actor_name(who) or "").lower(),))}
            if links:
                from . import drive_plan
                name = (_actor_name(who) or "").lower()
                for p in pools:
                    pid = p["pool_id"]
                    if pid not in found or not p.get("drive_public_ready"):
                        continue
                    entry = drive_plan.bindings(conn, pid).get(name) or {}
                    root = entry.get("public_binding")
                    if root:
                        p["public_drive"] = dict(root)
                        if name == colab_pool_owner(pid):
                            p["public_drive"]["usage"] = drive_plan.public_usage(conn, pid, root)
    for p in pools:
        if not p["is_owner"] or p["pool_id"] in found:
            info = p.get("host_summary", p)["provider_info"]
            view = _share_view(found.get(p["pool_id"]), info, links=links)
            if p["is_owner"] and view["error_code"] == "binding_conflict":
                view.update(state="revoked", message="旧账号目录已隔离。请备份并移走旧绑定配置，选用新池根运行 "
                            f"labmon colab drive-setup --pool {p['pool_id']} --pool-root <新池根>")
            p["my_drive"] = view


def member_management(pool_id, *, who):
    pid = need_pool_owner(pool_id, who)
    info = pool_host_summary(pid)["provider_info"]
    with DB.colab_read_conn() as conn:
        if conn is None or not DB._has_table(conn, "colab_drive_shares"):
            return dict(active=[], pending=[], revocations=[])
        with conn:
            conn.execute("BEGIN")
            return _management_snapshot(conn, pid, who, info)


def _management_snapshot(conn, pid, who, info):
    # 复核与读取同一快照，成员数量不改变查询次数。
    if not _is_member_in_conn(conn, pid, _actor_name(who) or ""):
        raise ColabPoolError(403, "成员资格已失效")
    active = [dict(user=user, role=role, google_email=email,
                   drive_share=None if role == "owner" else _share_view(data if data[0] else None, info))
              for user, role, email, *data in conn.execute("""
        SELECT m.user,m.role,g.google_email,s.state,s.error_code,s.folder_id,s.web_view_link FROM colab_pool_members m
        LEFT JOIN account_google g ON g.user=m.user
        LEFT JOIN colab_drive_shares s ON s.pool_id=m.pool_id AND s.user=m.user
        WHERE m.pool_id=? ORDER BY m.role DESC,m.user""", (pid,))]
    scope = "'personal'"
    if DB._has_table(conn, "colab_public_shares"):
        scope = "s.scope"
        public = {user.lower(): _share_view(data, info) for user, *data in conn.execute("""
            SELECT user,state,error_code,NULL,NULL FROM colab_public_shares WHERE pool_id=?""", (pid,))}
        for row in active:
            if row["user"].lower() in public:
                view = public[row["user"].lower()]
                if view["state"] in ("shared", "grant_pending", "waiting_setup") and not info.get("drive_public_ready"):
                    view.update(state="waiting_setup", error_code=info.get("drive_public_code"))
                row["public_share"] = view
    pending = [dict(user=user, invite_id=iid, invited_at=t, status="pending")
               for user, iid, t in conn.execute("SELECT user,invite_id,created_at FROM colab_pool_invites WHERE pool_id=?", (pid,))]
    revocations = [dict(user=u, scope=kind, drive_share=_share_view(data, info)) for u, kind, *data in conn.execute(
        f"SELECT s.user,{scope},s.state,s.error_code,NULL,NULL FROM {sharing.share_view(conn)} s WHERE {sharing.REVOCATION_WHERE}",
        (pid,),
    )]
    return dict(active=active, pending=pending, revocations=revocations)
