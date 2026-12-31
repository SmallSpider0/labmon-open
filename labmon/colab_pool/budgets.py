"""运行期 CU 预算与止损、个人用量读写、项目预算和漏监控告警。"""
from __future__ import annotations

import functools
import sqlite3
from typing import Any, Callable, Mapping

from .. import i18n
from .. import lease as LS
from .. import store as DB
from .. import util
from ..records import log_events

from ..ephemeral_fields import EphemeralError
from . import billing, ownership, personal, pools
from .model import observe_instances, USER_ID_RE, ColabPoolError
from .quota import _valid_cu_rate, colab_sync_stale, colab_lot_view
from .attempts import active_pool_hosts_map, backfill_rate, save_before_stop, _mark_card_resetting_in_tx, stopping_lease, _online_pool_agent_host
from .leases import current_idle_policy, reconcile_reset_ack, settle_unstarted
from .billing import (
    _shared_seconds,
    _eval_running_cu_budget, _live_budget_rates, _pool_defaults_in_conn, _pool_observed_cu_rates_in_conn,
)
from .model import (
    slot_items, _json_dumps, _json_loads_dict, _mapping_or_empty, _norm_colab_grab, _provider_row,
    _notify_colab_grab, _save_grab_in_tx, canonical_pool_id, colab_pool_owner,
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
        DB.colab_bump_gen(conn, pool_id=cand["pool_id"])
    return True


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
                        cancel_preparation(conn, pid, c, now, stopped=True, vm=grab["warm_cards"][name])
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
        DB.colab_bump_gen(conn, pool_id=pid)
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
        **current_idle_policy(pid),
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
        _notify_colab_grab(wc["submitted_by"], msg, budget=True, pool_id=pid)
        log_events([{
            "kind": "budget", "host": pid, "project": wc["project"], "job": wc["job_name"],
            "actor": "budget_watchdog",
            "msg": str(msg),
        }], now)
        warned.append(wc)
    return {"ok": True, "stopped": triggered, "warned": warned}


SPEC_RATE_DAYS = 30              # colab_budget：规格的 CU/hr 回看最近这么多天的用量行（spec_cu_rates，#700）


def _read_colab_file(user):
    from .. import projects as PJ
    from ..colab_drive_fields import _norm_drive
    return personal.read_summary(pools.get_provider_state(user), _norm_drive, PJ.ID_RE.fullmatch)


def _observed(user, t=None, *, projects=False):
    from .. import ephemeral as EP
    return observe_instances(user, EP._load_all_cached(), active_pool_hosts_map(t=t), projects=projects)


def colab_usage_projects():
    from .. import ephemeral as EP

    def add(index, rows):
        for _, hid, r in rows:
            if r.get("p") and (r.get("queue") == EP.EPHEMERAL_QUEUE or r.get("eph")):
                if ownership.is_colab_instance(dict(r, host_id=hid)):
                    index.add(r["p"])

    with DB.USAGE_INDEX_LOCK:
        return set(DB.usage_index("colab_projects", set, add, any_keys=("eph", "queue")) or ())


def _used_colab(user):
    from .. import users as U
    acc = U.account(user)
    return bool(acc and any((owner := U.owner_of(pid)) == acc["name"] or (owner is None and acc["role"] == "admin")
                            for pid in colab_usage_projects()))


def _colab_with_context(user: str, t: float | None = None, *, keep_ledger: bool = False) -> tuple[dict, bool]:
    """get_colab() 与 colab_view() 共用的无锁只读内部实现（#520）：
    合并落盘与现存已结束 Colab 实例的最大结束时间戳，派生只读 last_ended_at（绝不覆写 rate/active），
    并按此刻派生只读 sync_stale（colab_sync_stale，#676）。keep_ledger：留着原始批次账（colab_budget 要按同步时刻推续航），对外的视图不带。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return dict(personal._blank_colab(), sync_stale=None), False
    d = _read_colab_file(user)
    obs = _observed(user, t)
    rec_ended, live_n = obs.ended, len(obs.online)
    stored_end = d.get("last_ended_at")
    if rec_ended is not None:
        d["last_ended_at"] = round(max(stored_end, rec_ended), 3) if stored_end is not None else round(rec_ended, 3)
    t = util.now() if t is None else t
    d["sync_stale"] = colab_sync_stale(d, live_n, t)
    d["lots"], d["next_lot"], d["pre_open"] = colab_lot_view(d, t)
    if not keep_ledger:
        d.pop("ledger", None)
    return d, bool(obs.records)


def get_colab(user: str) -> dict:
    """读取指定登录用户的个人 Colab 状态并派生只读 last_ended_at；绝不写入 hosts.toml，全程无 flock。"""
    return _colab_with_context(user)[0]


@functools.lru_cache(maxsize=128)
def _has_saved_colab(user: str, db: DB.DbIdent | None, cp_sig: tuple) -> bool:
    """同一库、池版本和旧文件下只需解析一次个人摘要。"""
    return personal._has_colab_data(_read_colab_file(user))


def colab_view(user: str) -> dict | None:
    """供 users.view 注入快照的个人 my_colab 字段：仅本人可见。
    自动判断该用户是否使用过 Colab（存在已保存的有效个人数据，或存在归属该用户的 Colab 临时主机/用量历史）；
    从未用过 Colab 的用户返回 None（总览自动隐藏）。"""
    d, has_host = _colab_with_context(user)
    if personal._has_colab_data(d) or has_host or _used_colab(user):
        return d
    return None


def spec_cu_rates(t: float, days: int = SPEC_RATE_DAYS) -> dict[str, float]:
    """各规格最近观测到的 CU/hr（colab_budget 估排队任务用，#700）：最近 days 天 usage 里带 cu_rate 的 Colab 行，同规格取结束最晚的那条。
    只是 Google 的计价，不带项目与人，所以不按看的人筛。"""
    since = t - days * 86400
    with DB.USAGE_INDEX_LOCK:
        best = DB.usage_index("spec_cu_rates", dict, _add_spec_rates, any_keys=("cu_rate",))
        return {sp: rate for sp, (end, rate) in (best or {}).items() if end >= since}


def _add_spec_rates(best: dict[str, tuple[float, float]], rows: list[tuple[int, str, dict]]) -> None:
    from .. import ephemeral as EP
    # 延续原查询的下界窗口，不排除晚于快照的观测。同秒取后写入的行。
    for _, _, r in rows:
        if r.get("queue") != EP.EPHEMERAL_QUEUE and not r.get("eph"):
            continue
        if r.get("colab_instance") is False:
            continue
        rate, e = _valid_cu_rate(r.get("cu_rate")), r.get("t")
        if not rate or isinstance(e, bool) or not isinstance(e, (int, float)):
            continue
        mem = r.get("mem_gb")
        sp = EP.spec_of(r.get("accel"), mem if isinstance(mem, (int, float)) and not isinstance(mem, bool) else None)
        sp = EP.cu_spec_key(sp)
        if sp != EP.SPEC_UNKNOWN and (sp not in best or e >= best[sp][0]):
            best[sp] = (float(e), rate)


def _budget_hosts(snap: dict, owner: str | None, t: float):
    """按快照顺序收集可用池，记录物理主机归属。"""
    from .. import caps as CP

    phys_hosts: dict[str, dict] = {}
    host_pool: dict[str, str] = {}
    pool_ids: list[str] = []

    def _add_pool_id(p_raw: object) -> str | None:
        if not ownership.is_colab_pool_id(p_raw):
            return None
        cp = ownership.canonical_pool_id(p_raw)
        if owner and not pools.is_member(cp, owner):
            return None
        if cp not in pool_ids:
            pool_ids.append(cp)
        return cp

    for ln in snap.get("lanes") or []:
        if ln.get("type") == "colab_pool":
            _add_pool_id(ln.get("host"))

    leases = active_pool_hosts_map(t=t)
    for h in snap.get("hosts") or []:
        if h.get("pool") and ownership.is_colab_pool_id(h.get("id")):
            _add_pool_id(h.get("id"))
            continue
        if CP.caps_of_entry(h).source != "ephemeral":
            continue
        lease = ownership.matching_lease(h, leases)
        if not ownership.is_colab_instance(h, lease):
            continue
        cp_h = _add_pool_id(ownership.instance_pool(h, lease, lambda _: owner))
        if cp_h:
            hid = str(h["id"])
            phys_hosts[hid] = h
            host_pool[hid] = cp_h

    return pool_ids, phys_hosts, host_pool


def colab_budget(pid: str, snap: dict, t: float, *, rates: bool = True) -> dict | None:
    """按 pool_id 分组计算本项目全部关联 Colab 池及手动实例的额度与续航预算（唯一实现，#700/#1169）：
    - 每个关联 Colab 池独立查询该池主余额、速率与续航，绝不把多池混用同一账户；
    - 0 台在线 VM 的 Colab 池原生排队任务同样计入 `queued_n`（有估时与可用速率算入 `queued_cu`，否则入 `queued_unknown`）。"""
    from .. import ephemeral as EP
    from .. import users as U

    owner = U.owner_of(pid)
    default_pool_id = ownership.colab_pool_id(owner) if (owner and USER_ID_RE.fullmatch(owner)) else None

    pool_ids, phys_hosts, host_pool = _budget_hosts(snap, owner, t)
    if not pool_ids:
        if default_pool_id and pid in colab_usage_projects():
            pool_ids.append(default_pool_id)
        else:
            return None

    lane_by_id = {ln["id"]: ln for ln in snap.get("lanes") or [] if ln.get("id")}
    by_spec: dict[str, float] | None = None
    per_pool_results: list[dict[str, Any]] = []

    def host_rate(h):
        nonlocal by_spec
        rate = _valid_cu_rate(h.get("cu_rate"))
        if not rate and rates:
            if by_spec is None:
                by_spec = spec_cu_rates(t)
            return EP.effective_cu_rate(h, spec_rates=by_spec)[0]
        return rate

    for pool_id in pool_ids:
        pool_owner = ownership.colab_pool_owner(pool_id)
        acc = U.account(pool_owner) if pool_owner else None
        if acc is None:
            continue
        d, _ = _colab_with_context(acc["name"], t, keep_ledger=True)
        hosts = {hid: h for hid, h in phys_hosts.items() if host_pool[hid] == pool_id}
        per_pool_results.append(personal.pool_budget(pool_id, acc["name"], d, hosts, snap.get("jobs") or [], lane_by_id, t, host_rate))
    return personal.summarize_colab_budget_pools(per_pool_results)


def overview_cu_rates(records: list[dict], t: float) -> dict[str, float | None]:
    """仅给在线卡片补单价，每池查一次账本，估价不写回实例与用量。"""
    from .. import ephemeral as EP, users as U
    missing = [r for r in records if r["state"] == "online" and not _valid_cu_rate(r.get("cu_rate")) and EP.rec_accel(r)]
    if not missing:
        return {}
    leases = active_pool_hosts_map(t=t)
    specs = None
    observed: dict[str, dict[str, float]] = {}
    rates: dict[str, float | None] = {}
    with DB.colab_read_conn() as conn:
        for rec in missing:
            lease = ownership.matching_lease(rec, leases)
            if not ownership.is_colab_instance(rec, lease):
                continue
            pool = ownership.instance_pool(rec, lease, U.owner_of)
            if not pool:
                continue
            if specs is None:
                specs = spec_cu_rates(t)
            if pool not in observed:
                observed[pool] = _pool_observed_cu_rates_in_conn(conn, pool)
            rates[rec["host_id"]] = billing._resolve_running_cu_rate(ep_rec=rec, pool_obs_rates=observed[pool], spec_rates=specs)[0]
    return rates


def unmonitored_colab(pid: str, t: float) -> list[dict]:
    """两次偏高至少相隔十分钟。按活跃采样判过时，补挂或换主人后立即重算。"""
    from .. import users as U
    owner = U.owner_of(pid)
    out = []
    for name in ([owner] if owner else U.admins()):
        d = _read_colab_file(name)
        since, seen, active = d["over_since"], d["active_at"], d["active"]
        if since is None or seen is None or active is None or seen - since < ownership.UNMONITORED_GAP_S:
            continue
        obs = _observed(name, t, projects=True)
        online = len(obs.online)
        d.update(updated=seen, last_ended_at=max(d.get("last_ended_at") or 0, obs.ended or 0))
        if active > online and not colab_sync_stale(d, online, t) and obs.home(d["over_project"]) == pid:
            out.append(dict(user=name, active=active, online=online, since=since, updated=seen))
    return out


def save_colab(user: str, body: dict, *, t: float | None = None, wake: list[str] | None = None) -> dict:
    """增量保存指定登录用户的 Colab 池账本与状态（写事务内按字段合并，单调余额基准共享 FIFO 与整数守恒拆账，#1169）。"""
    from .. import ephemeral as EP
    LS.need("保存个人 Colab 状态")
    t = util.now() if t is None else float(t)
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        raise EphemeralError(400, f"用户名 {user!r} 不合法")
    patch = personal.usage_patch(body, t)
    sample = ownership.UsageSample(EP.tick(t))
    try:
        saved = billing.save_provider_state(user, {}, patch=patch, explicit_updated="updated" in body, sample=sample, t=t)
    except ColabPoolError as exc:
        raise EphemeralError(exc.code, exc.msg) from exc
    assert sample.observed is not None
    online = sample.observed.online
    if sample.accepted:
        if wake is not None:
            wake.extend(dict.fromkeys(x for x in (sample.previous_home, saved.get("over_project")) if x))
        if patch["active"] == 1 and patch.get("rate") and len(online) == 1 and online[0].get("cu_rate") is None:
            backfill_rate(user, online[0], saved, t, wake)
    return dict(get_colab(user), online_count=len(online))
