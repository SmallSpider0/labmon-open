"""异常停机恢复、候补与提交守卫。状态变换仅返回新记录，由调用方在锁内落盘。"""

from __future__ import annotations

import math
from typing import Any, Callable, Container, Iterable, Iterator, Literal

from .fleet_jobs import _is_unique_attempt_job
from .fleet_lifecycle import _opt_ts, _is_submit_hard_tripped, _is_unresolved_submit, _same_down, _confirmed_down_since

RECOVER_RETRY_DELAYS_S = (120, 300, 600)                # 提交前瞬态错误有限次退避：2m → 5m → 10m（#1096）
RECOVER_FALLBACK_S = 180
MAX_ERR_STREAK = 3


def advance_error_streak(task: dict[str, Any], count_error: bool = True) -> int:
    """已确认失败才计数，档位冷却和池级限流另行排期。"""
    cnt = int(task.get("err_count") or 0) + (1 if count_error else 0)
    task["err_count"] = cnt
    return cnt

DownInfo = tuple[bool, int, float | None]
Candidate = tuple[tuple[float, int, float], float, dict, bool, bool]
Backoff = tuple[bool, int, int, int, int]


def policy(s: dict, ar: dict, boots: dict, matches: Callable[[dict, dict], bool],
           spec: Callable[[str, dict], str | None]) -> dict:
    """首档始终取当前槽位，换人或换池后旧授权失效。"""
    sid = s["id"]
    rec = ar["policies"].get(sid) or {}
    if rec and not matches(rec, s):
        rec = {}
    first = {"pool": s["pool"], "spec": spec(sid, boots) or ""}
    return {"enabled": bool(rec.get("enabled")), "wait_s": rec.get("wait_s", RECOVER_FALLBACK_S),
            "force_ack": bool(rec.get("force_ack")), "targets": [first, *rec.get("fallback_targets", [])]}


def progress_by_id(ar: dict, cfg: dict | None, policies: dict, now: float) -> dict:
    progress = {}
    for sid in ar["platform_fault"].keys() | ar["retry"].keys() | ar["tried"].keys() | ar["paused"].keys():
        if sid not in policies:
            continue
        fault = ar["platform_fault"].get(sid) or {}
        retry = ar["retry"].get(sid) or {}
        tr = ar["tried"].get(sid) or {}
        if tr.get("source") == "renew" and not fault and not retry and sid not in ar["paused"]:
            continue
        policy = policies[sid]
        phase = tr.get("phase") or ("watching" if retry.get("kind") == "pool_full" else "backoff" if retry else "detecting")
        if sid in ar["paused"] or (not tr and (not (cfg or {}).get("auto_recover") or sid in ar["skip"])):
            phase = "paused"
        remaining = max(0, math.ceil(fault["t"] + policy["wait_s"] - now)) if (
            phase == "detecting" and policy.get("enabled") and fault.get("t")) else 0
        next_at = (ar["cooldown"].get(sid) or {}).get("until") if not tr and phase != "paused" else None
        progress[sid] = {"phase": phase, "remaining_s": remaining, "next_check_at": next_at,
                         "tier": tr.get("tier"), "new_sid": tr.get("new_sid"), "followup_task_id": tr.get("followup_task_id")}
        if sid in ar["paused"]:
            progress[sid]["reason"] = ar["paused"][sid]["reason"]
    return progress


def recovery_view(cfg: dict | None, policies: dict, progress_by_host: dict, grab: dict,
                  terminal: Container[str], now: float, fault_recheck_s: float) -> dict:
    progress = {sid: dict(row) for sid, row in progress_by_host.items()}
    for task in grab["tasks"]:
        recovery = task.get("recovery")
        if recovery and task["sid"] in policies and task["status"] not in terminal:
            current = progress.setdefault(task["sid"], {
                "phase": "upgrading", "remaining_s": 0, "tier": recovery["tier"],
                "next_check_at": grab.get("next_check_at") if task["status"] == "waiting" else None,
                "new_sid": task["sid"],
            })
            current["followup_task_id"] = task["id"]
    return {"enabled": bool((cfg or {}).get("auto_recover")), "fault_recheck_s": fault_recheck_s,
            "server_time": now, "policies": policies, "progress": progress}


def next_due(ar: dict, slots: Iterable[dict], pending: set[str], boots: dict, now: float,
             can_restart: Callable[[dict, dict], bool]) -> float | None:
    return min((float((ar["cooldown"].get(s["id"]) or {}).get("until") or now)
                for s in slots if s["id"] in pending and can_restart(s, boots)), default=None)


