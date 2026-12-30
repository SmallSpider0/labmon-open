"""续租窗口、占用风险、阶段组合与尝试记录。配置和通知由调用方处理。"""

from __future__ import annotations

from typing import Any, Callable, Iterable, NamedTuple, cast

from . import fleet_lifecycle as LC

PRE_RENEW_PROBE_S = 6 * 3600     # 开启自动续租且主机将在 6 小时内进入续租窗口时提前探活一次
PRE_RENEW_MIN_GAP_S = 1800       # 提前预探距上次登录/探活至少隔 30 分钟
SESSION_NOTIFY_DUE_S = 24 * 3600 # 提醒附带的临期主机窗口（≤ 24h）；未开自动运维且已失效时仅在此窗口有主机才推送


def task_window(e: dict, sid: str, hid: str, days: float | str, end: float | None, sampled: float | None,
                effective: float | None, boot_rec: dict, status: dict, ar: dict, enabled: dict,
                generated: float, t: float, stale_s: float) -> tuple[float, float, float, float] | None:
    age = e.get("age")
    if age is None and status.get("t"):
        age = (e.get("clock") or generated) - status["t"]
    if (not end or end <= t or (sampled and not LC._same_period(sampled, end))
            or (effective and not LC._same_period(effective, end)) or boot_rec.get("needs_ka")
            or (age or 0) + t - generated >= stale_s):
        return None
    force_rec = LC._tried_mode(ar, sid, end, "force")
    if (force_rec and force_rec.get("ok") is True) or (LC._tried_mode(ar, sid, end, "gentle") or {}).get("ok") is True:
        return None
    force = warn = 0.0
    if enabled.get(hid, enabled.get(sid)) is True and not LC._renew_skipped(ar, sid, hid, end) and force_rec is None:
        # view 已补齐配置默认值。投影不完整时不推测强续时刻。
        force = max(0.0, float(ar.get("force_renew_min") or 0) * 60)
        warn = float(ar.get("force_warn_min") or 0) * 60
    return (end, float(days) * 86400, force, warn)


def pool_id(hid: str, pm: dict[str, dict]) -> str | None:
    for pid, pcfg in pm.items():
        if hid in (pcfg.get("hosts") or ()):
            return str(pid)
    return None


def enabled_map(cfg: dict, entries: Iterable[tuple[str, str, bool]]) -> tuple[dict[str, bool], bool]:
    en_map: dict[str, bool] = {}
    for sid, hid, en in entries:
        en_map[sid] = en
        if hid != sid:
            en_map[hid] = en
    any_en = bool(cfg.get("auto_renew") or any(en_map.values()))
    return en_map, any_en


def pool_aliases(pcfg: dict, hcfg: dict) -> dict[str, set[str]]:
    hid_aliases: dict[str, set[str]] = {}
    for ph in pcfg.get("hosts") or ():
        ph_s = str(ph)
        al = hid_aliases.setdefault(ph_s, {ph_s})
        hc = hcfg.get(ph_s) if isinstance(hcfg, dict) else None
        if isinstance(hc, dict) and hc.get("fleet_server"):
            al.add(str(hc["fleet_server"]))
    return hid_aliases


def draining(hid_aliases: dict[str, set[str]], bset: set[str], res_map: dict) -> list[str]:
    out = []
    for ph_s, aliases in hid_aliases.items():
        rr = res_map.get(ph_s)
        if (aliases & bset) or (isinstance(rr, dict) and rr.get("mode") == "drain" and rr.get("state") != "held"):
            out.append(ph_s)
    return sorted(out)


def renew_record(renew_st: dict | None, e: dict | None, hid: str) -> dict | None:
    if isinstance(renew_st, dict):
        res_map = renew_st.get("res")
        raw = res_map.get(hid) if isinstance(res_map, dict) else None
    else:
        raw = (e or {}).get("renew")
    return raw if isinstance(raw, dict) else None


def period_record(raw: dict, end: float | None, drain_s: float) -> dict | None:
    r_end = raw.get("end")
    if r_end is None and raw.get("deadline"):
        try:
            r_margin = float(raw.get("drain_s") or drain_s)
            r_end = float(raw["deadline"]) + r_margin
        except (TypeError, ValueError):
            return None
    if end and r_end and not LC._same_period(r_end, end):
        return None
    return raw


def local_writes(s: dict, e: dict | None, fst: dict, server_lw: Callable[[dict], dict | None]) -> dict | None:
    return (e or {}).get("lw") or (server_lw(fst) if not s.get("mine") else None)


