"""上游受阻且有合规共享清单去处时，唤醒受影响的下游实验会话。"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from functools import cache
from typing import Callable, NamedTuple

from . import caps as CP
from . import config as CF
from . import plan_view as PV
from . import pool, projects, storage, users
from .config import is_admin_private_host, is_other_private_host, is_personal_host
from .worker import pure, sched
from .worker.common import DOMAIN_CAP, GUEST_STUCK_S


def _priv_host_allows_project(cfg_h: dict, proj: str, owner_fn: Callable[[str], str | None] | None) -> bool:
    """个人主机（含已共享的个人独立主机与 member_auto）是否允许项目 proj 参与依赖链唤醒建议（#236/#479/#481）。"""
    if not is_personal_host(cfg_h):
        return True
    po = owner_fn(proj) if owner_fn else None
    if po:
        return not is_other_private_host(cfg_h, po)
    return is_admin_private_host(cfg_h)


_Job = tuple[str, str]
_Edges = dict[_Job, set[_Job]]


def _affected_by_project(up_key: _Job, roots: set[_Job], direct_deps: _Edges, serial_next: _Edges) -> dict[str, list[str]]:
    """从直接依赖上游的任务出发，沿依赖和串行顺序收集下游，按项目分组。"""
    seen = {up_key}
    stack = []
    affected: set[_Job] = set()
    for r in roots:
        if r not in seen:
            seen.add(r)
            affected.add(r)
            stack.append(r)
    while stack:
        cur = stack.pop()
        for nxt in (direct_deps.get(cur) or set()) | (serial_next.get(cur) or set()):
            if nxt not in seen:
                seen.add(nxt)
                affected.add(nxt)
                stack.append(nxt)
    by_proj: dict[str, list[str]] = {}
    for dp, dn in sorted(affected):
        by_proj.setdefault(dp, []).append(dn)
    return by_proj


class _Spec(NamedTuple):
    n: int
    need: float
    exclusive: bool


def _resources(row: dict, requirement) -> tuple:
    n = pure.waiting_gpu_n(row)
    vram = pure._num(row.get("vram"))
    estimated = pure._num((row.get("est") or {}).get("vram"))
    if estimated is not None:
        vram = max(vram, estimated) if vram is not None else estimated
    if isinstance(requirement, (list, tuple)) and len(requirement) == 2:
        if n is None:
            n = pure.waiting_gpu_n({"gpu_n": requirement[0]})
        if vram is None and n == requirement[0]:
            vram = requirement[1]
    return n, vram


def _spec(row: dict, requirement) -> _Spec | None:
    if row.get("miss") or row.get("kind", "queue") != "queue" or row.get("held") in ("pause", "paused", "pool_pause"):
        return None
    n, vram = _resources(row, requirement)
    if n is None or (n and (not pure._fin(vram) or vram < 0)):
        return None
    return _Spec(n, sched.need_mb(vram) if n else 0, row.get("excl") == "host")


def _waiting_specs(st: dict) -> dict:
    return {(w.get("project"), pure.list_key(w["root"], w["queue"]), w["name"]): w
            for w in st.get("waiting") or () if w.get("root") and w.get("queue") and w.get("name")}


_GUEST = "借用机对方持续用回暂停放行"


def _host_reason(e: dict, t: float) -> str | None:
    st = e.get("status") or {}
    if (e.get("health") or {}).get("state") == "down":
        return "主机掉线"
    if e.get("stopped"):
        return "worker 已停止"
    if any(o.get("kind") == "drain" for o in st.get("overrides") or ()):
        return "主机 drain 中"
    return _guest_reason(st, e.get("borrow") or {}, t)


def _guest_reason(st: dict, b: dict, t: float) -> str | None:
    guest = st.get("guest") or {}
    if guest.get("stuck") and guest.get("block"):
        return _GUEST
    if b.get("back") and b.get("back_since") and t - float(b["back_since"]) >= GUEST_STUCK_S:
        return _GUEST
    return None


def _stuck_lanes(plan: dict) -> dict:
    return {(ln.get("root"), ln.get("queue")): _GUEST for ln in plan.get("lanes") or ()
            if ln.get("kind") == "queue" and ln.get("stuck") and not ln.get("stuck_dep")}


