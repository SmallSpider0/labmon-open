"""运行期 CU 预算检查、止损及确认。"""
from __future__ import annotations

import sqlite3
from typing import Any, Callable, Mapping

from .. import i18n
from .. import lease as LS
from .. import store as DB
from .. import util
from ..records import log_events

from .attempts import save_before_stop, _mark_card_resetting_in_tx, stopping_lease, _online_pool_agent_host
from .leases import reconcile_reset_ack, settle_unstarted
from .billing import (
    _shared_seconds,
    _eval_running_cu_budget, _live_budget_rates, _pool_defaults_in_conn, _pool_observed_cu_rates_in_conn,
)
from .model import (
    slot_items, _json_dumps, _json_loads_dict, _mapping_or_empty, _norm_colab_grab, _provider_row,
    _save_grab_in_tx, canonical_pool_id, colab_pool_owner,
)
from .pools import _POOL_SELECT, _pool_grab, ensure_migrated


def _collect_budget_candidates(
    conn: sqlite3.Connection,
    pid: str,
    now: float,
    obs_rates_by_accel: dict[str, float],
    candidates: list[dict[str, Any]],
    ep_by_hid: dict[str, dict[str, Any]],
    warn_candidates: list[dict[str, Any]] | None = None,
) -> None:
    """批量汇总池内账本，分别收集 100% 止损、未确认重试与 80% 预警候选。"""
    def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
    prow_p = _provider_row(conn, pid)
    pstate_p = _json_loads_dict(prow_p[0]) if prow_p is not None else {}
    grab_p = _norm_colab_grab(pstate_p.get("grab"))
    card_accel_by_hid: dict[str, str] = {
        str(c.get("host_id") or ""): str(c.get("accel") or "")
        for c in (grab_p.get("warm_cards") or {}).values()
        if isinstance(c, Mapping) and c.get("host_id") and c.get("accel")
        and str(c.get("state") or "") not in ("released", "closed", "ended")
    }
    pool_obs = _pool_observed_cu_rates_in_conn(conn, pid, obs_rates_by_accel)

    rows = conn.execute(
        "SELECT a.attempt_id, a.job_id, a.project, a.jobs_name, a.job_name, a.host_id, a.instance_id, "
        "a.submitted_by, a.start_ts, a.status, a.meta_json, j.hints_json "
        "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
        "WHERE a.pool_id = ? AND a.status IN ('running', 'stopping') AND (a.end_ts IS NULL OR a.status='stopping')",
        (pid,),
    ).fetchall()
    if not rows:
        return
    starts = [r[8] for r in rows if _json_loads_dict(r[10]).get("shared")]
    charged = _shared_seconds(conn, pid, min(starts), now) if starts else {}
    active_aids = [str(r[0]) for r in rows]
    ph_a = ",".join("?" for _ in active_aids)
    led_by_aid: dict[str, float] = {
        str(r[0]): float(r[1] or 0.0)
        for r in conn.execute(
            f"SELECT attempt_id, COALESCE(SUM(cu), 0.0) FROM colab_cu_ledger WHERE attempt_id IN ({ph_a}) GROUP BY attempt_id",
            active_aids,
        ).fetchall()
        if r[0] is not None
    }
    for aid, jid, proj, qj, jname, hid, iid, sub, st0, a_st, am_s, jh_s in rows:
        aid_s = str(aid)
        am = _json_loads_dict(am_s)
        jh = _json_loads_dict(jh_s)
        if str(a_st) == "stopping":
            if not am.get("budget_stopped") or am.get("budget_stop_confirmed") or am.get("kill_release"):
                continue
            max_cu_f = float(am.get("max_cu") or 0.0)
            est_cu = float(am.get("budget_est_cu") or 0.0)
            cu_r_v = am.get("cu_rate")
            candidates.append({
                "pool_id": pid, "attempt_id": aid_s, "job_id": jid,
                "project": str(proj or ""), "jobs_name": str(qj or ""), "job_name": str(jname or ""),
                "host_id": str(hid or ""), "instance_id": str(iid or "") or None,
                "submitted_by": str(sub or colab_pool_owner(pid) or ""),
                "max_cu": max_cu_f, "est_cu": round(est_cu, 4), "cu_rate": cu_r_v, "retry": True,
            })
            continue
        hid_s = str(hid or "")
        ev = _eval_running_cu_budget(
            att_meta=am, charged_s=charged.get(aid_s),
            att_hints=jh,
            ep_rec=ep_by_hid.get(hid_s),
            instance_id=iid,
            card_accel=card_accel_by_hid.get(hid_s),
            pool_obs_rates=pool_obs,
            start_ts=st0,
            now=now,
            ledger_cu=led_by_aid.get(aid_s, 0.0),
            default_timeout_min=def_tm,
            default_max_cu=def_cu,
        )
        max_cu_f = ev["max_cu"]
        if not max_cu_f:
            continue
        cu_r = ev["cu_rate"]
        est_cu = float(ev["est_cu"] or 0.0)
        if est_cu >= max_cu_f:
            candidates.append({
                "pool_id": pid, "attempt_id": aid_s, "job_id": jid,
                "project": str(proj or ""), "jobs_name": str(qj or ""), "job_name": str(jname or ""),
                "host_id": hid_s, "instance_id": str(iid or "") or None,
                "submitted_by": str(sub or colab_pool_owner(pid) or ""),
                "max_cu": max_cu_f, "est_cu": round(est_cu, 4), "cu_rate": cu_r, "retry": False,
            })
        elif warn_candidates is not None and est_cu >= max_cu_f * 0.8 and not am.get("budget_warn_sent"):
            warn_candidates.append({
                "pool_id": pid, "attempt_id": aid_s, "job_id": jid,
                "project": str(proj or ""), "jobs_name": str(qj or ""), "job_name": str(jname or ""),
                "host_id": hid_s, "instance_id": str(iid or "") or None,
                "submitted_by": str(sub or colab_pool_owner(pid) or ""),
                "max_cu": max_cu_f, "est_cu": round(est_cu, 4), "cu_rate": cu_r,
            })