def fallback_index(intents: Iterable[tuple[str, dict]], job: str, jid: str, pool: str,
                   port: object, gpus: int | None) -> int | None:
    """仅接受唯一尝试名、目标池、实际 SSH 端口和已知回执均相符的登记。"""
    matches = [i for i, (_, tr) in enumerate(intents)
               if tr.get("job_name") == job and _is_unique_attempt_job(job, tr.get("attempt_id"))
               and tr.get("target_pool") == pool and port and str(tr.get("target_port")) == str(port)
               and (not gpus or tr.get("target_gpus") in (None, gpus))
               and (not tr.get("new_job_id") or str(tr["new_job_id"]) == jid)]
    return matches[0] if len(matches) == 1 else None


def pending_indices(pending: list[tuple[str, dict]], registered: Iterable[tuple[str, str, dict, str | None]]) -> Iterator[int]:
    attempts: set[str] = set()
    jobs: set[str] = set()
    for _, jid, _, attempt in registered:
        jobs.add(jid)
        if attempt:
            attempts.add(attempt)
    for index, (sid, tr) in enumerate(pending):
        jid = str(tr.get("new_job_id") or "")
        attempt = tr.get("attempt_id") or sid
        if attempt in attempts or jid in jobs:
            continue
        attempts.add(attempt)
        if jid:
            jobs.add(jid)
        yield index


def clear_guard(tr: dict | None, guard_token: str | None, on_success: bool) -> tuple[bool, dict | None]:
    """拒收仅撤回对应守卫。若是叠加尝试，恢复上一次未决提交的时间。"""
    if not (isinstance(tr, dict) and tr.get("phase") == "submitting"):
        return False, tr
    if not on_success and guard_token is not None and tr.get("guard_token") != guard_token:
        if tr.get("latest_guard_token") == guard_token:
            tr = dict(tr)
            prev_sub = _opt_ts(tr.get("prev_submit_t"))
            if prev_sub is not None:
                tr["submit_t"] = round(prev_sub, 3)
            tr.pop("prev_submit_t", None)
            tr.pop("latest_guard_token", None)
            return True, tr
        return False, tr
    if tr.get("source") != "renew":
        return False, tr
    return True, None


def submitting(d: dict, sid: str, prev: dict | None, since: int | None, ts: int, sub_ts: float,
               source: str, guard_token: str | None, plan: dict | None,
               clone_gpus: Callable[[dict], int]) -> tuple[dict | None, bool]:
    """返回记录与是否新建。空记录表示本次恢复被阻断。"""
    if source == "recover" and (_is_unresolved_submit(prev) or sid in (d.get("skip") or {}) or sid in d.get("paused", {})):
        return None, False
    if source == "renew" and _is_unresolved_submit(prev):
        assert prev is not None
        prev = dict(prev)
        old_sub = _opt_ts(prev.get("submit_t")) or _opt_ts(prev.get("t")) or 0.0
        if sub_ts > old_sub:
            prev["prev_submit_t"] = round(old_sub, 3)
            prev["submit_t"] = sub_ts
            if guard_token is not None:
                prev["latest_guard_token"] = guard_token
        return prev, False
    prev_d = prev or {}
    rec: dict[str, Any] = {
        "since": None if source == "renew" else (since if since is not None else prev_d.get("since")),
        "t": ts if source == "renew" else (prev_d.get("t") or ts),
        "submit_t": sub_ts,
        "source": source,
        "phase": "submitting",
        "submit_sent": True,
        "ok": None,
        "err": None,
    }
    if guard_token is not None:
        rec["guard_token"] = guard_token
    if plan:
        rec.update(tier=plan["tier"], target_port=plan["port"], target_pool=plan["pool"],
                   target_gpus=clone_gpus(plan["c"]), job_name=plan["job"],
                   attempt_id=plan["attempt_id"], live_source=plan.get("live_source", False))
    return rec, True


def refused(prev: dict, attempt_id: str, since: int | None, ts: int) -> dict | None:
    if prev.get("attempt_id") != attempt_id:
        return None
    return {
        "since": since if since is not None else prev.get("since"),
        "t": prev.get("t") or ts,
        "done_t": ts,
        "phase": "refused",
        "submit_sent": False,
        "ok": False,
        "final": True,
        "err": prev.get("err"),
    }