def _lane_reasons(e: dict, st: dict) -> dict:
    reasons = {}
    if (st.get("guest") or {}).get("stuck"):
        reasons.update(_stuck_lanes(st.get("plan") or {}))
    for lane in (e.get("borrow") or {}).get("late") or ():
        reasons[lane.get("root"), lane.get("queue")] = "借用约定截止挡住"
    return reasons


def _add_edges(lane: dict, pending: list, deps: _Edges, serial: _Edges) -> None:
    proj = lane["project"]
    for name in pending:
        for dp, dn in pure.clean_dep_pairs((lane.get("deps") or {}).get(name)):
            deps.setdefault((dp, dn), set()).add((proj, name))
    if (lane.get("par") or 1) <= 1:
        for prev, cur in zip(pending, pending[1:]):
            serial.setdefault((proj, prev), set()).add((proj, cur))


def _add_blocked(e: dict, lane: dict, pending: list, why: str, waits: dict, blocked: dict) -> None:
    proj = lane["project"]
    key = pure.list_key(lane["root"], lane["queue"])
    for name in pending:
        if pure.is_hold(name):
            continue
        row = waits.get((proj, key, name), {})
        spec = _spec(row, (lane.get("requirements") or {}).get(name))
        if spec:
            blocked.setdefault((proj, name), dict(src=e, proj=proj, root=lane["root"], queue=lane["queue"],
                                                  name=name, why=why, spec=spec))


def _active_lane(lane: dict, st: dict) -> bool:
    if not all(lane.get(k) for k in ("project", "root", "queue")) or lane.get("held") in ("paused", "pause", "pool_pause"):
        return False
    return not pure.override_hit(st.get("overrides") or (), lane["project"], st.get("t"),
                                 kinds=("pause", "target_pause"), shared=pure.pause_scope(lane))


def _pending(st: dict):
    running = {(j.get("root"), j.get("queue"), j.get("name")) for j in st.get("running") or ()}
    for lane in st.get("todo") or ():
        if not _active_lane(lane, st):
            continue
        key = lane["root"], lane["queue"]
        yield lane, key, [n for n in lane.get("jobs") or () if (*key, n) not in running]


def _collect(e: dict, reason: str | None, blocked: dict, deps: _Edges, serial: _Edges) -> None:
    st = e.get("status") or {}
    reasons = _lane_reasons(e, st)
    waits = _waiting_specs(st)
    live = e.get("worker_up") and not e.get("stopped")
    for lane, key, pending in _pending(st):
        why = reason or ("车道 drain 中" if lane.get("held") == "drain" else reasons.get(key))
        if why and not lane.get("shared"):
            _add_blocked(e, lane, pending, why, waits, blocked)
        if live:
            _add_edges(lane, pending, deps, serial)


class _Candidate(NamedTuple):
    host: dict
    capacity: pool.IdleCapacity
    idle: bool
    home: tuple
    runtime: CP.HostRuntime


def _available(e: dict, st: dict, now: float) -> bool:
    b = e.get("borrow") or {}
    g = st.get("guest") or {}
    if any((b.get("returning"), b.get("back"), g.get("stuck"), g.get("block"), e.get("op_kind"),
            e.get("drain"), pool.maintaining(e), pool._disk_gated(st), pure.barrier_of(st, now))):
        return False
    age = e.get("age")
    if age is None:
        age = now - st.get("t", 0)
    return bool(e.get("worker_up") and CF.host_online(e) and age < pure.STALE_S
                and (e.get("health") or {}).get("state") in (None, "ok"))


def _free_candidate(e: dict, h: dict, now: float) -> _Candidate | None:
    st = e.get("status") or {}
    home, runtime = _home(e, h), _runtime(e)
    if not home or not runtime or not _available(e, st, now):
        return None
    caps = CP.caps_of_entry(e)
    if not caps.claim or not pool.may_claim(h) or not CP.supports(caps, "queue")[0]:
        return None
    flags = pool._host_gpu_card_flags(st)
    cap = pool.idle_capacity(st, flags)
    idle = _idle(st, flags, cap)
    if cap.free or idle:
        return _Candidate(e, cap, idle, home, runtime)
    return None