def _claim_budget_warn(cand: dict[str, Any], now: float) -> bool:
    """原子标记单 attempt 80% 预算预警已发送，绝不干扰 running 状态。"""
    aid, iid = cand["attempt_id"], cand["instance_id"]
    with DB.colab_write_tx("CAS 登记 Colab 任务 max_cu 80% 预警") as conn:
        ar = conn.execute(
            "SELECT status, meta_json FROM colab_attempts "
            "WHERE attempt_id = ? AND COALESCE(instance_id, '') = COALESCE(?, '')",
            (aid, iid),
        ).fetchone()
        if ar is None or str(ar[0] or "") != "running":
            return False
        am = _json_loads_dict(ar[1])
        if am.get("budget_warn_sent") or am.get("budget_stopped"):
            return False
        am["budget_warn_sent"] = True
        am["budget_warn_at"] = round(now, 3)
        am["budget_warn_est_cu"] = cand["est_cu"]
        cur_u = conn.execute(
            "UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ? AND status = 'running'",
            (_json_dumps(am), aid),
        )
        if cur_u.rowcount != 1:
            return False
        DB.colab_bump_gen(conn)
    return True


def _notify_budget_warn(recipient: str, msg: str) -> None:
    if not recipient:
        return
    try:
        from .. import service as SV
        SV.notify([msg], to=[recipient], cat="project_alert")
    except Exception:  # noqa: BLE001 — 通知失败绝不阻断状态机
        pass


