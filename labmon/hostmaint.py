"""整机维护。看板只管预约、排空与核验，Windows 动作交给本地独立执行器。"""
from __future__ import annotations

import hashlib
import math
import secrets
import subprocess
from datetime import datetime, timedelta
from typing import Callable

from . import health, i18n, users
from . import caps, config as C, fleetboot, hostcheck, lease, maint, renew, service, state, util, workerctl
from .worker.common import maintenance_override
from .worker.measure import unacct_vram
from .worker.osutil import file_lock

WATCHDOG_WAIT_S = 360
DASHBOARD_MAINT_S = 2700
MAX_FAILURES = 2
ACTIONS = ("manual", "install_and_reboot", "refresh_pause")
PRE = ("scheduled", "draining", "watchdog_wait")
REASONS = {"idle": "没有维护", "scheduled": "已预约维护", "draining": "等待排空",
           "watchdog_wait": "等待看门狗轮询", "executing": "维护中", "rebooting": "等待重启",
           "verifying": "核验恢复条件", "failed": "维护失败，等待核查", "blocked": "连续失败，已停止自动维护",
           "foreign": "维护待接管"}
PUBLIC = ("state", "window_start", "window_end", "deadline", "running", "reboot_risk", "blocked", "reason")


class Conflict(C.ConfigError):
    """已有交易或尚未通过安全核验。"""


def _save(hid: str, e: dict, t: float) -> None:
    with file_lock(C.maintenance_file().with_suffix(".lock")):
        rows = C.maintenance_rows()
        if rows.get(hid) == e:
            return
        lease.need("主机维护")
        e["updated_at"] = t
        rows[hid] = e
        state.save_json(C.maintenance_file(), {"version": 1, "hosts": rows})


def _active(e: dict) -> bool:
    return bool(e.get("id"))


def _foreign(e: dict, own: dict) -> bool:
    """快照可能早于同目标的永久排空或出票，不能仅凭目标相同认领。"""
    if not _active(e):
        return False
    if e["state"] == "foreign" or e.get("board") != lease.ident():
        return True
    if "drain" in own and (e["state"] == "scheduled" or
                           (not e.get("holding") and own["drain"].get("until") is None)):
        return True
    if e["state"] in PRE and any(e.get(k) for k in ("started", "ticket_id", "phase", "stop_intent")):
        return True
    if e["action"] != "manual":
        from . import winmaint
        return (e["state"] not in PRE and not e.get("ticket_id")) or winmaint.conflicts(e)
    return False


def _enabled(h: dict, e: dict) -> bool:
    return (e["dashboard"] == h["maint_dashboard"] and (e["source"] == "manual" or h["maint_auto"])
            and (e["action"] == "manual" or h["maint_win_task"]))


def override_target(operation_id: str) -> str:
    return "maint-" + operation_id


def window(spec: str, t: float) -> tuple[float, float]:
    """最近尚未结束的本地窗口，跨午夜按日历日计算。"""
    start, end = (datetime.strptime(x, "%H:%M").time() for x in spec.split("-"))
    day = datetime.fromtimestamp(t).date()
    for offset in (-1, 0, 1):
        d = day + timedelta(days=offset)
        stop = datetime.combine(d + timedelta(days=int(end <= start)), end).timestamp()
        if stop > t:
            return datetime.combine(d, start).timestamp(), stop
    raise ValueError("维护时间无效")


def trigger(h: dict, w: dict, t: float) -> tuple[str, str] | None:
    if not (h.get("maint_auto") and h.get("maint_dashboard") and w.get("win_ok")):
        return None
    p = w.get("pause_until")
    if p is not None and p <= t + h["maint_before_days"] * 86400:
        return "pause_expiry", f"pause:{p}"
    u = w.get("updates") or {}
    if h.get("maint_security") and not u.get("err") and 0 <= t - (u.get("at") or 0) < hostcheck.TASK_FRESH_S:
        ids = sorted(x["id"] for x in u.get("list") or [] if x["sec"] and not x["driver"])
        if ids:
            return "security_update", hashlib.sha256("\n".join(ids).encode()).hexdigest()
    return None


