"""持续异常推送（alert_step）、连通状态与租期的判定，看板主机（overview.health）、组内服务器（fleet.record）与项目页（collect.build）共用：
掉线与恢复（link_step）、按主机能力生成掉线原因与事件正文（host_down_why、host_down_event_msg）、
换了新容器（container_step）、租期到期时刻与提醒档（lease_end、lease_due）。
每台的连通状态 hs 由调用方存：fails（连续连不上几次）、since（第一次连不上的时刻）、down（掉线原因，None 为没掉线）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Mapping, TypedDict, cast

from .i18n import Notice, notice, notice_parts
from .config import fmt_dur, fmt_time, host_pool, parse_time, relaunch_state, worker_on
from .worker.keepalive import ka_card_stuck
from .worker.pure import _fin, source_host

if TYPE_CHECKING:
    from .caps import HostCaps

ALERT_COOLDOWN_S = 1800        # 恢复后同档异常在此期间合并
DOWN_S = 150                   # 连不上持续这么久（约 3 轮采集）才算掉线，网络抖一下不报
LEASE_WARN_H = (24, 6)         # 租期到期前这么多小时各提醒一次
LEASE_DEADLINE_MARGIN_S = 15 * 60  # 外租短租主机到期前安全缓冲（秒，缺省 15 分钟），自动下发给 worker 作为 deadline 准入保护


@dataclass(frozen=True)
class AlertEvent:
    phase: Literal["first", "escalate", "recover"]
    since: float
    recipients: tuple[str, ...] = ()


@dataclass(frozen=True)
class CollectionSample:
    bad: bool | None
    stamp: float
    since: float | None = None
    last_error: float = 0


def _queue_projects(queues) -> set[str]:
    return {str(q["project"]) for q in queues if isinstance(q, dict) and q.get("project")
            and not q.get("empty") and not q.get("sleeping")}


def status_active_projects(st: dict | None, *, for_wake: bool = False) -> set[str]:
    """单机活跃项目。采集唤醒还跟踪占位任务和本机消费的共享清单。"""
    if not isinstance(st, dict):
        return set()
    pids: set[str] = set()
    for j in st.get("running") or []:
        if isinstance(j, dict) and j.get("project") and (for_wake or not j.get("hold")):
            pids.add(str(j["project"]))
    for j in st.get("waiting") or []:
        if isinstance(j, dict) and j.get("project"):
            pids.add(str(j["project"]))
    pids.update(_queue_projects(st.get("queues") or []))
    if for_wake:
        pids.update(_queue_projects(st.get("shared_lists") or []))
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if isinstance(ln, dict) and ln.get("project") and ln.get("jobs") and not ln.get("proxy"):
            pids.add(str(ln["project"]))
    return pids


def active_host_projects(hid: str, snap: dict | None, pool_map: dict | None = None) -> set[str]:
    """主机在跑、排队和所属池待跑项目。仅缺实时状态时沿用掉线前的活跃项目。"""
    if not snap:
        return set()
    hosts = snap.get("hosts") or []
    host = next((h for h in hosts if h.get("id") == hid), {})
    st = host.get("status")
    pids = status_active_projects(st)
    if not isinstance(st, dict):
        pids.update((snap.get("host_active_projects") or {}).get(hid) or [])
    pool = host.get("pool_id") or (host_pool(hid, pool_map or {}) or {}).get("id")
    targets = {hid}
    if pool:
        targets.add(source_host(pool))
        for h in hosts:
            shared = (h.get("status") or {}).get("shared_lists") or []
            pids.update(_queue_projects(q for q in shared if q.get("pool") == pool))
    for r in snap.get("regs") or []:
        if r.get("host") in targets or (pool and r.get("pool_id") == pool):
            pids.update(_queue_projects(r.get("queues") or []))
    for p in snap.get("projects") or []:
        if p.get("id") and any(ln.get("host") in targets and not ln.get("returned")
                               and ((ln.get("run") or 0) > 0 or (ln.get("unfinished") or 0) > 0)
                               for ln in p.get("lanes") or []):
            pids.add(p["id"])
    return pids


def alert_step(s: dict, bad: bool | None, t: float, *, first_s: float = 0, min_hits: int = 1,
               escalate_s: float | None = None, failures: int = 0, escalate_hits: int | None = None,
               since: float | None = None) -> AlertEvent | None:
    """每个对象、异常各存一份 JSON。True 命中，False 健康，None 未核实，打断连续采样但不解除已报异常。
    since 可传已知异常起点（统一换到看板时钟）。failures 只计实际操作失败，不能拿轮询次数代替。
    level 记已触发档位；发送成功后调用方将实际收件人并入 sent。恢复后半小时内复发只报更高档位。
    """
    if bad is not True:
        if "since" not in s:
            return None
        s["hits"] = 0
        s["good"] = s.get("good", 0) + 1 if bad is False else 0
        if s.get("level") and s["good"] < 2:
            return None
        sent = tuple(s.get("sent", ()))
        start = s.pop("since")
        if sent:
            level = s["level"]
            s.clear()
            s.update(recovered=t, previous=level)
            return AlertEvent("recover", start, sent)
        for k in ("level", "good", "hits", "merged", "sent"):
            s.pop(k, None)
        return None

    if "since" not in s:
        s["since"] = t
        if "recovered" in s and t - s["recovered"] < ALERT_COOLDOWN_S:
            s["merged"] = s["previous"]
    s["good"] = 0
    s["hits"] = s.get("hits", 0) + 1
    # 已知起点可能被新样本修正。触发后保留原起点匹配异步回执，按本轮实际时长判升级。
    if since is not None and not s.get("level"):
        s["since"] = since
    duration = t - (s["since"] if since is None else since)
    if duration < first_s or s["hits"] < min_hits:
        return None
    urgent = ((escalate_s is not None and duration >= escalate_s)
              or (escalate_hits is not None and failures >= escalate_hits))
    level = 2 if urgent else 1
    if level <= max(s.get("level", 0), s.get("merged", 0)):
        return None
    s["level"] = level
    return AlertEvent("escalate" if urgent else "first", s["since"])


_WORKER_RULES: dict[str, tuple[str, dict[str, Any]]] = {
    "slow": ("alert_slow", dict(first_s=900, min_hits=2, escalate_s=3600)),
    "missing": ("alert_missing", dict(first_s=600, escalate_s=3600)),
    "relaunch": ("alert_relaunch", dict(escalate_hits=2)),
    "broken": ("alert_broken", dict(first_s=300, min_hits=3, escalate_s=1800)),
    "ka_stuck": ("alert_ka_stuck", dict(first_s=300, escalate_s=1800)),
    "gate": ("alert_gate", dict(first_s=600, escalate_s=3600)),
    "disk_gate": ("alert_disk_gate", dict(first_s=600, escalate_s=3600)),
    "gpus_stale": ("alert_gpus_stale", dict(first_s=600, escalate_s=3600)),
    "oom": ("alert_oom", {}),
}


def dur_notice(seconds: float) -> Notice:
    """将 config.fmt_dur 的中文时长转为可按语言渲染的 Notice（health/overview/hostcheck 共用）。"""
    value, unit = fmt_dur(seconds).split()
    return notice({"秒": "hc_sec", "分钟": "hc_min", "小时": "hc_hour", "天": "hc_day"}[unit], n=value)


_OOM_WINDOW = 1800


def job_needs_gpu(j: Mapping[str, Any]) -> bool:
    """已补全用卡信息的快照任务，未声明卡数时沿用默认要卡口径。"""
    return not j.get("hold") and not j.get("no_gpu") and j.get("gpu_n") != 0 and j.get("gpus") != []


def _oom_window(w: dict, e: dict, t: float) -> tuple[int, int]:
    """容器累计杀进程数只取差值。用量尾行会重复读，按运行去重，任务与计数两种证据不相加。"""
    info = e["status"].get("info") or {}
    raw = (info.get("mem") or {}).get("oom_kill")
    n = int(raw) if raw is not None and _fin(raw) and raw >= 0 else None
    prev, at = w.get("oom_count"), w.get("oom_at", 0)
    started = info.get("started")
    reset = container_changed(w.get("oom_started"), started)
    if started:
        w["oom_started"] = started
    if reset or (n is not None and prev is not None and n < prev):
        prev = None
        w.pop("oom_count", None)
        w.pop("oom_hits", None)
        w.pop("oom_tasks_until", None)
    hits = [row for row in w.get("oom_hits", ()) if row[0] >= t - _OOM_WINDOW]
    if n is not None:
        if prev is not None and n > prev and t - at <= _OOM_WINDOW:
            hits.append([t, n - prev])
        w.update(oom_count=n, oom_at=t)
    w["oom_hits"] = hits
    now = e.get("clock") or t
    tasks = {(r.get("t0"), r.get("name"), r.get("root"), r.get("queue"), r.get("attempt_id")): r["t1"]
             for r in e.get("done") or () if r.get("oom") == "ram" and not r.get("proxy")
             and max(now - _OOM_WINDOW, started or 0) <= (r.get("t1") or 0) <= now}
    # 快照只带用量尾行。只留倒数第二次中断的窗口截止时刻，避免行被挤出后误报恢复。
    if len(tasks) >= 2:
        w["oom_tasks_until"] = t + _OOM_WINDOW - (now - sorted(tasks.values())[-2])
    return sum(count for _, count in hits), len(tasks)


def _resource_hits(w: dict, e: dict, t: float) -> tuple[dict[str, bool], str]:
    """仅从新鲜的 worker 状态取停放结论，不在看板重算水位。"""
    st = e["status"]
    info = st.get("info") or {}
    waiting = [j for j in st.get("waiting") or () if not j.get("held") and not j.get("elsewhere") and not j.get("dep")]
    stuck = (st.get("keepalive") or {}).get("stuck")
    affected = ka_card_stuck(stuck) and any(job_needs_gpu(j) for jobs in (waiting, st.get("running") or ()) for j in jobs)
    if stuck and not affected:
        w["ka_idle_at"] = t
    if not info.get("gpus_stale") and "gpus" in info:
        w["has_gpu"] = bool(info["gpus"])
    kills, tasks = _oom_window(w, e, t)
    detail = notice("alert_oom_kills", count=kills) if kills >= 2 else notice("alert_oom_tasks", count=tasks)
    return {
        "ka_stuck": affected,
        "gate": bool(waiting) and bool((st.get("gate") or {}).get("on")),
        "disk_gate": bool(waiting) and bool((st.get("disk_gate") or {}).get("on")),
        "gpus_stale": bool((info.get("gpus") or w.get("has_gpu") or info.get("gpu_backend")) and info.get("gpus_stale")),
        "oom": kills >= 2 or w.get("oom_tasks_until", -1) >= t,
    }, detail


def worker_alerts(w: dict, e: dict, t: float, rec: dict, *, paused: bool) -> list[tuple[str, AlertEvent, str]]:
    """只消费快照与最近一次拉起结果。异常之间不能互证恢复，只有新鲜状态能解除告警。"""
    st = e.get("status") or {}
    running = worker_on(e)
    can_relaunch = relaunch_state(e)["can_relaunch"]
    healthy = bool(e.get("worker_up") and st and not e.get("status_error") and e.get("worker_alive") is not False)
    # Agent 可能连续读到同一份缓存。进程探活需两次采样，恢复还需两次状态更新。
    if not paused and e.get("clock") and w.get("clock") == e["clock"]:
        return []
    w["clock"] = e.get("clock") if not paused else None
    if healthy and not paused:
        if w.get("updated") == st["t"]:
            return []
        w["updated"] = st["t"]
    else:
        w.pop("updated", None)
    if not paused and (running or st or e.get("status_error")):
        w["deployed"] = True
    if not paused and running and not e.get("status_error"):
        w["seen"] = True

    # 同一个拉起结果在冷却期间会读到多次。正常采集、拉起成功均中断连续失败。
    if not paused and rec and rec["t"] != w.get("attempt"):
        w["attempt"] = rec["t"]
        if rec["rc"] and can_relaunch:
            w["failures"] = w.get("failures", 0) + 1
            w["rc"] = rec["rc"]
        else:
            w["failures"] = 0
        if not rec["rc"]:
            w["deployed"] = True
    if not paused and (healthy or not e.get("auto")):
        w["failures"] = 0
    down = bool(not running and not e.get("status_error") and (w.get("seen") or (can_relaunch and w.get("deployed"))))
    hits = {"slow": bool(e.get("worker_slow")), "broken": bool(e.get("status_error")),
            "missing": down, "relaunch": down and can_relaunch and bool(w.get("failures"))}
    oom_detail = ""
    if healthy and not paused:
        resources, oom_detail = _resource_hits(w, e, t)
        hits.update(resources)
    out = []
    for kind, (_, rule) in _WORKER_RULES.items():
        bad = None
        if not paused and (hits.get(kind) or healthy):
            bad = hits[kind]
            if kind == "oom" and not bad and "oom_count" in w and w.get("oom_at") != t:
                bad = None  # 本轮没有有效计数，不能确认先前的容器 OOM 已恢复。
        if bad is not True and kind not in w:
            continue
        s = w.setdefault(kind, {})
        since = None
        if kind == "slow" and st and "age" in e:
            since = t - e["age"]
        elif kind == "ka_stuck" and bad:
            start = st["keepalive"]["stuck"].get("t0")
            if _fin(start):
                since = max(w.get("ka_idle_at", 0), t - max(0, (e.get("clock") or t) - start))
        elif kind == "relaunch" and rec and "since" not in s:
            since = min(t, rec["t"])
        ev = alert_step(s, bad, t, since=since, failures=w.get("failures", 0), **rule)
        if ev:
            line = oom_detail if kind == "oom" and ev.phase != "recover" else _worker_detail(kind, ev, e, w, t)
            out.append((kind, ev, line))
    return out


def tmp_space_notice(space: dict) -> Notice:
    free = f"{space['free']:.1f}"
    if "quota" in space:
        return notice("tmp_host_free", quota=f"{space['quota']:.1f}", free=free)
    return notice("tmp_free", free=free)


def _worker_detail(kind: str, ev: AlertEvent, e: dict, w: dict, t: float) -> Notice:
    elapsed = dur_notice(t - ev.since)
    if ev.phase == "recover":
        return notice("alert_dur", elapsed=elapsed)
    if kind == "disk_gate":
        gate = e["status"]["disk_gate"]
        if gate.get("tmp_space"):
            return notice("alert_tmp_space", detail=tmp_space_notice(gate["tmp_space"]), elapsed=elapsed)
        return notice("alert_tmp_detail" if gate.get("tmp") else "alert_work_detail", elapsed=elapsed)
    if kind == "slow":
        age = dur_notice(e.get("age", t - ev.since))
        return notice("alert_slow_age", age=age)
    if kind == "relaunch":
        return notice("alert_relaunch_fail", count=w["failures"], rc=w["rc"])
    if kind == "broken":
        return notice("alert_broken_age", elapsed=elapsed)
    if kind == "missing":
        return notice("alert_missing_age", elapsed=elapsed)
    return notice("alert_dur", elapsed=elapsed)


def _alert_target(hid: str) -> str:
    fixed = {"共享盘": "alert_target_shared_disk", "工作台": "alert_target_overview", "组内服务器": "alert_target_fleet"}
    if hid in fixed:
        return notice(fixed[hid])
    if hid.startswith("项目 "):
        return notice("alert_target_project", id=hid[3:])
    return hid


def alert_summary(kind: str, phase: str, details: list[tuple[str, str]], *, lang: str = "zh-CN") -> Notice:
    """仅合并同收件人、同阶段的异常，处置建议只写一次。返回可按语言延迟渲染的 Notice。"""
    title_key = {"disk": "alert_disk", "collect": "alert_collect"}.get(kind) or _WORKER_RULES[kind][0]
    title = notice(title_key)
    suffix = "" if phase == "first" else notice("alert_phase_" + phase)
    unit = notice("alert_unit_item" if kind in ("disk", "collect") else "alert_unit_host")
    count = notice("alert_count", count=len(details), unit=unit) if len(details) > 1 else ""
    by_detail: dict[str, list[str]] = {}
    for hid, line in details[:5]:
        by_detail.setdefault(line, []).append(hid)
    if kind == "disk":
        lines: str = details[0][1]
    else:
        groups: list[str] = [
            notice("alert_group", ids=notice_parts([_alert_target(i) for i in ids], separator="list_parts"), line=line)
            for line, ids in by_detail.items()
        ]
        lines = notice_parts(groups)
    more: str = notice("alert_more", count=len(details) - 5, unit=unit) if len(details) > 5 else ""
    tip: str = notice("alert_tip_" + kind) if phase != "recover" and kind in ("slow", "missing", "broken") else ""
    msg = notice("alert_summary", heading=title, suffix=suffix, count=count, lines=lines, more=more, tip=tip)
    if lang != "zh-CN":
        msg = Notice(msg.render(lang), msg.key, msg.params)
    if phase == "recover":
        msg.severity = "info"
    return msg


class LinkState(TypedDict, total=False):
    ok_streak: int
    link_recovered: float
    link_muted: bool | Literal["cooldown", "idle"]
    fails: int
    since: float | None
    down: str | None
    started: float | None
    warned: list[int]
    lease_end: int


class _Warned(TypedDict):
    warned: list[int]


class ContainerEvent(TypedDict):
    kind: Literal["container_new"]
    msg: str
    started: int


DEPLOY_GRACE_S = 90


def deploying(t: float) -> bool:
    from . import deploy
    started = deploy.RUNNING.get("started")
    return bool(started and 0 <= t - started < DEPLOY_GRACE_S)


def link_step(hs: LinkState, ok: bool | None, t: float, down_s: float = DOWN_S, *, prior_ok: bool = False) -> Literal["down", "up", "retry"] | None:
    """连通状态（唯一一处）：记下这一次探测，返回 "down"（这次刚够掉线：连续至少 2 次、
    持续 down_s 秒连不上，缺省 DOWN_S）、"up"（掉线后连续两次连通）或 None。判掉线后由调用方写 hs["down"] = 原因；since 留到恢复后再清。
    "retry" 表示维护时静音的掉线仍在持续，仅复核通知，不重复记事件。
    prior_ok 表示本次探测前已另行确认连通（平台操作善后），本次也成功才恢复。
    ok 为 None 是这次没探（本机不在内网）：不计连不上，还没判掉线的计数清零（离开内网前那一次连不上不算数，回来后重新计）。"""
    if not ok:
        hs["ok_streak"] = 0
    if ok is False and deploying(t):
        return None
    if ok is None:
        if not hs.get("down"):
            hs["fails"] = 0
        return None
    if ok:
        if not hs.get("down"):
            hs["fails"] = 0
            return None
        hs["ok_streak"] = (1 if prior_ok else hs.get("ok_streak", 0)) + 1
        if hs["ok_streak"] < 2:
            return None
        hs.update(fails=0, down=None, ok_streak=0)
        if not hs.get("link_muted"):
            hs["link_recovered"] = t
        return "up"
    hs["fails"] = hs.get("fails", 0) + 1
    if hs["fails"] == 1:
        hs["since"] = t
    if TYPE_CHECKING:
        # 首次失败写入 since，连续失败期间沿用。
        assert "since" in hs and hs["since"] is not None
    if hs.get("down") and hs.get("link_muted") is True:
        return "retry"
    if hs["fails"] >= 2 and t - hs["since"] >= down_s and not hs.get("down"):
        # 仍返回真实状态跃迁供事件和调度使用，同轮掉线、恢复成对静音。
        hs["link_muted"] = "cooldown" if "link_recovered" in hs and t - hs["link_recovered"] < ALERT_COOLDOWN_S else False
        return "down"
    return None


def link_quiet(hs: LinkState, step: str, maintenance: bool) -> bool:
    """维护只暂缓掉线推送，冷却期复发则整轮静音。恢复时清掉本轮标记。"""
    if step == "up":
        return bool(hs.pop("link_muted", False)) or maintenance
    if hs.get("link_muted") == "cooldown":
        return True
    hs["link_muted"] = maintenance
    return maintenance


def host_down_why(caps: HostCaps, *, lease_expired: bool = False, platform_up: bool | None = None) -> str:
    """按主机能力 caps 生成贴合连通方式与平台类型的掉线原因与处置（唯一实现，#690 U8 + S3）。
    overview.health 记入 hs['down'] 与 host_down 事件；项目页 host_down 告警由 collect.host_down_alert 共用同口径。"""
    if lease_expired:
        return notice("expired_external") if caps.platform_ops == "remind" else notice("expired")
    if caps.platform_ops == "scm" and platform_up is False:
        return notice("platform_down")
    if caps.platform_ops == "scm" and platform_up is True:
        return notice("platform_up")
    if caps.link == "agent":
        return notice("agent_down")
    if caps.link == "push":
        return notice("push_down")
    return notice("ssh_down")


def host_down_event_msg(caps: HostCaps, label: str, since: float, why: str) -> str:
    """按主机能力 caps 生成工作台 host_down 事件与通知正文（唯一实现，#690 U8 + S3）。"""
    return down_notice(label, since, why, unreachable=caps.link not in ("agent", "push"))