def backoff(prev: dict | None, since: int | None, ts: int, kind: Literal["transient", "pool_full"],
            reason: str, delays: tuple[int, ...]) -> tuple[Backoff, dict | None]:
    """瞬态失败与满卡分别计数，只有瞬态失败耗尽重试次数。"""
    max_att = len(delays)
    history = prev if prev and (since is None or _same_down(prev, since)) else {}
    prev_tr = int(history.get("attempts") or 0)
    prev_pl = int(history.get("pool_attempts") or 0)
    first_at = int(history.get("first_at") or ts)
    idx = prev_pl if kind == "pool_full" else prev_tr
    if kind == "transient" and idx >= max_att:
        return (False, 0, 0, idx, max_att), None
    delay = delays[min(idx, max_att - 1)]
    next_at = ts + delay
    new_tr = prev_tr + (1 if kind == "transient" else 0)
    new_pl = prev_pl + (1 if kind == "pool_full" else 0)
    att = new_pl if kind == "pool_full" else new_tr
    return (True, next_at, delay, att, max_att), {
        "since": since if since is not None else (prev.get("since") if prev else None),
        "kind": kind,
        "attempts": new_tr,
        "pool_attempts": new_pl,
        "first_at": first_at,
        "next_at": next_at,
        "t": ts,
        "reason": reason,
    }


def finished(prev: dict, since: int | None, now: int, phase: str | None, sent: bool,
             ok: bool, final: bool, err: str | None, submit_t: float | None) -> dict:
    st_phase = phase or ("succeeded" if ok else ("uncertain" if sent else "blocked"))
    rec_out: dict[str, Any] = {
        "since": since if since is not None else prev.get("since"),
        "t": prev.get("t") or now,
        "done_t": now,
        "phase": st_phase,
        "submit_sent": sent,
        "ok": ok,
        "final": final,
        "err": err,
    }
    if submit_t is not None:
        rec_out["submit_t"] = round(submit_t, 3)
    if prev.get("source"):
        rec_out["source"] = prev["source"]
    for k in ("tier", "live_source", "new_sid", "followup_task_id", "new_job_id", "clock_offset_s", "target_pool", "target_port",
              "target_gpus", "job_name", "attempt_id"):
        if k in prev:
            rec_out[k] = prev[k]
    return rec_out


def can_clear_try(tr: dict | None, active_sid: bool, ok_ts: float | None) -> bool:
    if not isinstance(tr, dict):
        return False
    if not _is_unresolved_submit(tr):
        return tr.get("ok") is not None or not active_sid
    sub_t = _opt_ts(tr.get("submit_t")) or _opt_ts(tr.get("t"))
    # 跨池后旧主机的在线样本无法证明新作业的提交结果。
    return not active_sid and (tr.get("tier") or 1) == 1 and ok_ts is not None and sub_t is not None and ok_ts > sub_t


def reset_gate(d: dict, sid: str, clear_skip: bool, unfreeze: bool, clear_fault: bool) -> tuple[list[str], dict | None]:
    remove = [key for key, clear in (("cooldown", True), ("checked", True), ("skip", clear_skip),
                                     ("paused", unfreeze), ("platform_fault", clear_fault))
              if clear and sid in (d.get(key) or {})]
    tr = (d.get("tried") or {}).get(sid)
    if isinstance(tr, dict) and tr.get("ok") is False and not _is_submit_hard_tripped(tr):
        remove.append("tried")
        if sid in (d.get("retry") or {}):
            remove.append("retry")
        return remove, None
    rt = (d.get("retry") or {}).get(sid)
    return remove, {**rt, "next_at": 0} if isinstance(rt, dict) and rt.get("next_at") else None


def down_sample(e: dict | None, mine: bool, fleet_sts: dict, sid: str) -> tuple[DownInfo, dict | None]:
    """第二项仅在需要复核宽限时返回，在线与内网不可达均无需读取归档。"""
    if e and isinstance(e.get("health"), dict):
        hl = e["health"]
        st = hl.get("state")
        if st in ("lan", "ok"):
            return (st == "ok", 0, None), None
        return (False, int(hl.get("fails") or 0), hl.get("since")), hl
    if mine:
        return (False, 0, None), None
    fst = fleet_sts.get(sid) or {}
    fails = int(fst.get("fails") or 0)
    if fails == 0 and not fst.get("down") and (fst.get("sample") or fst.get("last")):
        return (True, 0, None), None
    return (False, fails, fst.get("since")), {}