def _conf(hid: str) -> dict:
    h = next((x for x in C.active_hosts() if x["id"] == hid), None)
    if not h:
        raise KeyError(hid)
    ok, reason = caps.supports(caps.host_caps(h, pool_map={}), "host_maint")
    if not ok:
        raise Conflict(reason)
    return h


def _busy(h: dict) -> bool:
    from . import fleetops, fleetgrab
    ids = {h["id"], h.get("fleet_server")} - {None}
    return bool(ids.intersection(fleetops.busy()) or ids.intersection(renew.state()["res"])
                or any(fleetgrab.grab_active_for(i) for i in ids))


def _plan(h: dict, prev: dict, start: float, end: float, source: str, action: str, by: str,
          t: float, key: str | None = None) -> dict:
    if action not in ACTIONS or source not in ("manual", "pause_expiry", "security_update"):
        raise C.ConfigError("维护动作或来源无效")
    if not all(type(x) in (int, float) and math.isfinite(x) for x in (start, end)) or end <= max(start, t) or end - start > 86400:
        raise C.ConfigError("维护窗口须在一天内且尚未结束")
    if action != "manual" and not (h["maint_dashboard"] and h["maint_win_task"]):
        raise Conflict("未开启本机 Windows 维护任务")
    if prev.get("state") == "blocked" or _active(prev) or _busy(h):
        raise Conflict("已有维护、续租或其他主机操作")
    op = secrets.token_hex(12)
    return {"state": "scheduled", "id": op, "board": lease.ident(), "override_target": override_target(op), "by": by,
            "source": source, "action": action, "trigger": key, "created_at": t,
            "window_start": start, "window_end": end, "deadline": start, "announce": start - 86400,
            "dashboard": h["maint_dashboard"], "owner": C.host_owner(h),
            "failures": prev.get("failures", 0), "deferred": 0, "seen": prev.get("seen", {})}


def _change(hid: str, op: str, by: str, guard: Callable | None, *, start=None, end=None,
            action="manual", source="manual") -> dict:
    lease.need("主机维护")
    with renew._host_lock(hid), C.HOSTS_LOCK:
        if guard:
            guard(hid)
        h = _conf(hid)
        if C.host_owner(h) and C.host_owner(h) != by.lower():
            raise Conflict("仅机主可维护个人主机")
        t = util.now()
        e = C.maintenance_rows().get(hid, {})
        if _foreign(e, {}):
            raise Conflict(REASONS["foreign"])
        if op in ("start", "schedule"):
            C.ensure_not_maintaining(hid)
            if op == "start":
                start, end = t, t + 5 * 3600
            e = _plan(h, e, start, end, source, action, by, t)
        elif op == "cancel" and e.get("state") in PRE and not e.get("release"):
            e["release"] = "cancel"
        elif op == "finish" and _can_finish(e):
            e["finish_by"] = by
        elif op == "reset" and e.get("state") == "blocked" and not _active(e):
            e.update(state="idle", failures=0, reset_by=by)
        else:
            raise Conflict("当前维护阶段不能进行此操作")
        _save(hid, e, t)
        return view(hid, t, entry=e, detail=True)


def schedule(hid: str, *, start: float, end: float, by: str, action="manual", source="manual", guard=None) -> dict:
    return _change(hid, "schedule", by, guard, start=start, end=end, source=source, action=action)


def begin(hid: str, *, by: str, action="manual", guard=None) -> dict:
    return _change(hid, "start", by, guard, action=action)


def cancel(hid: str, *, by: str, guard=None) -> dict:
    return _change(hid, "cancel", by, guard)


def finish(hid: str, *, by: str, guard=None) -> dict:
    return _change(hid, "finish", by, guard)