def down_notice(label: str, since: float, why: str, *, unreachable: bool = False) -> str:
    return notice("unreachable" if unreachable else "down", severity="urgent", title="down_title", title_params={"host": label},
                  at=fmt_time(since, date=False), why=why)


def up_notice(label: str, seconds: float) -> str:
    return notice("up", severity="info", title="up_title", title_params={"host": label}, minutes=round(seconds / 60))


def lease_severity(end: float, t: float) -> str:
    return "urgent" if end - t <= min(LEASE_WARN_H) * 3600 else "warn"


def lease_notice(label: str, end: float, t: float, hint: str) -> str:
    return notice("lease", severity=lease_severity(end, t), title="lease_title", title_params={"host": label},
                  hours=f"{(end - t) / 3600:.0f}", at=fmt_time(end), hint=notice(hint))


def lease_end(started: float | None, days: float | str | None, until: str | float | None = None) -> float | None:
    """租期到期时刻：优先取显式绝对到期时刻 until（外平台租机 lease_until），否则取容器启动（或作业创建）时刻加 lease_days 天。"""
    if until is not None and until != "":
        if isinstance(until, (int, float)) and not isinstance(until, bool):
            return float(until)
        return parse_time(str(until))
    return started + float(days) * 86400 if started and days else None


def lease_deadline(until: str | float | None, margin_s: float = LEASE_DEADLINE_MARGIN_S) -> int | None:
    """外租短租主机（配置了 lease_until 的非 SCM 主机）的自动准入截止时刻（epoch 秒，唯一实现）：
    复用 lease_end 解析到期时刻，并提前 margin_s（缺省 15 分钟）作为安全缓冲；无有效租期返回 None。"""
    end = lease_end(None, None, until)
    return round(end - margin_s) if end is not None else None


