"""长排队时只给 wait 的只读提示。空闲按采集时间计，冷却按看板时间计。"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field

from . import config, fleet, pool, projects, state, users, util
from .worker import pure, sched

ALT_HINT_MIN_ETA_S = 7200
ALT_HINT_WAITED_S = 1800
ALT_HINT_IDLE_S = 300
ALT_HINT_COOLDOWN_S = 7200


@dataclass
class History:
    sampled: float = 0
    idle: dict[tuple, float] = field(default_factory=dict)
    sent: dict[tuple, float] = field(default_factory=dict)


def _capacities(pid: str, hosts: dict, scope: dict, pm: dict, now: float) -> dict:
    targets: list[tuple[str, str, str | None]] = [
        (pure.source_host(p), h, p) for p in scope["pools"] for h in pm[p]["active_hosts"] if h in scope["pool_hosts"]
    ]
    targets.extend((h, h, None) for h in scope["static_hosts"] + scope["borrowed_hosts"])
    out = {}
    for target, hid, shared in targets:
        if hid not in hosts:
            continue
        e = hosts[hid]
        st = e["status"]
        if shared and not pure.consumes(st, shared, pid):
            continue
        if pure.override_hit(st.get("overrides") or [], pid, now + (e.get("clock_skew") or 0), shared=shared):
            continue
        flags = pool._host_gpu_card_flags(st)
        if not flags["gs"]:
            continue
        free = pool._free_gpu_count(st, flags)
        mb = [v for busy, v in pool._host_sched_free_cards(st, flags) if not busy]
        out[target, hid] = free, mb
    return out


def _task_key(item: dict) -> tuple:
    return item["project"], pool._list_pk(item.get("root"), item.get("queue")), item["name"]


def _maintaining(host: dict) -> bool:
    m = host.get("maintenance")
    return m.get("state") != "idle" if isinstance(m, dict) and m else bool(m)


def observe(pid: str, snap: dict, scope: dict, pm: dict, old: History, now: float) -> tuple[History, str | None]:
    t = snap["generated"]
    new = History(t, sent={k: v for k, v in old.sent.items() if now - v < ALT_HINT_COOLDOWN_S})
    if not 0 <= now - t < pure.STALE_S:
        return new, None
    hosts = {e["id"]: e for e in snap["hosts"] if e["id"] in scope["hosts"] and e.get("worker_up")
             and config.host_online(e) and not (e.get("op_kind") or _maintaining(e) or e.get("drain"))
             and (e.get("age") or 0) + now - t < pure.STALE_S}
    caps = _capacities(pid, hosts, scope, pm, now)
    running = {_task_key(j) for e in hosts.values() for j in e["status"].get("running") or [] if j.get("project") == pid}
    # 共享清单同一行可能在多台出现，取最早的预计开跑时刻。
    waits: dict[tuple, list] = {}
    for hid, e in hosts.items():
        for w in e["status"].get("waiting") or []:
            if (w.get("project") != pid or w.get("kind", "queue") != "queue" or not w.get("name")
                    or _task_key(w) in running or w.get("miss") or not fleet.is_gpu_wait_item(w)):
                continue
            src = pure.source_host(w["shared"]) if w.get("shared") else hid
            if (src, hid) not in caps:
                continue
            key = src, *_task_key(w)
            waits.setdefault(key, []).append((w, now + (e.get("clock_skew") or 0)))
    return _choose(waits, caps, old, new, now)


def _choose(waits: dict, caps: dict, old: History, new: History, now: float) -> tuple[History, str | None]:
    t = new.sampled
    hint = None
    for key, rows in waits.items():
        src = key[0]
        n = pure.waiting_gpu_n(rows[0][0])
        if not n:
            continue
        eta = min((w["start"] - clock for w, clock in rows if w.get("start") is not None), default=None)
        waited = max((clock - w["since"] for w, clock in rows if w.get("since")), default=0)
        if eta is not None:
            eligible = eta > ALT_HINT_MIN_ETA_S
            delay = f"预计还需等约 {config.fmt_dur(eta)}"
        else:
            eligible = waited > ALT_HINT_WAITED_S and not any(f for (a, _), (f, _) in caps.items() if a == src)
            delay = f"已等 {config.fmt_dur(waited)}，暂无预计开跑时间"
        vram = max((w.get("vram", (w.get("est") or {}).get("vram")) or 0) for w, _ in rows)
        need = sched.need_mb(vram) if vram else 0
        for (alt, host), (free, mb) in caps.items():
            if alt == src or (src, host) in caps:
                continue
            count = sum(v >= need for v in mb) if need else free
            if count < n:
                continue
            k = (*key, alt, host, n, need)
            since = old.idle.get(k, t) if 0 <= t - old.sampled < pure.STALE_S else t
            new.idle[k] = since
            if not eligible or hint or t - since < ALT_HINT_IDLE_S or (src, alt) in new.sent:
                continue
            new.sent[src, alt] = now
            memory = f"，单卡最大剩 {max(mb) / 1024:g} GiB" if mb else ""
            hint = (f"提示：{src} {delay}；{alt} 已连续空闲 {int((t - since) // 60)} 分钟"
                    f"（单机可用 {count} 卡{memory}）。若环境与数据就绪，可自行评估是否改投。")
    return new, hint


_lock = threading.Lock()
_history: dict[str, History] = {}


def poll(pid: str, who: users.Ident) -> str | None:
    snap = state.snapshot()
    if not snap.get("generated") or not any(w.get("project") == pid for e in snap["hosts"] for w in (e.get("status") or {}).get("waiting") or []):
        with _lock:
            if pid in _history:
                _history[pid].idle.clear()
        return None
    hosts, pm = config.active_hosts(), config.pools()
    scope = projects.compute_scope(pid, who=who, hosts=hosts, pool_map=pm)
    if who.role == "admin":
        owner = projects.compute_scope(pid, hosts=hosts, pool_map=pm)
        for k in ("static_hosts", "borrowed_hosts", "pools", "pool_hosts", "hosts"):
            scope[k] = [v for v in scope[k] if v in owner[k]]
    for k in ("static_hosts", "borrowed_hosts"):
        scope[k] = [h["id"] for h in hosts if h["id"] in scope[k] and users.can_host_project(who, h, pid)]
    with _lock:
        _history[pid], hint = observe(pid, snap, scope, pm, _history.get(pid, History()), util.now())
        return hint