def reset_breaker(hid: str, *, by: str, guard=None) -> dict:
    return _change(hid, "reset", by, guard)


def _can_finish(e: dict) -> bool:
    return bool(_active(e) and not e.get("release") and e["state"] != "foreign" and e["state"] not in PRE
                and (e["action"] == "manual" or e.get("terminal")))


def view(hid: str, t: float, *, entry: dict | None = None, detail=False, running=0, win=None) -> dict:
    e = C.maintenance_rows().get(hid, {}) if entry is None else entry
    s = e.get("state", "idle")
    w = win or {}
    out = {k: e[k] for k in ("window_start", "window_end", "deadline") if k in e}
    out.update(state=s, reason=REASONS[s], blocked=s == "blocked", running=running, reboot_risk=bool(w.get("reboot_risk")))
    if detail:
        out.update({k: e[k] for k in ("source", "action", "deferred", "last_error", "completed_at", "watchdog_ready_at",
                                      "updated_at", "result", "phase") if k in e})
        out.update(failures=e.get("failures", 0), can_cancel=s in PRE and not e.get("release"),
                   can_finish=_can_finish(e), can_reset=s == "blocked" and not _active(e), pause_until=w.get("pause_until"))
    return out


def observe(host: dict, e: dict, t: float) -> dict:
    st = host.get("status") or {}
    stamp = st.get("t") or 0
    at = stamp - (host.get("clock_skew") or 0)
    fresh = (C.host_online(host) and not host.get("stopped") and host.get("worker_alive") is not False
             and 0 <= t - at < C.STALE_S and st.get("host") == host["id"]
             and all(isinstance(st.get(k), list) for k in ("running", "gpu_procs", "overrides", "external")))
    probe, _ = fleetboot.worker_probe_state(host, maintenance=True)
    clear = fresh and probe in ("idle", "keepalive") and not st.get("external") and not st.get("slots")
    if clear and probe == "keepalive":
        # WSL 进程显存为 [N/A] 时，维护按对应整卡的显存和利用率核验。
        unknown = {p.get("uuid") for p in st["gpu_procs"] if (p.get("mb") or 0) <= 0}
        cards = [g for g in (st.get("info") or {}).get("gpus") or [] if g.get("uuid") in unknown]
        clear = not any(u["busy"] for u in unacct_vram(cards, []).values())
    locks = [o for o in st.get("overrides") or [] if maintenance_override(o)]
    own = {o["kind"]: o for o in locks if o["target"] == e.get("override_target")}
    return {"at": at, "stamp": stamp, "fresh": fresh, "clear": clear, "own": own,
            "foreign": any(o["target"] != e.get("override_target") for o in locks) or _foreign(e, own)}


def _failed(e: dict, why: str) -> None:
    if not e.get("counted"):
        e.update(counted=True, failures=e["failures"] + 1, last_error=why)
    e["state"] = "blocked" if e["failures"] >= MAX_FAILURES else "failed"


def _verified(e: dict, obs: dict, w: dict, r: dict) -> bool:
    if not obs["clear"] or obs["at"] <= e["started"]:
        return False
    if not e["dashboard"] or (e["action"] == "manual" and not e.get("old_boot")):
        return bool(e.get("finish_by"))
    if not w.get("win_ok") or w.get("reboot_pending") is not False or w.get("name") != e.get("machine"):
        return False
    boot = w.get("boot") or 0
    if not boot or min(w["win_sample_at"], obs["at"]) <= max(boot, e["started"], r.get("finished_at") or 0):
        return False
    reboot = boot > e["old_boot"] + (5 if "uptime" in (w.get("boot_source"), e.get("boot_source")) else 0) and boot >= e["started"]
    if e["action"] == "manual":
        return reboot or bool(e.get("finish_by") and not e.get("pending_before"))
    if r.get("phase") not in ("completed", "failed") or not obs.get("bound"):
        return False
    if r["phase"] == "completed" and (abs(r["old_boot"] - e["old_boot"]) > 5
                                      or (r.get("reboot_required") and abs(r["new_boot"] - boot) > 5)):
        return False
    if (r.get("reboot_required") is not False or e.get("pending_before")) and not reboot:
        return False
    return bool(e.get("finish_by") or r.get("phase") == "completed")