def _idle(st: dict, flags: dict, cap: pool.IdleCapacity) -> bool:
    if any(not users.job_is_hold(j) for k in ("running", "external") for j in st.get(k) or ()):
        return False
    info = pure.admission_info(st.get("info") or {}, st.get("gpu_procs_ok"))
    return not any((info.get("gpu_blocked"), flags["hold_all"], flags["busy_u"], flags["hard_u"],
                    flags["hard_idx"], cap.free != len(flags["gs"])))


def _home(e: dict, cfg: dict) -> tuple | None:
    """只认主存储域。只读挂载不能承载清单锁和结果。"""
    home = CP.shared_home_of_entry(e)
    domain = storage.storage_domain_id(e)
    if home and home == CP.shared_home_of_entry(cfg) and domain == storage.storage_domain_id(cfg):
        return home, domain
    return None


def _runtime(e: dict) -> CP.HostRuntime | None:
    # 旧快照可按硬件字段推断系统，复用环境文件则要求明确上报。
    rt = CP.host_runtime(e)
    reported = ((e.get("status") or {}).get("info") or {}).get("os")
    return rt if rt.os and rt.os == str(reported).lower() else None


def _host_allows_project(h: dict, proj: str, scope: dict) -> bool:
    return h["id"] in scope["hosts"] and _priv_host_allows_project(h, proj, users.owner_of)


@dataclass
class _Round:
    hosts: list[dict]
    cfg: dict[str, dict]
    pm: dict
    snap: dict
    now: float


class _Route(NamedTuple):
    entry: str
    destination: str
    shared: str


def _migration_entry(e: dict, scope: dict, pm: dict) -> str | None:
    """只有静态主机与借用机能走域入口。仅靠池获权的主机走所属池。"""
    hid = e["id"]
    pc = CF.host_pool(hid, pm)
    if pc and (pc.get("exclusive") or hid not in scope["static_hosts"]):
        if pc.get("worker_home") and CP.norm_shared_home_path(pc["worker_home"]) != CP.shared_home_of_entry(e):
            return None
        if pc["id"] in scope["pools"] and hid in pc["active_hosts"]:
            return pc["id"]
        return None
    if DOMAIN_CAP in (e["status"].get("caps") or ()):
        return pure.DOMAIN
    return None


def _resolve_route(shared: str, proj: str, scope: dict, world: _Round) -> tuple[_Route, str | None] | None:
    """同一项目每个入口只解析一次。联合清单新建后按实际登记入口挪行。"""
    try:
        if shared == pure.DOMAIN:
            home = pool.domain_home(proj, new=True, snap=world.snap, scope=scope, hosts=world.hosts)
            return _Route(shared, shared, shared), CP.norm_shared_home_path(home)
        entry = pure.POOL_PREFIX + shared
        sub = pool.submission_target(proj, entry, None, None, world.snap, configured=(world.hosts, world.pm, scope))
        return _Route(entry, sub.entry, shared), None
    except (CF.ConfigError, users.Denied):
        return None


def _targets(proj: str, candidates: list[_Candidate], world: _Round) -> list:
    scope = projects.compute_scope(proj, hosts=world.hosts, pool_map=world.pm)
    resolve = cache(lambda shared: _resolve_route(shared, proj, scope, world))
    result = []
    for c in candidates:
        e = c.host
        if not _host_allows_project(world.cfg[e["id"]], proj, scope):
            continue
        shared = _migration_entry(e, scope, world.pm)
        resolved = resolve(shared) if shared else None
        if not resolved:
            continue
        route, home = resolved
        if home and home != c.home[0]:
            continue
        if not pure.override_hit(e["status"].get("overrides") or (), proj, world.now + PV.clock_skew(e), shared=shared):
            result.append((c, route))
    return result


def _fits(c: _Candidate, spec: _Spec, src: CP.HostRuntime) -> int | None:
    dst = c.runtime
    if src.os != dst.os:
        return None
    if spec.exclusive and not c.idle:
        return None
    if not spec.n:
        return 0 if c.idle else None
    if dst.gpu_error or src.accel not in (None, dst.accel) or c.host["status"]["info"].get("gpu_blocked"):
        return None
    return c.capacity.match(spec.n, spec.need) or None