def fatal(loss: Any, renew_st: dict | None, hid: str) -> list[str]:
    if loss is None:
        loss = ((renew_st or {}).get("loss") or {}).get(hid)
    return (loss or {}).get("fatal") or []


class JobBlock(NamedTuple):
    kind: str
    total: int
    names: list[str]


def job_block(job_names: list[str], status: dict, end: float | None, res_entry: dict | None,
              eta_of: Callable[[dict], float | None]) -> JobBlock:
    total = len(job_names)
    running = status.get("running") or []
    etas = {j.get("name"): LC._opt_ts(eta_of(j)) for j in running}
    if res_entry is not None or etas:
        res_entry = res_entry or {}
        # late 按排空截止统计，且估时已取整。优先用当前任务的原始估时核对租期。
        estimates = {str(item.get("name") or "").strip(): LC._opt_ts(item.get("eta"))
                     for item in res_entry.get("late") or () if isinstance(item, dict)}
        estimates.update((name, eta) for name, eta in etas.items() if eta)
        seen_late = {name: None for name, eta in estimates.items() if name and end and eta and eta > end}
        for item in res_entry.get("interrupt") or ():
            name = str(item or "").strip() if isinstance(item, str) else ""
            if name:
                seen_late.setdefault(name, None)
        late_raw = list(seen_late)
        if late_raw:
            work_set = set(job_names)
            active_late = [n for n in late_raw if n in work_set]
            if active_late:
                return JobBlock("late", total, active_late)
        elif (
            not LC._external_gpu_proc(status)
            and end and len(etas) == len(running) == total
            and all(eta and (status.get("t") or 0) < eta < end for eta in etas.values())
            and res_entry.get("stage") in ("deadline", "draining", "grace_stop")
            and res_entry.get("state") == "waiting"
            and bool(res_entry.get("deadline"))
            and ("late" in res_entry or "interrupt" in res_entry)
        ):
            return JobBlock("fit", total, [])
    return JobBlock("list", total, job_names)


def worker_end(mine: bool, end: float | None, eff_end: float | None, live: bool) -> float | None:
    """启动时间已由上游融合。自用机按租期容差换期，其他机只采信新鲜快照的分钟级差值。"""
    if mine:
        if eff_end is not None and (end is None or eff_end > float(end) + LC.LEASE_PERIOD_TOL_S):
            return eff_end
        return end
    if eff_end is None or (end is not None and live and end > eff_end + 60):
        return end
    return eff_end


def disk_risk(lw: dict | None, worker: tuple[dict, dict, str | None] | None = None) -> str | None:
    if lw and lw.get("risk") and (worker is None or not LC._ignore_renew_lw(*worker)):
        gb = (lw.get("user") or 0) + (lw.get("shm") or 0)
        return f"本地盘写入 {gb:.1f} GiB"
    return None


def idle_state(st: str | None) -> bool:
    return st in ("idle", "keepalive")


def server_block(fst: dict, smp: dict, low_load: bool, lw: dict | None, names: dict,
                 brief_work: Callable[[dict], str]) -> str | None:
    if fst.get("down") or fst.get("fails"):
        return "连不上"
    if not smp:
        return "尚未探测到状态"
    st = smp.get("state")
    if not idle_state(st):
        brief = brief_work(smp) if smp.get("work") else ""
        if st == "job":
            why = f"在跑实验（{brief}）" if brief else "在跑实验"
        elif st == "unknown":
            why = f"有未识别 GPU 进程（{brief}）" if brief else "有未识别 GPU 进程"
        else:
            why = names.get(st, str(st or "状态未知"))
        return why
    if not low_load:
        return "CPU/内存高负载"
    return disk_risk(lw)


def try_record(cur: dict | None, end: int | None, mode: str, now: int, *,
               ok: bool | None = None, err: str | None = None) -> dict:
    same = isinstance(cur, dict) and ((ok is not None and not end) or LC._same_period(cur.get("lease_end"), end))
    rec: dict[str, Any] = dict(cur) if same and cur is not None else {"lease_end": end}
    if mode == "force":
        rec.pop("preflight", None)
    if ok is None:
        rec[mode] = {"t": now, "ok": None, "err": None}
    else:
        prev = rec[mode] if isinstance(rec.get(mode), dict) else {}
        rec[mode] = {"t": prev.get("t") or now, "done_t": now, "ok": ok, "err": err}
    return rec