def _executing(e: dict, obs: dict, t: float) -> str | None:
    w, r = obs.get("win") or {}, obs.get("receipt") or {}
    if e["action"] != "manual":
        if r.get("nonce") != e["ticket_id"]:
            if t >= e["expires_at"]:
                _failed(e, "receipt_unknown")
            return None
        phase = e["phase"] = r["phase"]
        if phase == "expired":
            _failed(e, "expired")
            e["release"] = "failed"
            return "release"
        if phase in ("failed", "completed"):
            e["terminal"] = True
            if phase == "failed":
                if r.get("error") == "interactive" and r.get("untouched") is True:
                    e["release"] = "defer"
                    return "release"
                _failed(e, r.get("error") or "executor_failed")
            elif not e.get("counted"):
                e["state"] = "verifying"
        elif phase == "reboot_required" and not e.get("counted") and not e.get("stop_accepted"):
            if (obs["clear"] and obs.get("bound") and w.get("boot") and e.get("old_boot")
                    and abs(w["boot"] - e["old_boot"]) <= 5 and w.get("name") == e.get("machine")):
                return "stop"
        elif phase == "rebooting" and not e.get("counted"):
            e["state"] = "rebooting"
    if _verified(e, obs, w, r):
        if e["action"] != "manual" and (r.get("pause_verified") is not True or not r.get("pause_until")
                                        or w.get("pause_until") != r["pause_until"]):
            _failed(e, r.get("error") or "pause_unverified")
        e["release"] = "failed" if e.get("counted") else "success"
        return "release"
    if t - e["started"] >= DASHBOARD_MAINT_S:
        _failed(e, "verification_timeout")
    return None


def step(entry: dict, observation: dict, t: float) -> tuple[dict, str | None]:
    """纯转移。只产生一项待执行动作，调用方先保存意图，再执行。"""
    e, o = dict(entry), observation
    if not _active(e) or e["state"] == "foreign" or o.get("foreign"):
        return e, None
    if e.get("release") or (e["state"] in PRE and t >= e["window_end"]):
        e.setdefault("release", "defer")
        return e, "release"
    if e.get("started") and t >= e["window_end"]:
        e["overdue"] = True
    if o.get("busy"):
        return e, None
    own = o["own"]
    if e["state"] == "scheduled":
        if t < e["window_start"]:
            return e, "deadline" if t >= e["announce"] and "deadline" not in own else None
        if o.get("pool_busy"):
            return e, None
        e.update(state="draining", drain_at=t)
    drain = own.get("drain")
    if e.get("started") and t - e["started"] >= DASHBOARD_MAINT_S and not o["fresh"]:
        _failed(e, "worker_offline")
    if not drain or not o["fresh"]:
        e.pop("sample", None)
        return e, ("hold" if e.get("holding") else "drain") if o["fresh"] else None
    if e.get("holding") and drain.get("until") is not None:
        return e, "hold"
    if e["state"] not in PRE:
        return e, _executing(e, o, t)
    if not o["clear"] or o["at"] < e["drain_at"]:
        e.pop("sample", None)
        return e, None
    if not e.get("sample"):
        e["sample"] = o["stamp"]
        return e, None
    if o["stamp"] <= e["sample"]:
        return e, None
    if e["dashboard"]:
        if not e.get("watchdog_ready_at"):
            return e, "watchdog" if t + WATCHDOG_WAIT_S + 300 < e["window_end"] else None
        if t < e["watchdog_ready_at"] or not o.get("covered"):
            return e, None
    if e["action"] != "manual" and not o.get("bound"):
        return e, None
    if not e.get("holding"):
        e["holding"] = True
        return e, "hold"
    w = o.get("win") or {}
    if e["dashboard"] and w and (not w.get("win_ok") or not w.get("boot") or not w.get("name")):
        return e, None
    if e["action"] != "manual":
        return e, "issue" if t + 300 < e["window_end"] else None
    _start_execution(e, w, t)
    return e, "ready"