def down_info(sample: DownInfo, health: dict, grace: dict | None) -> DownInfo:
    if grace is not None:
        return sample if grace.get("allow_recover") else (False, 0, None)
    if health.get("state") == "renew" and not health.get("grace") and not health.get("allow_recover"):
        return False, 0, None
    return sample


def down_candidate(s: dict, info: DownInfo, ar: dict, now: float, down_s: float) -> tuple[float | None, list[str]]:
    sid = s["id"]
    if info[0]:
        clear = any(sid in ar[k] for k in ("tried", "retry", "warned", "cooldown", "platform_fault", "wake", "checked"))
        return None, [sid] if clear else []
    since = _confirmed_down_since(info, now, down_s)
    if since is None or sid in ar.get("paused", {}) or not s.get("job"):
        return None, []
    return since, []


def rank_candidate(s: dict, since: float, ar: dict, checked: dict, now: float, auto_recover: bool,
                   cfg: dict | None, is_private: Callable[[dict, str | None], bool], *, returning: bool = False) -> Candidate | None:
    sid = s["id"]
    cd = ar["cooldown"].get(sid)
    if isinstance(cd, dict) and now < float(cd.get("until") or 0):
        return None
    restart_enabled = not returning and auto_recover and sid not in ar["skip"]
    tried_rec = ar["tried"].get(sid)
    if restart_enabled and (_is_unresolved_submit(tried_rec) or _same_down(tried_rec, since)):
        return None
    is_fault = bool(ar["platform_fault"].get(sid))
    if not restart_enabled and is_fault and not returning:
        return None
    waked = sid in ar["wake"]
    in_retry = _same_down(ar["retry"].get(sid), since)
    is_public = not is_private(cfg, s.get("pool")) if cfg else True
    if waked:
        tier = 0
    elif (is_fault or in_retry) and is_public:
        tier = 1
    elif is_fault or in_retry:
        tier = 2
    elif is_public:
        tier = 3
    else:
        tier = 4
    last_checked = float(checked[sid]) if sid in checked else -1.0
    return (last_checked, tier, since), since, s, restart_enabled, is_fault


def ordered(candidates: list[Candidate]) -> list[tuple[float, dict, bool, bool]]:
    return [(since, s, restart, fault) for _, since, s, restart, fault in sorted(candidates, key=lambda x: x[0])]


def before_cutoff(now: float | None, cutoff: float | None) -> bool:
    return not (now is not None and cutoff is not None and now >= cutoff)


def defer_borrow(sid: str, ar: dict, down_since: float | None) -> bool:
    if sid in (ar.get("skip") or {}) or sid in (ar.get("paused") or {}):
        return False
    tried_rec = (ar.get("tried") or {}).get(sid)
    if _is_unresolved_submit(tried_rec):
        return False
    if isinstance(tried_rec, dict) and tried_rec.get("ok") is False:
        if down_since is None or _same_down(tried_rec, down_since):
            return False
    return True


def bound_known_id(slot: dict, boot_rec: dict, known_id: str,
                   clone_port_ok: Callable[[dict, str | int], bool]) -> tuple[str, bool, str | None]:
    if boot_rec.get("job") not in (None, "") and boot_rec.get("job") != slot.get("job"):
        return known_id, False, "开机参数作业名与当前登记不一致"
    if boot_rec.get("holder") not in (None, "") and slot.get("holder") not in (None, "") and boot_rec.get("holder") != slot.get("holder"):
        return known_id, False, "开机参数持有人与当前登记不一致"
    if boot_rec.get("pool") not in (None, "") and boot_rec.get("pool") != slot.get("pool"):
        return known_id, False, "开机参数资源池与当前登记不一致"
    p22 = (boot_rec.get("ports") or {}).get("22") if isinstance(boot_rec.get("ports"), dict) else None
    if p22 not in (None, "") and slot.get("port") not in (None, "") and str(p22) != str(slot.get("port")):
        return known_id, False, "开机参数端口与当前登记不一致"
    if boot_rec.get("clone_job") not in (None, "") and str(boot_rec.get("clone_job")) != known_id:
        return known_id, False, "克隆关联作业 id 与当前 job_id 不一致"
    clone = boot_rec.get("clone")
    if isinstance(clone, dict) and clone:
        if clone.get("taskName") not in (None, "") and clone.get("taskName") != slot.get("job"):
            return known_id, False, "克隆配置作业名与当前登记不一致"
        if slot.get("port") not in (None, "") and clone.get("cloneTaskRoleVOList") and not clone_port_ok(clone, slot["port"]):
            return known_id, False, "克隆配置端口与当前登记不一致"
    return known_id, True, None