def _claim_budget_stop(cand: dict[str, Any], now: float) -> tuple[str, int, bool] | None:
    """原子复核尝试与手工停止意图，成功后返回租约、重置代次和首次触发标记。"""
    pid, aid = cand["pool_id"], cand["attempt_id"]
    hid, iid = cand["host_id"], cand["instance_id"]
    reset_gen = 1
    with DB.colab_write_tx("CAS 登记 Colab 任务 max_cu 预算止损") as conn:
        ar = conn.execute(
            "SELECT meta_json, status, job_id FROM colab_attempts "
            "WHERE attempt_id = ? AND COALESCE(instance_id, '') = COALESCE(?, '')",
            (aid, iid),
        ).fetchone()
        if ar is None:
            return None
        cur_st = str(ar[1] or "")
        am = _json_loads_dict(ar[0])
        if cur_st == "stopping":
            if not am.get("budget_stopped") or am.get("budget_stop_confirmed"):
                return None
            first_trigger = False
        elif cur_st == "running":
            first_trigger = True
            am["budget_stopped"] = True
            am["budget_stop_accepted"] = False
            am["budget_stop_confirmed"] = False
            am["budget_est_cu"] = cand["est_cu"]
            am["max_cu"] = cand["max_cu"]
            if cand.get("cu_rate") is not None and not am.get("shared"):
                am["cu_rate"] = cand["cu_rate"]
            am["budget_stopped_at"] = round(now, 3)
            am["kill_requested"] = True
            am["kill_stage"] = am.get("kill_stage") or "accepted"
            am["kill_release"] = False
            cur_u = conn.execute(
                "UPDATE colab_attempts SET status = 'stopping', meta_json = ? "
                "WHERE attempt_id = ? AND status = 'running'",
                (_json_dumps(am), aid),
            )
            if cur_u.rowcount != 1:
                return None
            if ar[2] is not None:
                conn.execute(
                    "UPDATE colab_jobs SET status = 'stopping', requeue_on_stop = 0, updated_at = ? "
                    "WHERE job_id = ? AND current_attempt_id = ? AND status = 'running'",
                    (now, int(ar[2]), aid),
                )
        else:
            return None

        lid = stopping_lease(conn, aid, now) or f"lease-{aid}"
        prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if prow is not None and hid:
            pstate, grab = _pool_grab(prow)
            for name, c in slot_items(grab):
                if (
                    isinstance(c, dict)
                    and str(c.get("host_id") or "") == hid
                    and (not iid or not c.get("instance_id") or str(c["instance_id"]) == iid)
                    and str(c.get("attempt_id") or c.get("reset_attempt_id") or "") in ("", aid)
                ):
                    if settle_unstarted(conn, grab["warm_cards"][name], c, now):
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        return lid, 0, first_trigger
                    if c.get("state") == "start_pending" and c.get("drive_stage") == "preparing":
                        from .sync import cancel_preparation
                        cancel_preparation(conn, c, now, stopped=True)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        return lid, 0, first_trigger
                    if c.get("reset_release") or c.get("state") in ("draining_release", "releasing"):
                        return None
                    lid = c.get("reset_lease_id") or c.get("lease_id") or lid
                    if c.get("reset_attempt_id") == aid and isinstance(c.get("reset_gen"), int):
                        reset_gen = int(c["reset_gen"])
                    else:
                        reset_gen = _mark_card_resetting_in_tx(conn, c, hid=hid, now=now, aid=aid, lid=lid)["gen"]
                    _save_grab_in_tx(conn, pid, pstate, grab, now)
                    break
        DB.colab_bump_gen(conn)
    return lid, reset_gen, first_trigger


def _dispatch_budget_stop(
    cand: dict[str, Any],
    now: float,
    lid: str,
    reset_gen: int,
    dispatch_fn: Callable[..., dict[str, Any]] | None,
    stop_fn: Callable[..., dict[str, Any]] | None,
) -> tuple[bool, bool, str]:
    pid, aid = cand["pool_id"], cand["attempt_id"]
    hid, iid = cand["host_id"], cand["instance_id"]
    reset_payload = {
        "pool_id": pid, "instance_id": iid, "lease_id": lid, "attempt_id": aid, "gen": reset_gen,
        "release": False, "reason": f"max_cu 单任务止损（{cand['est_cu']:.2f}/{cand['max_cu']:.2f} CU）", "who": "budget_watchdog",
    }
    ack_ok = False
    cleaned_now = False
    err_s = ""
    try:
        if dispatch_fn is not None:
            r_res = dispatch_fn(hid, "pool_lease_reset", reset_payload)
        elif stop_fn is not None:
            r_res = stop_fn(hid, instance_id=iid, attempt_id=aid, who="budget_watchdog", t=now)
            r_res = {"ok": bool(isinstance(r_res, Mapping) and not r_res.get("error")), "data": {"stage": "cleaned" if (isinstance(r_res, Mapping) and r_res.get("confirmed")) else "accepted", "warm_state": "warm_idle"}}
        else:
            ep_h = _online_pool_agent_host(hid, iid, t=now)
            if ep_h is None:
                r_res = {"ok": False, "error": f"实例 {hid} Agent 当前离线，留待下一轮重试"}
            else:
                from .. import link as LK
                save_before_stop(pid, hid, iid, aid, now)
                r_res = LK.link_for(ep_h).op("pool_lease_reset", reset_payload)
        if isinstance(r_res, Mapping) and r_res.get("ok"):
            ack_ok = True
            rd = _mapping_or_empty(r_res.get("data"))
            result = reconcile_reset_ack(hid, reset_payload, rd, util.now())
            cleaned_now = aid in result.get("settled_stopping", ())
        else:
            err_s = str((r_res.get("error") if isinstance(r_res, Mapping) else None) or "预算止损派发未确认")
    except Exception as exc:  # noqa: BLE001
        err_s = str(exc)
    return ack_ok, cleaned_now, err_s