def _start_execution(e: dict, w: dict, t: float) -> None:
    e.update(state="executing", started=t, pending_before=w.get("reboot_pending"), machine=w.get("name"), old_boot=w.get("boot"), boot_source=w.get("boot_source"))


def _override(hid: str, e: dict, kind: str, *, remove=False, skew=0, hold=False) -> bool:
    lease.need("维护指令")
    kw = {} if remove else {"until": None if hold else e["window_end"] + skew, "by": "hostmaint"}
    if kind == "deadline" and not remove:
        kw["at"] = e["deadline"] + skew
    return workerctl.override_each("rm" if remove else "add", kind, e["override_target"], [hid], **kw)[0]["rc"] == 0


def _release(h: dict, e: dict, o: dict, t: float) -> dict:
    """按交易撤指令。即使下发时丢过回执，也要等一份更新的 worker 样本。"""
    hid, why = h["id"], e["release"]
    if e.get("issued") and (not e.get("removed") or o["own"]):
        for k in ("deadline", "drain"):
            if k in e["issued"] and not _override(hid, e, k, remove=True):
                return e
        e["removed"] = t
        return e
    if e.get("removed") and (not o["fresh"] or o["at"] <= e["removed"]):
        return e
    if e.get("maint_owner"):
        lease.need("结束看板维护")
        maint.stop("hostmaint", t, expected_owner=e["id"])
    if why == "defer":
        start, end = window(h["maint_window"], t)
        if start <= t:
            start, end = window(h["maint_window"], end)
        return {**{k: e[k] for k in ("source", "action", "by", "trigger", "failures", "seen", "created_at", "dashboard", "owner", "board")},
                "id": e["id"], "override_target": e["override_target"], "state": "scheduled", "window_start": start,
                "window_end": end, "deadline": start, "announce": start - 4 * 3600, "deferred": e["deferred"] + 1}
    seen = dict(e["seen"])
    if e.get("trigger") and why != "failed":
        seen[e["source"]] = e["trigger"]
    failures = 0 if why == "success" else e["failures"]
    return {"state": "blocked" if failures >= MAX_FAILURES else "idle", "seen": seen, "result": why,
            "completed_at": t, "last_error": e.get("last_error"), "failures": failures, "retry_after": e["window_end"]}


def _apply(h: dict, host: dict, e: dict, o: dict, intent: str, t: float) -> dict:
    hid = h["id"]
    lease.need("维护推进")
    if intent == "release":
        return _release(h, e, o, t)
    if intent in ("deadline", "drain", "hold"):
        kind = "drain" if intent == "hold" else intent
        e["issued"] = sorted(set(e.get("issued") or []) | {kind})
        _save(hid, e, t)
        _override(hid, e, kind, skew=host.get("clock_skew") or 0, hold=intent == "hold")
    elif intent == "watchdog":
        e["maint_owner"] = e["id"]
        _save(hid, e, t)
        try:
            lease.need("看板维护")
            maint.start(t + DASHBOARD_MAINT_S, "hostmaint", t, owner=e["id"])
        except C.ConfigError:
            return e
        e.update(state="watchdog_wait", watchdog_ready_at=t + WATCHDOG_WAIT_S)
    elif intent in ("issue", "stop"):
        from . import winmaint
        now = util.now()
        if not (o.get("bound") and o["clear"] and o["covered"] and lease.recent_primary(now)
                and (maint.until(now) or 0) > now + 300 and 0 <= now - o["at"] < C.STALE_S):
            return e
        if intent == "issue":
            with C.HOSTS_LOCK:
                current = _conf(hid)
                if (not _enabled(current, e) or e["owner"] != C.host_owner(current) or _foreign(e, o["own"])
                        or e.get("ticket_id") or now + winmaint.TTL > e["window_end"]):
                    return e
                ticket = winmaint.ticket(e["action"], now)

                def record() -> None:
                    _start_execution(e, o["win"], now)
                    e.update(ticket_id=ticket["nonce"], expires_at=ticket["expires_at"])
                    _save(hid, e, now)

                winmaint.submit(ticket, before_write=record)
        else:
            retry = "stop_intent" in e
            e.setdefault("stop_intent", now)
            _save(hid, e, t)
            winmaint.request_stop(e["ticket_id"], retry=retry)
            e.update(stop_accepted=now, state="rebooting")
    return e