def force_preflight(cur: dict | None, end: int, now: float, reason: str, retry_after: float, delays: tuple[int, ...]) -> dict:
    """只读失败独立退避，不能覆盖已经落盘的正式强续。"""
    rec: dict[str, Any] = dict(cur or {})
    if not LC._same_period(rec.get("lease_end"), end):
        rec = {"lease_end": end}
    if "force" in rec:
        return rec
    count = (rec.get("preflight") or {}).get("count", 0) + 1
    gap = delays[min(count, len(delays)) - 1]
    rec["preflight"] = dict(t=round(now), count=count, err=reason, retry_at=now + max(gap, retry_after))
    return rec


def unmark(cur: dict | None, end: int, mode: str) -> dict | None:
    if not isinstance(cur, dict) or not LC._same_period(cur.get("lease_end"), end):
        return cur
    rec = dict(cur)
    rec.pop(mode, None)
    return rec if any(k in rec for k in ("gentle", "force")) else None


def probe_due(now: float, last: float) -> bool:
    return now - last >= PRE_RENEW_MIN_GAP_S


def probe_target(end: float | None, now: float, win_s: float, probed: dict, s: dict) -> int | None:
    if not end or end <= now:
        return None
    if end - win_s - now <= PRE_RENEW_PROBE_S and not LC._same_period(probed.get(s["id"]), end):
        return round(end)
    return None


def session_due(end: float | None, now: float) -> bool:
    return bool(end and 0 < end - now <= SESSION_NOTIFY_DUE_S)


def already_notified(prev: dict, key: str, now: float) -> bool:
    return prev.get("key") == key and now - (prev.get("t") or 0) < 12 * 3600


class GracePlan(NamedTuple):
    same: bool
    keys: set[str]
    jobs: list[str]
    skipped: list[str]
    pending: list[tuple[str, dict]]
    boundary: list[str]


def grace_plan(st_obj: dict, ar: dict, sid: str, hid: str, end: float) -> GracePlan | None:
    run_jobs = [j for j in (st_obj.get("running") or []) if isinstance(j, dict) and not j.get("hold")]
    gs_prev = (ar.get("grace_stop") or {}).get(sid) or (ar.get("grace_stop") or {}).get(hid)
    same_gs = isinstance(gs_prev, dict) and LC._same_period(gs_prev.get("lease_end"), end)
    # 兼容历史无 sent_keys 字段的同租期记录：避免升级瞬间对旧记录整机重发
    legacy_done = same_gs and "sent_keys" not in cast(dict, gs_prev)
    if not run_jobs or legacy_done:
        return None
    prev_keys: set[str] = set(cast(dict, gs_prev).get("sent_keys") or ()) if same_gs else set()
    prev_jobs: list[str] = list(cast(dict, gs_prev).get("jobs") or ()) if same_gs else []
    prev_skipped: list[str] = list(cast(dict, gs_prev).get("skipped") or ()) if same_gs else []
    pending_jobs, skip_bnd = LC._pending_grace_jobs(run_jobs, prev_keys)
    return GracePlan(same_gs, prev_keys, prev_jobs, prev_skipped, pending_jobs, skip_bnd)


def grace_result(plan: GracePlan, end: float, now: float, *, sent: list[str] | None = None,
                 keys: set[str] | None = None, permanent: set[str] | None = None,
                 locked: bool = False, left: float = 0, drain_s: float = 0) -> tuple[dict | None, bool]:
    """未报能力时记下全部待发键。瞬态失败留待补发，提前锁卡且无人收到时撤锁。"""
    if not plan.pending:
        if plan.same:
            return None, False
        return {"lease_end": round(end), "t": round(now), "jobs": [], "sent_keys": [], "skipped": plan.boundary}, False
    if sent is None:
        jobs = plan.jobs
        keys = {key for key, _ in plan.pending}
    else:
        jobs = list(dict.fromkeys([*plan.jobs, *sent]))
    rollback = locked and left > drain_s and not jobs
    if not keys and not permanent:
        return None, rollback
    return {"lease_end": round(end), "t": round(now), "jobs": jobs,
            "sent_keys": sorted(plan.keys | (keys or set()) | (permanent or set())),
            "skipped": list(dict.fromkeys([*plan.skipped, *plan.boundary]))}, rollback


def unresolved(ar_rec: dict, sid: str, hid: str) -> bool:
    return (LC._is_unresolved_submit((ar_rec.get("tried") or {}).get(sid)) or
            (hid != sid and LC._is_unresolved_submit((ar_rec.get("tried") or {}).get(hid))))