def check_cu_budgets(
    pool_id: str | None = None,
    *,
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    stop_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Colab 池运行期 max_cu 单任务止损看门狗（#1171 / #1522）：
    - 按池批量 GROUP BY 汇总账本消除 N+1；批量刷新实例实测与同规格观测速率（复用 ephemeral.effective_cu_rate）；
    - 仅消费显式 max_cu 或历史遗留 default_max_cu，绝不读取 min_balance_cu / member_cu_limit 软上限；
    - 达 80%（未达 100%）时单 attempt 原子去重发一次双语预警，达 100% 才从 running 原子迁移并保卡停单，不补发预警；
    - 首次止损绝不覆盖已有手工 stopping 的 --requeue/--release 意图；区分受理与完成收敛，未收敛前持续重试。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby", "stopped": [], "warned": []}
    ensure_migrated()
    now = util.now() if t is None else float(t)
    triggered: list[dict[str, Any]] = []
    warned: list[dict[str, Any]] = []
    ep_by_hid, obs_rates_by_accel = _live_budget_rates(now)

    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"ok": True, "stopped": [], "warned": []}
        pids = [canonical_pool_id(pool_id)] if pool_id else [str(r[0]) for r in conn.execute("SELECT pool_id FROM colab_pools").fetchall()]
        candidates: list[dict[str, Any]] = []
        warn_candidates: list[dict[str, Any]] = []
        for pid in pids:
            _collect_budget_candidates(conn, pid, now, obs_rates_by_accel, candidates, ep_by_hid, warn_candidates)

    for cand in candidates:
        pid = cand["pool_id"]
        claim = _claim_budget_stop(cand, now)
        if claim is None:
            continue
        lid, reset_gen, first_trigger = claim

        if first_trigger:
            log_events([{
                "kind": "budget", "host": pid, "project": cand["project"], "job": cand["job_name"],
                "actor": "budget_watchdog",
                "msg": f"Colab 池 {pid} 任务 {cand['job_name']} 估算消耗 {cand['est_cu']:.2f} CU 达到上限 max_cu={cand['max_cu']:.2f}，触发止损（尝试保存断点并保卡停单）",
            }], now)

        if not reset_gen:
            triggered.append({**cand, "kill_ok": True, "stage": "not_started", "status": "killed"})
            continue
        ack_ok, cleaned_now, err_s = _dispatch_budget_stop(cand, now, lid, reset_gen, dispatch_fn, stop_fn)

        if ack_ok:
            triggered.append({**cand, "kill_ok": True, "stage": "cleaned" if cleaned_now else "accepted", "status": "killed" if cleaned_now else "stopping"})
        else:
            triggered.append({**cand, "kill_ok": False, "error": err_s})

    for wc in warn_candidates:
        if not _claim_budget_warn(wc, now):
            continue
        pid = wc["pool_id"]
        msg = i18n.notice(
            "budget_warn",
            title="budget_warn_title",
            pool=pid,
            job=wc["job_name"],
            est=f"{wc['est_cu']:.2f}",
            max=f"{wc['max_cu']:.2f}",
        )
        _notify_budget_warn(wc["submitted_by"], msg)
        log_events([{
            "kind": "budget", "host": pid, "project": wc["project"], "job": wc["job_name"],
            "actor": "budget_watchdog",
            "msg": str(msg),
        }], now)
        warned.append(wc)
    return {"ok": True, "stopped": triggered, "warned": warned}