def _advance(host: dict, cfg: dict, t: float, win: dict, pm: dict) -> dict:
    from . import fleetops, winmaint
    hid = host["id"]
    with renew._host_lock(hid):
        with C.HOSTS_LOCK:
            h = _conf(hid)
            e = C.maintenance_rows().get(hid, {})
            if not _active(e):
                reason = trigger(h, win, t)
                if not reason or e.get("state") == "blocked" or t < e.get("retry_after", 0):
                    return e
                src, key = reason
                if observe(host, e, t)["foreign"]:
                    return {"state": "foreign"}
                if e.get("seen", {}).get(src) == key:
                    return e
                action = "install_and_reboot" if h["maint_win_task"] else "manual"
                e = _plan(h, e, *window(h["maint_window"], t), src, action, "hostmaint", t, key)
                _save(hid, e, t)
        o = observe(host, e, t)
        if o["foreign"]:
            e["state"] = "foreign"
            _save(hid, e, t)
            return e
        if e["owner"] != C.host_owner(h):
            raise Conflict("机主已变更")
        if e["state"] in PRE and not _enabled(h, e):
            e["release"] = "cancel"
        o.update(busy=_busy(h), win=win if e["dashboard"] else {}, covered=(maint.until(t) or 0) > t + 300)
        if e["state"] == "scheduled" and t >= e["window_start"]:
            pool = C.host_pool(hid, pm)
            o["pool_busy"] = bool(pool and set(fleetops.pool_draining_hosts(pool["id"], pool_map=pm, hosts_cfg=cfg)) - {hid})
        if e["action"] != "manual":
            ready = host.get("win_maint_ready") if h["maint_win_task"] else winmaint.ready(hid, host, win, t)
            o["bound"] = caps.supports(caps.host_caps(h, pool_map=pm), "win_maint_task",
                                       runtime=caps.HostRuntime(win_maint_ready=bool(ready)))[0]
            o["receipt"] = winmaint.receipt(e.get("ticket_id"))
        nxt, intent = step(e, o, t)
        if intent:
            nxt["intent"] = intent
            _save(hid, nxt, t)
            nxt = _apply(h, host, nxt, o, intent, t)
        _save(hid, nxt, t)
        return nxt


def _summary(old: dict, new: dict) -> i18n.Notice | None:
    if new.get("deferred", 0) > old.get("deferred", 0):
        return i18n.notice("hm_later", time=C.fmt_time(new["window_start"]))
    if new.get("overdue") and not old.get("overdue") and not new.get("release") and not new.get("counted"):
        return i18n.notice("hm_timeout")
    if new.get("state") == old.get("state") == "blocked":
        return None
    if new.get("state") != old.get("state") or new.get("completed_at") != old.get("completed_at"):
        if new["state"] == "idle":
            return i18n.notice({"failed": "hm_partial", "cancel": "hm_cancel"}.get(new.get("result"), "hm_done"))
        if new["state"] != "foreign":
            return i18n.notice("hm_" + new["state"])
    return None