def candidate_ready(ar: dict, sid: str, hid: str, end: float | None, now: float, force_s: float) -> bool:
    if not end or end <= now or LC._renew_skipped(ar, sid, hid, end):
        return False
    if any((LC._tried_mode(ar, sid, end, mode) or {}).get("ok") is True for mode in ("gentle", "force")):
        return False
    if end - now <= force_s:
        if (LC._tried_mode(ar, sid, end, "force") or {}).get("ok") is False:
            return False
        if now < (LC._tried_mode(ar, sid, end, "preflight") or {}).get("retry_at", 0):
            return False
    return True


def check_drain(pid: str | None, left: float, drain_s: float, warn_s: float) -> bool:
    return pid is not None and not ((drain_s > 0 and left <= drain_s) or (warn_s > 0 and left <= warn_s))


class RenewDecision(NamedTuple):
    force: bool
    warn: bool
    grace_stop: bool
    gentle: bool
    check_pool_drain: bool


def decision(left: float, is_idle: bool, is_scm: bool, pid: str | None, logged_in: bool,
             gentle_rec: dict | None, force_rec: dict | None, same_warn: bool, warned: dict, *,
             win_s: float, drain_s: float, warn_s: float, grace_s: float, force_s: float) -> RenewDecision:
    if force_s > 0 and left <= force_s:
        return RenewDecision(force_rec is None, False, False, False, False)
    warn = warn_s > 0 and left <= warn_s and not (same_warn and warned.get("kind") in ("force_warn", "auth_lost"))
    grace_win_s = min(grace_s, win_s) if win_s > 0 else 0.0
    grace = is_scm and grace_win_s > force_s and left <= grace_win_s and not is_idle
    gentle = win_s > 0 and left <= win_s and is_idle and gentle_rec is None and logged_in
    return RenewDecision(False, warn, grace, gentle, gentle and check_drain(pid, left, drain_s, warn_s))


def blocking_ids(cur_op: dict | None) -> set[str]:
    """续租阻断只占用原目标，不计操作中新登记的 extra_ids。"""
    raw_done_at = (cur_op or {}).get("done_at")
    done_at_set = set(raw_done_at.keys()) if isinstance(raw_done_at, dict) else set()
    return {str(i) for i in (cur_op.get("ids") or []) if i and str(i) not in done_at_set} if cur_op and cur_op.get("active") else set()


def block_attempt(ar: dict, sid: str, hid: str, end: float) -> tuple[bool, dict | None]:
    if LC._renew_skipped(ar, sid, hid, end):
        return False, None
    gentle_rec = LC._tried_mode(ar, sid, end, "gentle")
    force_rec = LC._tried_mode(ar, sid, end, "force")
    if (gentle_rec and gentle_rec.get("ok") is True) or (force_rec and force_rec.get("ok") is True):
        return False, None
    if (gentle_rec and gentle_rec.get("ok") is None) or (force_rec and force_rec.get("ok") is None):
        return False, None
    return True, gentle_rec


def block_reason(pending: bool, ar_rec: dict, sid: str, hid: str, logged_in: bool,
                 sess: dict, gentle_rec: dict | None) -> str | None:
    if pending:
        return "请先完成远端恢复"
    if unresolved(ar_rec, sid, hid):
        return "上次提交结果未确认，已自动停用待核对"
    if not logged_in:
        if sess.get("tripped"):
            return "平台自动续登已暂停"
        elif sess.get("relogin_state") == "backoff":
            return "平台自动续登等待重试中"
        elif sess.get("relogin_state") == "cooldown":
            return "平台自动续登冷却中"
        elif sess.get("manual_logout"):
            return "平台已手动退出"
        else:
            return "平台未登录" if sess.get("state") == "none" else "平台登录已失效"
    elif gentle_rec is not None:
        err = str(gentle_rec.get("err") or "").strip()
        return f"温和续租已暂停（{err}）" if err else "温和续租已暂停"
    return None


def waiting_jobs(key: str) -> bool:
    return key in {
        "fleet.renew_blk_jobs", "fleet.renew_blk_jobs_fit",
        "fleet.renew_blk_jobs_list", "fleet.renew_blk_jobs_list_more",
    }


def quiet_safe(s: dict, cfg: dict, pid: str | None, res: dict, status: dict, lw: dict | None) -> bool:
    return not (res.get("state") == "held" or res.get("stage") == "held"
                or res.get("interrupt") or LC._external_gpu_proc(status)
                or (not LC._ignore_renew_lw(s, cfg, pid) and (lw or {}).get("risk")))