def container_changed(previous: float | None, started: float | None) -> bool:
    return bool(previous and started and abs(started - previous) > 60)


def container_step(hs: LinkState, started: float | None, label: str) -> ContainerEvent | None:
    """容器启动时刻：记下这次探到的 started；比上次记的变了（差 60 秒以上）就是换了新容器（续租或重启），
    已发的租期提醒清掉（新容器起算新租期），返回要记的 container_new 事件（kind、msg、started；调用方补 host、who 再记）；否则 None。"""
    ev: ContainerEvent | None = None
    if started and container_changed(hs.get("started"), started):
        ev = {"kind": "container_new", "msg": f"{label} 换了新容器（{fmt_time(started)} 启动：续租或重启）", "started": round(started)}
        hs["warned"] = []
    if started:
        hs["started"] = started
    return ev


def lease_due(ends: list[tuple[LinkState, float | None]], t: float, merge_s: float = 0) -> list[list[int]]:
    """租期提醒的判定：到期前 LEASE_WARN_H 小时各提醒一次，已进更近一档的不再补远的那档；
    同一轮里相近到期（merge_s 内）的合成一组。ends：各台的 (连通状态 hs, 到期时刻)，已发的档记在 hs["warned"]。
    若该台到期时刻发生明显变化（如外平台原地续租改了 lease_until、容器未重启），重置 hs["warned"] 以重新计下一期提醒。
    返回要提醒的各组，每组是 ends 的下标（按到期先后）；文字由调用方写。"""
    for hs, e in ends:
        if e:
            prev = hs.get("lease_end")
            if prev is not None and abs(e - prev) > 60:
                hs["warned"] = []
            hs["lease_end"] = round(e)
    out = []
    for h in sorted(LEASE_WARN_H):
        cand = [(i, e) for i, (hs, e) in enumerate(ends) if e and t < e and h not in hs.setdefault("warned", [])]
        if not any(e - t <= h * 3600 for _, e in cand):
            continue
        due = sorted(((i, e) for i, e in cand if e - t <= h * 3600 + merge_s), key=lambda x: x[1])
        for i, _ in due:
            # cand 已通过 setdefault 为入选主机建立 warned。
            cast(_Warned, ends[i][0])["warned"] += [x for x in LEASE_WARN_H if x >= h and x not in cast(_Warned, ends[i][0])["warned"]]
        out.append([i for i, _ in due])
    return out
