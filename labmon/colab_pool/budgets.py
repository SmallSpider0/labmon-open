"""运行期 CU 预算检查、止损及确认。"""
from __future__ import annotations

import sqlite3
from typing import Any, Callable, Mapping

from .. import lease as LS
from .. import store as DB
from .. import util
from ..records import log_events
from ..state import load_json

from .queue import save_before_stop
from .attempts import _online_pool_agent_host, _set_attempt_kill_stage_in_tx, record_attempt_finish
from .billing import _effective_job_limits, _pool_defaults_in_conn, _resolve_effective_cu_rate
from .model import (
    _ACCEL_CANON, _json_dumps, _json_loads_dict, _mapping_or_empty, _norm_colab_grab, _provider_row,
    _save_grab_in_tx, canonical_pool_id, colab_pool_owner,
)
from .pools import _POOL_SELECT, _pool_grab, ensure_migrated


def _live_budget_rates(now: float) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    from .. import ephemeral as EP

    ep_by_hid: dict[str, dict[str, Any]] = {}
    obs_rates_by_accel: dict[str, float] = {}
    try:
        for eh in EP.active_agent_hosts(t=now):
            ehid = str(eh.get("id") or eh.get("host_id") or "").strip()
            if not ehid:
                continue
            erec = load_json(EP._file(ehid), None)
            if isinstance(erec, dict):
                ep_by_hid[ehid] = erec
                e_acc = str(erec.get("accel") or "").strip()
                e_rt = erec.get("cu_rate")
                if e_acc and isinstance(e_rt, (int, float)) and not isinstance(e_rt, bool) and float(e_rt) > 0:
                    obs_rates_by_accel[_ACCEL_CANON.get(e_acc.lower(), e_acc.upper())] = float(e_rt)
    except Exception:  # noqa: BLE001
        pass
    return ep_by_hid, obs_rates_by_accel