def _announce(host: dict, h: dict, new: dict, msg: i18n.Notice, t: float, snap: dict, pm: dict,
              owner: str | None) -> None:
    hid = host["id"]
    pids = health.active_host_projects(hid, snap, pm)
    affected, names = users.host_project_users(h, pids)
    urgent = new["state"] in ("failed", "blocked") or msg.key in ("notify.hm_timeout", "notify.hm_partial")
    admins = users.admins() if names or urgent else []
    if urgent:
        names.extend([owner] if owner else admins)
    if any(x.get("kind") == "drain" and not maintenance_override(x)
           for x in (host.get("status") or {}).get("overrides") or []) and not _active(new):
        msg = i18n.notice("hm_other", message=msg)
    new.pop("wake", None)
    if affected:
        new["wake"] = {"host": hid, "projects": sorted(affected), "key": f"maint:{hid}:{t}", "msg": msg, "t": t}
    _save(hid, new, t)
    if names or urgent:
        lease.need("维护通知")
        to = sorted({name.lower(): name for name in names}.values())
        admin_names = {name.lower() for name in admins}
        messages = [i18n.notice("hm_result", severity="urgent" if urgent else "info", host=hid, message=msg)]
        if members := [name for name in to if name.lower() not in admin_names]:
            service.notify(messages, cat="host_lease", to=members)
        operators = [name for name in to if name.lower() in admin_names]
        if operators or not to:
            service.notify(messages, cat="service", to=operators or None)


def tick(hosts: list, cfg: dict, t: float, *, lan_ok=True, pool_map=None,
         regs=None, projects=None, host_active=None) -> list[dict]:
    """复用采集结果。普通轮次不发远程指令，不运行推演。"""
    rows = C.maintenance_rows()
    wakes = []
    for host in hosts:
        hid = host["id"]
        h, e = cfg.get(hid) or {}, rows.get(hid, {})
        if not h:
            continue
        w = (hostcheck.view(t) or {}) if h.get("maint_dashboard") or e.get("dashboard") else {}
        if h.get("maint_win_task"):
            from . import winmaint
            host["win_maint_ready"] = winmaint.ready(hid, host, w, t)
            caps.attach_caps(host, h, pool_map=pool_map)
        if not e and not w and not any(maintenance_override(o) for o in (host.get("status") or {}).get("overrides") or []):
            continue
        try:
            if lan_ok and lease.primary() and (_active(e) or trigger(h, w, t)):
                with renew._host_lock(hid):
                    pm = C.pools() if pool_map is None else pool_map
                    new = _advance(host, cfg, t, w, pm)
                    if msg := _summary(e, new):
                        current = dict(regs=regs, projects=projects, host_active_projects=host_active)
                        snap = state.snapshot() if None in current.values() else {}
                        snap.update({k: v for k, v in current.items() if v is not None})
                        snap["hosts"] = hosts
                        _announce(host, h, new, msg, t, snap, pm, e.get("owner") or C.host_owner(h))
                    e = new
            elif observe(host, e, t)["foreign"]:
                e = {"state": "foreign"}
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as err:
            service.log(f"维护 {hid} 暂停推进（{type(err).__name__}）")
        if e.get("wake", {}).get("projects") and t - e["wake"]["t"] < renew.WAKE_KEEP_S:
            wakes.append({k: e["wake"][k] for k in ("key", "host", "msg", "projects")})
        if e or w:
            host["maintenance"] = view(hid, t, entry=e, win=w, running=len((host.get("status") or {}).get("running") or []))
    return wakes


def detail(h: dict, host: dict, t: float) -> dict:
    e = C.maintenance_rows().get(h["id"], {})
    if observe(host or {"id": h["id"]}, e, t)["foreign"]:
        e = {"state": "foreign"}
    return view(h["id"], t, entry=e, detail=True, win=hostcheck.view(t) if h["maint_dashboard"] else None,
                running=len((host.get("status") or {}).get("running") or []))