def _matching_candidates(up: dict, targets: list, cfg: dict) -> list:
    src = up["src"]
    home = _home(src, cfg.get(src["id"], {}))
    runtime = _runtime(src)
    if not home or not runtime:
        return []
    avail = []
    for c, route in targets:
        hid = c.host["id"]
        if hid == src["id"] or c.home != home:
            continue
        count = _fits(c, up["spec"], runtime)
        if count is not None:
            avail.append((c.host.get("label") or hid, count, route))
    return avail


def _migration_hint(up: dict, avail: list) -> str:
    first = avail[0][2]
    top = [label + (f"（空 {n} 卡）" if n else "（空闲）") for label, n, route in avail if route == first]
    source = f"{up['src']['id']}:{up['queue']}"
    jobs = "migrate.txt" if up["queue"] != "migrate.txt" else "migrate-2.txt"
    new = shlex.join(["labmon", "queue", "new", first.entry, jobs, "--env-from", source, "--root", up["root"], "--project", up["proj"]])
    move = shlex.join(["labmon", "queue", "move", "--project", up["proj"], "--from", source, "--from-root", up["root"],
                       "--to", f"{first.destination}:{jobs}", "--to-root", up["root"], "--job", up["name"]])
    return f"可用主机：{'、'.join(top[:3])}。建议把上游拆入共享清单，按登记回执核对目标入口。\n{new}\n{move}"


def _wake(proj: str, names: list, up: dict, avail: list) -> dict:
    src = up["src"]
    sample = "、".join(names[:3]) + (f" 等 {len(names)} 个" if len(names) > 3 else "")
    msg = f"上游任务 {up['name']} 因{up['why']}滞留未跑，导致本项目 {len(names)} 个下游任务（{sample}）空等"
    if proj == up["proj"]:
        msg = f"{src.get('label') or src['id']} 上 {pure.list_path(up['root'], up['queue'])} 的{msg}；{_migration_hint(up, avail)}"
    else:
        msg += "。请联系上游项目处理。"
    return {"key": f"dep_blocked:{proj}:{src['id']}:{up['name']}", "projects": [proj], "msg": "下游依赖链空等：" + msg}


def _wakes(blocked: dict, deps: _Edges, serial: _Edges, candidates: list, world: _Round) -> list[dict]:
    by_project: dict[str, list] = {}
    out = []
    for key, up in sorted(blocked.items()):
        if key not in deps:
            continue
        proj = up["proj"]
        if proj not in by_project:
            by_project[proj] = _targets(proj, candidates, world)
        avail = _matching_candidates(up, by_project[proj], world.cfg)
        if not avail:
            continue
        affected = _affected_by_project(key, deps[key], deps, serial)
        out.extend(_wake(p, ns, up, avail) for p, ns in sorted(affected.items()))
    return out


def _round(hosts: list[dict], t: float, scope_hosts, pool_map, regs) -> _Round:
    configured = CF.active_hosts() if scope_hosts is None else scope_hosts
    cfg = {h["id"]: h for h in configured if not h.get("returned") and h.get("worker_home")
           and not (h.get("borrow") or {}).get("returning")}
    pm = CF.pools() if pool_map is None else pool_map
    return _Round(list(cfg.values()), cfg, pm, dict(hosts=hosts, regs=regs), t)


def _candidates(available: list, world: _Round) -> list[_Candidate]:
    candidates = []
    for e in available:
        if e["id"] in world.cfg:
            c = _free_candidate(e, world.cfg[e["id"]], world.now + PV.clock_skew(e))
            if c:
                candidates.append(c)
    return candidates


def dep_chain_wakes(hosts: list[dict], t: float, *, scope_hosts: list[dict] | None = None,
                    pool_map: dict[str, dict] | None = None, regs: list[dict] | None = None) -> list[dict]:
    """先收集受阻上游与依赖边，有单机能接下具体任务时才遍历下游。"""
    hosts = PV.hosts(hosts)
    blocked, deps, serial = {}, {}, {}
    available = []
    for e in hosts:
        if CP.caps_of_entry(e).source == "ephemeral" or e.get("lan_off"):
            continue
        reason = _host_reason(e, t)
        _collect(e, reason, blocked, deps, serial)
        if not reason:
            available.append(e)
    if not blocked or not deps:
        return []
    world = _round(hosts, t, scope_hosts, pool_map, regs)
    candidates = _candidates(available, world)
    return _wakes(blocked, deps, serial, candidates, world) if candidates else []