def _collect_budget_candidates(
    conn: sqlite3.Connection,
    pid: str,
    now: float,
    obs_rates_by_accel: dict[str, float],
    candidates: list[dict[str, Any]],
    ep_by_hid: dict[str, dict[str, Any]],
) -> None:
    """批量汇总池内账本，分别处理首次止损与未确认的重试。"""
    def_tm, def_cu, _ = _pool_defaults_in_conn(conn, pid)
    prow_p = _provider_row(conn, pid)
    pstate_p = _json_loads_dict(prow_p[0]) if prow_p is not None else {}
    grab_p = _norm_colab_grab(pstate_p.get("grab"))
    card_accel_by_hid: dict[str, str] = {
        str(c.get("host_id") or ""): str(c.get("accel") or "")
        for c in (grab_p.get("warm_cards") or {}).values()
        if isinstance(c, Mapping) and c.get("host_id") and c.get("accel")
    }
    pool_obs = dict(obs_rates_by_accel)
    for l_acc_r in conn.execute(
        "SELECT a.meta_json, l.rate_est FROM colab_cu_ledger l "
        "JOIN colab_attempts a ON l.attempt_id = a.attempt_id "
        "WHERE l.pool_id = ? AND l.rate_est IS NOT NULL AND l.rate_est > 0 ORDER BY l.t1 DESC LIMIT 20",
        (pid,),
    ).fetchall():
        lm = _json_loads_dict(l_acc_r[0])
        la = str(lm.get("accel") or "").strip()
        if la:
            ck = _ACCEL_CANON.get(la.lower(), la.upper())
            pool_obs.setdefault(ck, float(l_acc_r[1]))

    rows = conn.execute(
        "SELECT a.attempt_id, a.job_id, a.project, a.jobs_name, a.job_name, a.host_id, a.instance_id, "
        "a.submitted_by, a.start_ts, a.status, a.meta_json, j.hints_json "
        "FROM colab_attempts a LEFT JOIN colab_jobs j ON a.job_id = j.job_id "
        "WHERE a.pool_id = ? AND a.status IN ('running', 'stopping')",
        (pid,),
    ).fetchall()
    if not rows:
        return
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
            if not am.get("budget_stopped") or am.get("budget_stop_confirmed"):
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
        max_cu = am.get("max_cu")
        if not (isinstance(max_cu, (int, float)) and not isinstance(max_cu, bool) and float(max_cu) > 0):
            _, max_cu = _effective_job_limits(jh, default_timeout_min=def_tm, default_max_cu=def_cu)
        if not max_cu:
            continue
        max_cu_f = float(max_cu)
        hid_s = str(hid or "")
        ep_r = ep_by_hid.get(hid_s) or {}
        eff_acc = str(am.get("accel") or ep_r.get("accel") or card_accel_by_hid.get(hid_s) or "").strip() or None
        eff_acc_k = _ACCEL_CANON.get(eff_acc.lower(), eff_acc.upper()) if eff_acc else None
        live_rt = ep_r.get("cu_rate") if (not iid or not ep_r.get("instance_id") or str(ep_r.get("instance_id")) == str(iid)) else None
        live_ok = float(live_rt) if (isinstance(live_rt, (int, float)) and not isinstance(live_rt, bool) and float(live_rt) > 0) else None
        obs_rt = pool_obs.get(eff_acc_k) if eff_acc_k else None
        stored_live = am.get("cu_rate") if am.get("cu_rate_source") == "live" else None
        # 优先使用实时实测速率 -> 已确认实时速率 -> 池同规格实测速率 -> 静态初始估算
        cu_r, _ = _resolve_effective_cu_rate(
            eff_acc,
            cu_rate=live_ok or stored_live or obs_rt or am.get("cu_rate") or am.get("rate_delta"),
            rate_delta=obs_rt,
        )
        led_cu = led_by_aid.get(aid_s, 0.0)
        elapsed_h = max(0.0, (now - float(st0 or now)) / 3600.0)
        est_cu = max(led_cu, elapsed_h * cu_r) if (cu_r is not None and cu_r > 0) else led_cu
        margin = min(max_cu_f * 0.05, (cu_r * (60.0 / 3600.0)) if (cu_r is not None and cu_r > 0) else 0.0)
        if est_cu >= max(0.0, max_cu_f - margin):
            candidates.append({
                "pool_id": pid, "attempt_id": aid_s, "job_id": jid,
                "project": str(proj or ""), "jobs_name": str(qj or ""), "job_name": str(jname or ""),
                "host_id": hid_s, "instance_id": str(iid or "") or None,
                "submitted_by": str(sub or colab_pool_owner(pid) or ""),
                "max_cu": max_cu_f, "est_cu": round(est_cu, 4), "cu_rate": cu_r, "retry": False,
            })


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
            if cand.get("cu_rate") is not None:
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
            conn.execute(
                "UPDATE colab_leases SET state = 'releasing', heartbeat_at = ? "
                "WHERE attempt_id = ? AND state = 'active'",
                (now, aid),
            )
        else:
            return None

        lr = conn.execute("SELECT lease_id FROM colab_leases WHERE attempt_id = ? LIMIT 1", (aid,)).fetchone()
        lid = str(lr[0]) if lr is not None else f"lease-{aid}"
        prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
        if prow is not None and hid:
            pstate, grab = _pool_grab(prow)
            for c in (grab.get("warm_cards") or {}).values():
                if (
                    isinstance(c, dict)
                    and str(c.get("host_id") or "") == hid
                    and (not iid or not c.get("instance_id") or str(c["instance_id"]) == iid)
                    and str(c.get("attempt_id") or c.get("reset_attempt_id") or "") in ("", aid)
                ):
                    if c.get("reset_attempt_id") == aid and isinstance(c.get("reset_gen"), int):
                        reset_gen = int(c["reset_gen"])
                    else:
                        reset_gen = int(c.get("lease_gen") or 1) + 1
                        c["lease_gen"] = reset_gen
                        c["reset_attempt_id"] = aid
                        c["reset_lease_id"] = lid
                        c["reset_gen"] = reset_gen
                        c["reset_release"] = False
                        c["reset_since"] = round(now, 3)
                    if c.get("state") not in ("releasing", "draining_release"):
                        c["state"] = "resetting"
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
        "release": False, "reason": f"max_cu 预算止损（{cand['est_cu']:.2f}/{cand['max_cu']:.2f} CU）", "who": "budget_watchdog",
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
            cleaned_now = str(rd.get("stage") or "") == "cleaned" and str(rd.get("warm_state") or "") == "warm_idle"
        else:
            err_s = str((r_res.get("error") if isinstance(r_res, Mapping) else None) or "预算止损派发未确认")
    except Exception as exc:  # noqa: BLE001
        err_s = str(exc)
    return ack_ok, cleaned_now, err_s