def borrow_stop_snapshot(sid: str, identity: dict, since: float, ar: dict, plat: dict, returning: bool, now: float) -> dict:
    """轻巡检证据只给本次归还。更新的盘点、活跃作业或查询失败均阻断旧结论。"""
    checked = (ar.get("checked") or {}).get(sid, 0)
    cd = (ar.get("cooldown") or {}).get(sid) or {}
    rec = cd.get("return_stop") or {}
    tr = (ar.get("tried") or {}).get(sid) or {}
    if _is_unresolved_submit(tr) and (returning or tr.get("submit_sent") or tr.get("phase")):
        return {}
    if checked <= (plat.get("t") or 0):
        ev = (plat.get("stopped_evidence") or {}).get(sid) or {}
        if returning and (plat.get("partial") or (ev.get("confirmed_at") or 0) < max(identity["borrow_since"], since)
                          or str(ev.get("job_id") or "") != str(identity["job_id"] or "")):
            return {}
        slot = identity["server"]
        if any(row.get("sid") == sid or (row.get("name") == slot["job"] and row.get("pool") == slot["pool"]
               and str(row.get("port") or slot["port"]) == str(slot["port"])) for row in plat.get("running") or []):
            return {}
        return plat
    if (not returning or checked != cd.get("t") or now >= (cd.get("until") or 0)
            or rec.get("since") != since or rec.get("identity") != identity):
        return {}
    ev = dict(identity_ok=True, confirmed_at=checked, job_id=identity["job_id"], source="roles")
    return dict(t=checked, stopped=[sid], stopped_evidence={sid: ev})


def session_ready(sess: dict) -> bool:
    """自动运维只沿用有效会话，不能越过续登保护。"""
    return bool(sess.get("logged_in") and sess.get("state") in ("ok", "expiring")
                and not (sess.get("manual_logout") or sess.get("tripped"))
                and sess.get("relogin_state") in (None, "ok", "off"))


def next_reconcile(st: dict) -> tuple[float, str] | None:
    """所有未决提交共用巡检节奏，切主冻结、停旧在途和次数耗尽的任务只留人工入口。"""
    due = []
    gap = st["settings"]["interval_s"]
    floor = max(st.get("reconcile_after") or 0, st.get("next_check_at") or 0, (st.get("last_check") or {}).get("t", 0) + gap)
    for task in st["tasks"]:
        if task.get("status") != "needs_reconcile":
            continue
        a = task.get("attempt") or {}
        if (not a.get("submit_sent") or a.get("refused") or a.get("old_stop_sent") or a.get("manual_only")
                or a.get("checks", 0) >= len(RECOVER_RETRY_DELAYS_S) or not a.get("submit_at")):
            continue
        first = max(a["submit_at"], task.get("updated_at") or 0) + max(gap, RECOVER_RETRY_DELAYS_S[0])
        due.append((max(floor, first, a.get("check_after") or 0), task["id"]))
    return min(due, default=None)


def _due_reconcile(st: dict, now: float) -> dict | None:
    due = next_reconcile(st)
    if not due or due[0] > now:
        return None
    return next(x for x in st["tasks"] if x["id"] == due[1])


def defer_reconcile(st: dict, now: float, note: str) -> None:
    """只推迟巡检，不改提交证据、核对时间或剩余次数。"""
    task = _due_reconcile(st, now)
    if task:
        st["reconcile_after"] = now + st["settings"]["interval_s"]
        task.update(rev=task.get("rev", 0) + 1, last_note=note)


def reserve_reconcile(st: dict, now: float) -> dict | None:
    """在首个网络请求之前持久化本轮配额与下一轮下限，重启也不连查。"""
    task = _due_reconcile(st, now)
    if not task:
        return None
    att = task["attempt"]
    n = att.get("checks", 0) + 1
    att.update(checks=n, check_after=now + RECOVER_RETRY_DELAYS_S[min(n, len(RECOVER_RETRY_DELAYS_S) - 1)],
               reconcile_no_new_job=False, reconcile_new_state="unknown", old_stopped=False)
    task.update(rev=task.get("rev", 0) + 1, updated_at=round(now), last_note="正在只读核对提交结果")
    st["reconcile_after"] = now + st["settings"]["interval_s"]
    return task