def _record_budget_ack(cand: dict[str, Any], now: float, cleaned_now: bool) -> None:
    pid, aid = cand["pool_id"], cand["attempt_id"]
    hid = cand["host_id"]
    with DB.colab_write_tx("记录预算止损受理与完成状态") as conn:
        ar2 = conn.execute("SELECT meta_json FROM colab_attempts WHERE attempt_id = ?", (aid,)).fetchone()
        if ar2 is not None:
            am2 = _json_loads_dict(ar2[0])
            am2["budget_stop_accepted"] = True
            if cleaned_now:
                am2["budget_stop_confirmed"] = True
            conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am2), aid))
    if cleaned_now:
        record_attempt_finish(aid, status="killed", rc=143, t=now)
        with DB.colab_write_tx("预算止损同步收尾回收热卡") as conn:
            _set_attempt_kill_stage_in_tx(conn, aid, "cleaned", release=False, now=now)
            prow = conn.execute(f"{_POOL_SELECT} WHERE pool_id = ?", (pid,)).fetchone()
            if prow is not None and hid:
                pstate, grab = _pool_grab(prow)
                for c in (grab.get("warm_cards") or {}).values():
                    if isinstance(c, dict) and str(c.get("host_id") or "") == hid and str(c.get("reset_attempt_id") or "") == aid:
                        c["state"] = "warm_idle"
                        c["warm_agent_ready"] = True
                        c["job_id"] = None
                        c["attempt_id"] = None
                        c.pop("reset_attempt_id", None)
                        c.pop("reset_lease_id", None)
                        c.pop("reset_gen", None)
                        c["idle_since"] = round(now, 3)
                        _save_grab_in_tx(conn, pid, pstate, grab, now)
                        break


def check_cu_budgets(
    pool_id: str | None = None,
    *,
    t: float | None = None,
    dispatch_fn: Callable[..., dict[str, Any]] | None = None,
    stop_fn: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Colab 池运行期 max_cu 预算保护看门狗（#1171 / P1-H / P1-I / P2-D）：
    - 按池批量 GROUP BY 汇总账本消除 N+1；批量刷新实例实测与同规格观测速率（复用 ephemeral.effective_cu_rate）；
    - 首次预算止损仅从 running 原子迁移，绝不覆盖已有手工 stopping 的 --requeue/--release 意图；
    - 区分 budget_stop_accepted（已受理）与 budget_stop_confirmed（已清理收敛），未收敛前持续重试。"""
    if not LS.primary():
        return {"ok": True, "skipped": "standby", "stopped": []}
    ensure_migrated()
    now = util.now() if t is None else float(t)
    triggered: list[dict[str, Any]] = []
    ep_by_hid, obs_rates_by_accel = _live_budget_rates(now)

    with DB.colab_read_conn() as conn:
        if conn is None:
            return {"ok": True, "stopped": []}
        pids = [canonical_pool_id(pool_id)] if pool_id else [str(r[0]) for r in conn.execute("SELECT pool_id FROM colab_pools").fetchall()]
        candidates: list[dict[str, Any]] = []
        for pid in pids:
            _collect_budget_candidates(conn, pid, now, obs_rates_by_accel, candidates, ep_by_hid)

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
                "msg": f"Colab 池 {pid} 任务 {cand['job_name']} 估算消耗 {cand['est_cu']:.2f} CU 接近上限 max_cu={cand['max_cu']:.2f}，触发预算保护提前止损（保卡停单）",
            }], now)

        ack_ok, cleaned_now, err_s = _dispatch_budget_stop(cand, now, lid, reset_gen, dispatch_fn, stop_fn)

        if ack_ok:
            _record_budget_ack(cand, now, cleaned_now)
            triggered.append({**cand, "kill_ok": True, "stage": "cleaned" if cleaned_now else "accepted", "status": "killed" if cleaned_now else "stopping"})
        else:
            triggered.append({**cand, "kill_ok": False, "error": err_s})
    return {"ok": True, "stopped": triggered}
