"""推演：采集与按需冻结。"""
import json
import time as _time
from copy import copy
from dataclasses import InitVar, dataclass, field as dc_field
from typing import AbstractSet, Any, Callable, Collection, Optional, Sequence
from . import frontier as _F
from .. import common as _C, deps as _DP, keepalive as _K, pure as _P, queue as _Q, sched as _S
from ..plan_view import backlog_group
from .base import _call_durk, _check_budget, _prev_place
from .keys import _near_capacity, _rows, _shared_events, FORECAST_SOFT_MIN_S, _forecast_plan_key, _hard_part, _input_counts, _needs_scratch, _pending_fit, _pending_specs
from .room import _UNSET, peer_room
from .snapshot import _build_ext_reg, _room_count


def _parts(name, value, soft):
    if name == "capacity":
        return None, {None: value}
    if name == "shared":
        return _shared_events(value, soft)
    return _hard_part(name, value, soft), {}


def _events(key, previous, soft, anchors=()):
    for k, v in key.items():
        if k not in previous:
            yield k
            continue
        # 相邻采样负责逐跳验证启停，容量还要对照未随采样移动的基准。
        bases = (previous,) + anchors if k in ("capacity", "shared") else (previous,)
        current = None
        for base in bases:
            if not base or v == base.get(k):
                continue
            current = current or _parts(k, v, soft)
            part, caps = _parts(k, base[k], soft)
            if any(not _near_capacity(current[1][h], caps[h]) for h in current[1].keys() & caps.keys()):
                yield "capacity"
                break
            if base is previous and current[0] != part:
                yield k


def _same_events(key, previous, soft=False):
    return not any(_events(key, previous, soft))


class _ForecastBackoff(Exception):
    """相同输入仍在硬超时退避期。"""


def _share_signatures(worker):
    return worker.hacc.sig(), worker.hcacc.sig()


def _source_policy(worker, pid, members, pol, hosts) -> dict:
    rep = next((h for h in sorted(members) if h in hosts), members[0] if members else None)
    st = worker.peer_st.get(rep, {})
    sh = st.get("share") or {}
    policy = dict(pool=pid, pool_hosts=members, hl=(sh.get("half_life_h") or pol["hl"] / 3600) * 3600,
                  cap=(sh.get("wait_cap_min") or pol["cap"] / 60) * 60,
                  own=(st.get("shared_room") or {}).get("owners", pol.get("own", {})),
                  w=sh.get("weight", pol["w"]), pw=sh.get("person_weight") or {},
                  admin_prio=sh.get("admin_prio"), owner_projects=sh.get("owner_projects") or [])
    policy.update(_P.limit_view(st))
    for k in ("fair_scope", "fair_epoch", "fair_exempt_projects", "fair_legacy_projects"):
        if k in sh:
            policy[k] = sh[k]
    return policy


def _missing_scope(worker, pol, local):
    scope = pol.get("fair_scope") or {}
    for pid, members in scope.get("hosts", {}).items():
        for h in members:
            if h == worker.host:
                if local.get("pool") != pid or local.get("fair_scope") != scope:
                    return True
                continue
            sh = (worker.peer_st.get(h) or {}).get("share") or {}
            if h in getattr(worker, "gone", ()) or not _S.same_scope(sh, dict(pol, pool=pid)) or "contended" not in sh:
                return True
    return False


def _component_pools(worker, now, pol, speers):
    """每个互通组只推进一次历史游标。每个执行池独立维护在跑、等待和后续竞争。"""
    local = pol.get("pool")
    hosts: dict = {worker.host: local}
    members = {}
    for h, st in worker.peer_st.items():
        members.setdefault((st.get("share") or {}).get("pool"), []).append(h)
    for h in sorted({h for ps in speers.values() for h in ps} - {worker.host}):
        hosts[h] = (worker.peer_st[h].get("share") or {}).get("pool", local)
    pools, cache, seen = {}, {}, set()
    base_use, base_cuse = {}, {}
    extra = dict(host_pool=hosts, pools=pools)
    for leader in [local] + sorted(set(hosts.values()) - {local}, key=str):
        if leader in seen:
            continue
        policy = pol if leader == local else _source_policy(worker, leader, sorted(members.get(leader, [])), pol, hosts)
        scope = policy.get("fair_scope") or {}
        if scope and (_missing_scope(worker, policy, pol) or seen.intersection(scope["pools"])):
            return dict(extra, missing=True)
        pool = worker
        if leader != local:
            pool = copy(worker)
            saved = getattr(worker, "_pool_acc", {}).get(leader, (None,) * 5 + ({},))
            pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool, pool._fair_finished = saved
            _isolate_share(pool)
            _, base_use, base_cuse = pool.share_parts(now, policy)
            cache[leader] = (pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool, pool._fair_finished)
        for pid in scope.get("pools", [leader]):
            seen.add(pid)
            if pid == local:
                if scope:
                    extra["local_base"] = pool._fair_sources[pid]
                continue
            hs = scope["hosts"][pid] if scope else policy["pool_hosts"]
            source = _source_policy(worker, pid, hs, policy, hosts)
            if scope:
                source["fair_scope"] = scope
            if pid not in hosts.values():
                source["external_contended"] = bool(hs and worker.peer_st[hs[0]]["share"]["contended"])
            runs = pool.peer_runs(source, local=True)
            if not scope:
                runs.extend(r for h in hs if h not in worker.peer_by for raw in (worker.peer_st[h].get("share") or {}).get("run") or ()
                            if (r := _S.fair_run(raw, source)) is not None)
            use, cuse = pool._fair_sources[pid] if scope else (base_use, base_cuse)
            hist = _share_signatures(pool) if pid == leader else (None, None)
            pools[pid] = dict(pol=source, use=use, cuse=_S.usage_cuse(runs, now, source["hl"], cuse),
                              peer_runs=runs, peer_wait=pool.peer_wait_projs(source), hist=hist)
    worker._pool_acc = cache
    return extra if pools else None


def _backlog_share(worker, now, pol, speers) -> Optional[dict]:
    """扩展份额只采一次。在独立副本推进跨池累加器，不切换主池的历史游标。"""
    if isinstance(pol, dict) and (speers or pol.get("fair_scope")):
        component = _component_pools(worker, now, pol, speers)
        if component:
            return component
    if not isinstance(pol, dict) or pol.get("pool_hosts") is None:
        return None
    orig = set(pol["pool_hosts"])
    extra = list(dict.fromkeys(h for ps in speers.values() for h in ps if h != worker.host and h not in orig))
    if not extra:
        return None
    expanded = dict(pol, pool_hosts=sorted(orig.union(extra)))
    pool = copy(worker)
    pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool = getattr(worker, "_bl_hacc", None) or (None,) * 5
    _isolate_share(pool)
    runs, use, cuse = pool.share_parts(now, expanded)
    worker._bl_hacc = (pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool)
    fallback = [row for h in worker.share_peers(extra, expanded) if h not in worker.peer_by
                for row in ((worker.peer_st[h].get("share") or {}).get("run") or ())]
    return dict(hosts=tuple(sorted(extra)), pol=expanded, runs=runs, fallback=fallback, use=use, cuse=cuse,
                wait=worker.peer_wait_projs(expanded), hist=_share_signatures(pool))


def _missing_files(worker, wait, queues, speers):
    """只带上准入已经检查出的缺文件行，不重扫磁盘，也不传文件名。"""
    missing = {(_C.lane_key(r), r["name"]): [worker.host] for r in wait if r.get("miss")}
    for q in queues:
        for h in speers[q["key"]]:
            if h == worker.host:
                continue
            for r in worker.peer_st[h].get("waiting") or ():
                if (r.get("miss") and r.get("name") and r.get("project") == q["project"]
                        and r.get("root") and r.get("queue") and _P.same_list(q, r["root"], r["queue"])
                        and (not q.get("joint") or (r.get("joint") == q["key"] and r.get("generation") == q["generation"]))):
                    missing.setdefault((q["key"], r["name"]), []).append(h)
    return {k: tuple(sorted(v)) for k, v in missing.items()}


def _claim_samples(worker, queues, claims, speers, now, ends, blocked, previous, anchors):
    """用同一份认领核对运行身份、依赖结束和告警宽限。握手不重置计时。"""
    index, matches, syncing, seen = {}, {}, set(), set()
    for q in queues:
        k = q["key"]
        for c in claims[k]:
            name, _, start, host, attempt = c
            if host == worker.host:
                continue
            st = worker.peer_st.get(host) or {}
            job, end = worker._claim_job(q, c, st, index)
            if job and type(end) in (int, float):
                # 认领按发布计划读结束，可能与房间的自然结束不同。超时依赖保留原类型。
                row = dict(job, key=("claim", k), t1=end)
                _anchor_ends(host, row, row, previous, anchors, now)
                end = row["t1"]
            matches[k, name] = job, end
            pair = q["project"], name
            # 显式依赖只带项目和任务名。不同清单同名时，不能据其中一次认领暂缓整条依赖。
            if pair in seen:
                syncing.discard(pair)
                continue
            seen.add(pair)
            if worker.dep_idx.get(pair) in ("done", "failed", "stale") or pair in blocked or pair in worker.dead:
                continue
            # 基础表可能含同名旧预测，单机下游和没有待排行的共享清单也要核对。
            ends[pair] = end
            if job and job.get("partial_end"):
                # 认领仍有效，等下一版覆盖结束时刻，不把下游判为永久阻塞。
                syncing.add(pair)
            if not attempt or not host:
                continue
            stamp = st.get("t")
            if (job is None and host in speers[k] and host not in worker.gone and not q.get("drain")
                    and stamp and start and now - _C.STATUS_STALE_S <= stamp < start <= now
                    and now - start < _C.CLAIM_SYNC_GRACE_S):
                syncing.add(pair)
    return matches, syncing


def _claim_input(q, bindings):
    """复用本轮 current 读取，不为缓存判定重读登记或展开清单。"""
    if q.get("_forward"):
        return q["_forward"]["claims"]
    if not q.get("joint"):
        return _Q.claims(q)
    pools = {}
    rows = _Q.claims(q, pools=pools)
    moves = {n: {"from_pool": rec["row"]["migration"]["from_pool"]}
             for n, rec in q.get("_moves", {}).items() if not rec.get("unsent")}
    if pools or moves:
        bindings[q["key"]] = dict(run_pools=pools, moves=moves)
    return rows


def _forecast_samples(worker, queues, wait, now, pol):
    """采集主机门控、共享清单与份额。每份认领同时用于比较和排除已认领行。"""
    running = worker.running
    fchs, all_grp, comps = worker._comp_fc_info(queues, pol, now)
    groups, members = next(((gs, hs) for gs, hs in comps if worker.host in hs), ([], [worker.host]))
    planner = fchs.get(groups[0]) if groups else worker.host
    proxy_qs = worker._proxy_shared_queues(queues, fchs, all_grp, pol)
    all_sh_qs = [q for q in queues if q.get("shared")] + proxy_qs
    speers = {q["key"]: worker.shared_peers(q) for q in all_sh_qs}
    cards, shut = worker.local_cards(now)
    th_info = worker.throttle(now)
    throttled = bool(th_info)
    live_info = _P.admission_info(worker.info)
    all_g_fc = [g for g in (live_info.get("gpus") or ()) if isinstance(g, dict) and g.get("backend") != "mps"]
    gpar_empty_lanes = frozenset()
    if shut and throttled and len(all_g_fc) >= 2:
        run_by_lane = {}
        for j in running.values():
            run_by_lane.setdefault(_C.lane_key(j), set()).add(j["name"])
        gpar_empty_lanes = frozenset(
            q["key"] for q in queues
            if (q.get("par") or 1) > 1 and run_by_lane.get(q["key"])
            and _P.cfs_exempt_lane(th_info, q["project"], run_by_lane[q["key"]])
        )
    gpar_empty_cards = frozenset(worker.idle_gpu_cards(min_cards=2)) if gpar_empty_lanes else frozenset()
    gpar_ext_busy = frozenset(worker._ext_busy_uuids()) if gpar_empty_lanes else frozenset()
    lvl = {q["key"]: worker.par_level(q["key"], now) for q in queues if (q.get("par") or 1) > 1}
    g_whole, g_gpus, _ = worker.guest_stuck(now)
    peer_wait = worker.peer_wait_projs(pol)
    contended_now = worker.is_contended(now, pol, [r for r in wait if not r.get("held") and not r.get("dep")])
    peer_runs, hist_use, hist_cuse = worker.share_parts(now, pol)
    extra = _backlog_share(worker, now, pol, speers) if planner == worker.host else None
    missing_scope = bool(extra and extra.get("missing")) or _missing_scope(worker, pol, pol)
    if missing_scope:
        extra = None
    expanded = extra and any(fchs.get(backlog_group(q["shared"], q["project"], q.get("joint"))) == worker.host for q in all_sh_qs)
    stale_cap_cards = worker._forecast_stale_cap_cards(now, shut, throttled)
    ext_prof = worker.ext_reg_profile(now) if hasattr(worker, "ext_reg_profile") else None
    ext_prof_key = (ext_prof["dwell"] // 600, tuple(sorted((k, v // 256) for k, v in (ext_prof.get("v") or {}).items())),
                    tuple(ext_prof.get("b") or ()), round(ext_prof.get("r") or 0), round(ext_prof.get("c") or 0),
                    bool(ext_prof.get("w"))) if ext_prof else None
    ext_gp_u = frozenset(g["uuid"] for g in (getattr(worker, "gp", None) or ()) if isinstance(g, dict) and g.get("uuid") and g.get("owner") == "other")
    ext_leg_u = frozenset(u for ex in (getattr(worker, "ext", None) or {}).values() if isinstance(ex, dict) and not _C.is_hold(ex.get("name")) for u in (ex.get("gpus") or ()))
    ks_cur = worker.ka_stuck()
    ka_stuck_u = frozenset(g["uuid"] for g in (worker.info.get("gpus") or ()) if isinstance(g, dict) and g.get("uuid") and _K.ka_card_stuck(ks_cur, g.get("i")))
    ext_cpu_busy = bool(getattr(worker, "cpu_n", 0) >= 2 and float((worker.other.get("cpu") or 0.0)) > _C.VOID_CPU)
    bindings = {}
    claims = {q["key"]: _claim_input(q, bindings) for q in all_sh_qs}
    shared = tuple((q["key"], q["project"], fchs.get(backlog_group(q["shared"], q["project"], q.get("joint"))),
                    q["_forward"] if q.get("_forward") else
                    (_P.file_sig(q["jobs_path"]), _P.file_sig(q["state"])) if q.get("_proxy") else None)
                   for q in all_sh_qs)
    events = {
        "bindings": bindings,
        "missing_files": _missing_files(worker, wait, all_sh_qs, speers),
        "host_pref": frozenset(q["key"] for q in all_sh_qs if q.get("joint")
                               and worker.host_pref_enabled(q, pol, now, speers[q["key"]])),
        "joint_wait": tuple(sorted((h, w["joint"], w["name"], w["wait_pool"])
                                   for h in members if h != worker.host for w in worker.peer_st[h].get("waiting") or ()
                                   if w.get("joint") and w.get("wait_pool") and w.get("name"))) if planner == worker.host else (),
        "missing_joint": missing_scope or planner == worker.host and any(len(all_grp[g]) == 3 and all_grp[g][2] not in speers for g in groups),
        "component": (planner, tuple(members)),
        "queues": tuple((q["key"], q.get("drain"), q.get("sleeping"), q.get("generation"), q.get("par"), q.get("per_host"),
                         tuple(q.get("gpus") or ()), (q.get("root"), q.get("jobs"))) for q in queues),
        "proxy_limits": tuple((q["key"], q["per_host"]) for q in proxy_qs if q.get("per_host")),
        "todo": json.dumps(worker.todo),
        "ka": frozenset(worker.other["ka"]),
        "unacct": tuple(sorted((u, round((v.get("deduct") or 0.0) / 128), v.get("kind"), bool(v.get("busy"))) for u, v in (worker.other.get("unacct") or {}).items())),
        "allow_shared_gpu": bool(worker.allow_shared_gpu()),
        "shut": bool(shut),
        "throttled": throttled,
        "gpar_empty_lanes": gpar_empty_lanes,
        "gpar_empty_cards": gpar_empty_cards,
        "gpar_ext_busy": gpar_ext_busy,
        "cards": tuple(cards or ()),
        "gpu_state": (bool(live_info.get("gpu_blocked")), tuple((g.get("uuid"), g.get("backend")) for g in all_g_fc)),
        "par_level": tuple(sorted(lvl.items())),
        "guest_whole": bool(g_whole),
        "guest_gpus": frozenset(g_gpus),
        "disk_gate": bool((getattr(worker, "disk_gate", None) or {}).get("on")),
        "gate": bool(getattr(worker, "gate", False)),
        "ext_gpu": ext_gp_u,
        "ext_legacy": ext_leg_u,
        "ka_stuck": ka_stuck_u,
        "ext_cpu": ext_cpu_busy,
        "contended": bool(contended_now),
        "stale_cap_cards": stale_cap_cards,
        "ext_profile": ext_prof_key,
    }
    ctx = {"members": members, "fchs": fchs, "proxy_qs": proxy_qs, "speers": speers, "cards": cards, "shut": shut,
           "throttled": throttled, "gpar_empty_lanes": gpar_empty_lanes, "lvl": lvl,
           "g_whole": g_whole, "g_gpus": g_gpus, "stale_cap_cards": stale_cap_cards, "ext_prof": ext_prof,
           "claims": claims, "shared_queues": all_sh_qs, "disk_gate": events["disk_gate"], "gate": events["gate"]}
    share = dict(runs=peer_runs, use=hist_use, cuse=hist_cuse, wait=peer_wait, extra=extra, expanded=bool(expanded),
                 hist=_share_signatures(worker))
    return events, ctx, shared, share


def _readonly(*args, **kwargs):
    raise TypeError("推演输入只读")


# 保留协议的 dict/list 类型判断和 JSON 编码。只冻结投影后的输入，共用的清单行只复制一次。
class _FrozenDict(dict):
    __slots__ = ()

    def __reduce__(self):
        return type(self), (dict(self),)

    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _readonly


class _FrozenList(list):
    __slots__ = ()

    def __reduce__(self):
        return type(self), (list(self),)

    __setitem__ = __delitem__ = __iadd__ = __imul__ = append = clear = extend = insert = pop = remove = reverse = sort = _readonly


def _freeze(value, memo) -> Any:
    kind = type(value)
    if kind is set:
        return frozenset(value)
    if kind not in (dict, list, tuple):
        return value
    ident = id(value)
    if ident not in memo:
        if kind is dict:
            memo[ident] = _FrozenDict({k: _freeze(v, memo) for k, v in value.items()})
        else:
            memo[ident] = (_FrozenList if kind is list else tuple)(_freeze(v, memo) for v in value)
    return memo[ident]


@dataclass(frozen=True)
class _DurationCurve:
    """替换会回读历史和写 durk 缓存的闭包，保留异构型号与流体分组语义。"""
    rows: dict
    _fluid_ck: Optional[tuple]
    _has_model: bool

    def __call__(self, k, model=None):
        return self.rows[model][_S.conc_key(k) - 1]


def _capture_curves(jobs, models, curves):
    for job in jobs:
        fn = job.get("durk")
        if not fn:
            continue
        _check_budget()
        has_model = getattr(fn, "_has_model", False)
        sig = getattr(fn, "_fluid_ck", None)
        key = (sig or fn, models if has_model else (None,), job.get("hold"), getattr(fn, "_est_min", None))
        if key not in curves:
            rows = {}
            for model in key[1]:
                values = []
                width = 1 if getattr(fn, "_flat", False) else _C.CONC_MAX
                for k in range(1, width + 1):
                    d = _call_durk(fn, k, model)
                    values.append(_FrozenDict(d) if d else None)
                rows[model] = tuple(values) * (_C.CONC_MAX // width)
            curves[key] = _DurationCurve(_FrozenDict(rows), sig, has_model)
        job["durk"] = curves[key]


@dataclass(frozen=True)
class _SimInputs:
    """单机求解参数。只替换当遍变化的字段，输出容器由调用方提供。"""
    now: float
    snap: dict
    queues: list
    focus: Optional[AbstractSet]
    cut: Optional[tuple] = None
    pol: Optional[dict] = None
    use: Optional[dict] = None
    ends: dict = dc_field(default_factory=dict)
    dead: Collection = ()
    gangs: Optional[dict] = None
    card_cap: Optional[dict] = None
    owner_extra: Optional[AbstractSet] = None
    cuse: Optional[dict] = None
    peer_runs: Optional[Sequence] = None
    peer_wait: Optional[AbstractSet] = None
    dead_deps: Optional[Collection] = None
    syncing: Collection = ()
    live_ram: Optional[dict] = None
    card_cap_until: Optional[dict] = None
    ext_reg: Optional[list] = None


@dataclass(frozen=True)
class _BacklogInputs:
    """单遍积压输入。wait 与 priv_refs 仅用于重建本机视图。"""
    lists: list = dc_field(default_factory=list)
    views: dict = dc_field(default_factory=dict)
    ends: dict = dc_field(default_factory=dict)
    wait: dict = dc_field(default_factory=dict)
    priv_refs: set = dc_field(default_factory=set)
    pol: Optional[dict] = None
    focus: Optional[AbstractSet] = None
    use: Optional[dict] = None
    cuse: Optional[dict] = None
    peer_runs: Optional[Sequence] = None
    peer_wait: Optional[AbstractSet] = None
    dead_deps: Optional[Collection] = None
    syncing: Collection = ()
    live_ram: Optional[dict] = None
    init_holds: Optional[dict] = None
    host_pool: Optional[dict] = None
    pools: Optional[dict] = None


@dataclass(frozen=True)
class ForecastInput:
    """本轮唯一的推演输入。只带求解需要的行和估计，不持有 worker、文件句柄或整份历史。"""
    as_of: float
    host: str
    hosts: dict
    queues: tuple = dc_field(init=False, default=())
    reqs: tuple
    requests: tuple
    shared: tuple
    claims: dict
    speers: dict
    dependencies: dict
    duration_models: dict
    fair_share: dict
    policy: dict
    prev_place: dict = dc_field(init=False, default_factory=_FrozenDict)
    events: dict
    live_ram: dict
    overrides: tuple
    previous: Optional[dict]
    anchors: Optional[dict]
    published_at: float
    peer_versions: tuple
    expand: InitVar[Callable]
    decoded: InitVar[Optional[dict]] = None  # 只在本轮构造比较键时复用锚定后的行，不随快照发布。
    key: dict = dc_field(init=False)
    next_anchors: dict = dc_field(init=False)
    reuse: str = dc_field(init=False)
    sim_base: dict = dc_field(init=False, default_factory=_FrozenDict)
    views: dict = dc_field(init=False, default_factory=_FrozenDict)

    def __post_init__(self, expand, decoded):
        # 先比较本轮必采字段。仅重算时展开清单、历史曲线和旧位置，采集器不留在快照里。
        key, anchors = _forecast_plan_key(self, decoded=decoded)
        reuse = ""
        if not self.fresh:
            if key == self.previous:
                reuse = "hit"
            elif self.previous is not None and self.as_of - self.published_at < FORECAST_SOFT_MIN_S and _same_events(key, self.previous):
                reuse = "soft_throttled"
        if not reuse:
            lanes, sim, views, prev = expand(self, key)
            object.__setattr__(self, "queues", lanes)
            object.__setattr__(self, "sim_base", sim)
            object.__setattr__(self, "views", views)
            object.__setattr__(self, "prev_place", prev)
            pending = _pending_specs(self)
            # 清单变动已触发重算，首个声明加入或最后一个移除时同步切换容量锚点。
            if _needs_scratch(self, pending) != anchors["needs_scratch"]:
                updated, anchors = _forecast_plan_key(self, pending, decoded)
                key.update(updated)
            else:
                _pending_fit(self, key, anchors, pending)
        object.__setattr__(self, "key", _FrozenDict(key))
        object.__setattr__(self, "next_anchors", _freeze(anchors, {}))
        object.__setattr__(self, "reuse", reuse)

    @property
    def fresh(self):
        return self.previous is None or self.as_of - self.published_at >= _C.FORECAST_EVERY


def _isolate_share(worker):
    """累加器只在采集阶段推进。堆元素与记账行是元组，沿用原行。"""
    worker._fair_finished = dict(getattr(worker, "_fair_finished", {}))
    for name in ("hacc", "hcacc"):
        acc = getattr(worker, name, None)
        if acc is not None:
            local = copy(acc)
            local.s, local.cnt, local.raw_h = acc.s.copy(), acc.cnt.copy(), acc.raw_h.copy()
            local.late, local.q = acc.late.copy(), acc.q.copy()
            setattr(worker, name, local)


def _freeze_lanes(lanes, sim, views, prev):
    memo = {}
    if _F.FORECAST_FRONTIER:
        qs, shl = lanes[:2]
        for q in list(qs) + list(shl.values()):
            jobs = q["jobs"]
            if len(jobs) > 16:
                memo[id(jobs)] = _F.LazyLaneView.capture(jobs, _freeze, memo)
    return _freeze((lanes, sim, views, prev), memo)


def _expand_forecast(w, fc, queues, wait, ctx, resume, key):
    now, pol = fc.as_of, fc.policy
    base = fc.hosts[fc.host]
    reg = base["reg"]
    held = {_C.lane_key(r) for r in wait if r["held"] for h in [w.override_hit(r, lasting=True, now=now, pol=pol)]
            if h and not (h[0] == "deadline" and (resume or ((r.get("q") or {}).get("par") or 1) > 1))}
    ctx = dict(ctx, bindings=fc.events["bindings"], claims=fc.claims, runs=w.run_tot(with_model=True), requests={r["key"]: r for r in fc.requests}, missing_files=fc.events["missing_files"])
    lanes = w._forecast_collect_queues(queues, wait, now, pol, held, ctx, bool(ctx["g_whole"] and reg and reg[4]))
    if ctx.get("metrics") is not None:
        _input_counts(lanes, ctx["metrics"])
    qs, shl = lanes[:2]
    for k, lane in shl.items():
        if lane.get("joint"):
            lane["host_pref"] = k in fc.events["host_pref"]
    sim = w._sim_base(base, now, pol, resume)
    views = {}
    if shl:
        for h in dict.fromkeys(h for ps in fc.speers.values() for h in ps if h != w.host):
            views[h] = w._peer_room_fallback(h, fc.hosts[h].get("shared_room"), now, pol)
    model = w.model()
    local = tuple(dict.fromkeys((None, model)))
    curves = {}
    _capture_curves(sim["jobs"], local, curves)
    for q in qs:
        _capture_curves(q["jobs"], local, curves)
    for k, q in shl.items():
        models = local + (tuple((views[h] or {}).get("model") for h in fc.speers[k] if h != w.host) if lanes[2][k]["fc"] else ())
        _capture_curves(q["jobs"], tuple(dict.fromkeys(models)), curves)
    return _freeze_lanes(lanes, sim, views, _placements(w, now, qs, views, key))


def _placements(w, now, qs, views, key):
    # 扩容、策略热更新和混跑切换必须先按本轮候选重新分配。
    old = w.plan_key
    if old and any(old[k] != key[k] for k in ("component", "host_pref", "policy")):
        return {}
    if old and _pool_policy(old) != _pool_policy(key):
        return {}
    return _prev_place(w.plan, now, qs, views, w.plan_peers)


def _pool_policy(key):
    if key.get("pool_ledgers"):
        hosts, ledgers = key["pool_ledgers"]
        return hosts, {p: row[0] for p, row in ledgers.items()}


def _room_progress(before, after):
    """同伴运行前缀可增减，原机私有索引、卡位、限额与同一次运行的独占不能变。"""
    if before == after:
        return True
    if not before or not after:
        return False

    def split(room):
        runs = room.pop("identities", {})
        n = room.pop("nrun", 0)
        projects = room.pop("proj", {})
        jobs = room.pop("jobs")
        room["future"] = [j for _, j in jobs[n:]]
        for k in ("run_lanes", "steps", "fair_jobs"):
            room.pop(k, None)
        return {(projects.get(str(i)), j["name"]): (j, runs.get(str(i))) for i, j in jobs[:n]}
    a, b = split(before), split(after)
    return before == after and all(a[k] == b[k] for k in a.keys() & b.keys())


def _active(key):
    (rows, rooms), _ = _shared_events(key.get("shared", ()), True)
    claims = {(k, r[0]): r[1:3] for k, _, _, cs, _ in rows for r in cs}
    runs = {(r[0], r[1]): r[2:] for r in _rows("running", key.get("running", ()))}
    return [r[:3] + r[4:] for r in rows], rooms, claims, runs


def _remaining(key, active, edges, names):
    """只跳过有运行或认领证据的行，剩余行的顺序、依赖和规格逐项核对。"""
    paths = {q[-1]: q[0] for q in key.get("queues", ())}
    for lane in json.loads(key["todo"]):
        if not lane.get("root"):
            yield lane
            continue
        path = lane["root"], lane["queue"]
        k = lane.get("joint") or paths.get(path) or _Q.qslug(*path)
        drop = _active_names(lane, k, names, active)
        lane["jobs"] = [n for n in lane["jobs"] if n not in drop]
        lane.pop("claimed", None)
        for field in filter(lambda v: isinstance(v, dict), lane.values()):
            for n in drop:
                field.pop(n, None)
        if lane["jobs"]:
            _lane_edges(lane, k, edges)
            yield lane


def _active_names(lane, k, names, active):
    names.update((lane["project"], n, k) for n in lane["jobs"])
    return {n for n in lane["jobs"] if (k, n) in active or (k + "|" + n, n) in active}


def _lane_edges(lane, k, edges):
    any_map = lane.pop("deps_any", {})
    for n, deps in lane.pop("deps", {}).items():
        row = _Q.run_key(dict(lane, key=k), n), n
        edges.update((row, tuple(d), d in any_map.get(n, ())) for d in deps)


def _progress(old, new, anchors=()):
    """允许合并的正常进展。未知事件仍然抢占，单纯删行不能当成完工。"""
    changes = set(_events(new, old, True, anchors)) - {"ext_cpu"}
    if not changes:
        return True
    if changes.difference(("todo", "shared", "running", "eta", "wait", "peer_share", "peer_wait",
                           "pool_ledgers", "backlog_share", "peer_ends", "dep_idx", "bindings")):
        return False
    if _pool_policy(old) != _pool_policy(new) or old.get("backlog_share", ())[:1] != new.get("backlog_share", ())[:1]:
        return False
    if "bindings" in changes and any(row.get("moves") for key in (old, new) for row in key["bindings"].values()):
        return False
    return _local_progress(old, new)


def _local_progress(old, new):
    a, left, c, r = _active(old)
    b, right, d, s = _active(new)
    if a != b or any(not _room_progress(left[h], right[h]) for h in left):
        return False
    for x, y in ((c, d), (r, s)):
        if any(x[k] != y[k] for k in x.keys() & y.keys()):
            return False
    if len(c.keys() ^ d.keys()) + len(r.keys() ^ s.keys()) > 32:
        return False
    current = d.keys() | s.keys()
    active = current | c.keys() | r.keys()
    if not isinstance(new.get("todo"), str):
        return False
    before, after, names, jobs = set(), set(), set(), set()
    head = list(_remaining(old, active, before, names))
    tail = list(_remaining(new, current, after, jobs))
    if head != tail or jobs - names or not tail and old["todo"] != new["todo"]:
        return False
    # 清空快速路径也会撤下仍在队列内的 pending，不能据此认定外部前置完工。
    exits = names - jobs if new["dep_idx"] else names
    return _dep_progress(old, new, before, after, active, {row[:2] for row in exits})


def _dep_progress(old, new, before, after, active, finished):
    """索引还包含无依赖的待办。最后一条依赖消解时，整张索引会清空。"""
    a, b = old["dep_idx"], new["dep_idx"]
    if any(state != "done" for _, state in b - a):
        return False
    refs = {pair for _, pair, _ in after}
    for k, state in a - b:
        if (k, "done") in b and state == "pending":
            continue
        if k in refs or state != "done" and not (state == "pending" and k in finished):
            return False
    proof = _DP.DepsMixin()
    proof.dep_idx = {**dict(a), **dict(b)}
    proof.dep_board_stale = new.get("dep_board_stale")
    return _edges_met(before, after, proof) and _stable_rows(old, new, active, before, proof)


def _edges_met(before, after, proof):
    # 失败即使能放行 afterany，也不能作为正常完工的证据。
    return after <= before and all(proof.dep_met((*pair, False)) for _, pair, _ in before - after)


def _stable_rows(old, new, active, edges, proof):
    x, y = ({v[:2]: v[2:] for v in _rows("wait", key["wait"])} for key in (old, new))
    changed = {k for k in x.keys() & y.keys() if x[k] != y[k]}
    if changed:
        ready = {k for k, _, _ in edges} - {k for k, pair, _ in edges if not proof.dep_met((*pair, False))}
        if not changed <= ready or any(not x[k][1] or y[k] != (x[k][0], False, x[k][2]) for k in changed):
            return False
    return x.keys() - y.keys() <= active


def _anchor_ends(host, job, clock, previous, anchors, now):
    """只稳定同一次运行的自然结束。截止截断、占位和未知结束不能借旧释放时刻。"""
    end = job["t1"]
    if job.get("hold") or end is None or end <= now or clock.get("natural_t1", end) != end or job.get("t0") is None:
        return
    key = (host, job.get("key"), job.get("project"), job["name"], job["t0"], tuple(_P.run_identity(job).items()))
    old = previous.get(key)
    cutoff = clock.get("timeout_at")
    if old is not None and (not cutoff or max(old, end) < cutoff) and abs(end - old) < min(150, .05 * (end - now)):
        end = job["t1"] = old
        if "natural_t1" in clock:
            clock["natural_t1"] = old
    anchors[key] = end


def _anchor_room(host, room, running, previous, anchors, now, decoded=None):
    """只投影在跑前缀。房间行号会随完工移动，按原机开跑时刻找回尝试号。"""
    if not room or not _room_count(room, "nrun"):
        return room
    live = {(j.get("project"), j.get("name"), j.get("t0")): j for j in running}
    identities = {}
    rows: list = list(room.get("jobs") or ())
    clocks = dict(room.get("run_clocks") or {})
    for i, job in _P.decode_room_jobs(rows, room["nrun"], decoded):
        k = str(i)
        project = (room.get("proj") or {}).get(k)
        if not project or job["t0"] is None:
            continue
        actual = live.get((project, job["name"], job["t0"]), {})
        identity = _P.run_identity(actual)
        job.update(project=project, key=(room.get("run_lanes") or {}).get(k), **identity)
        identities[k] = job["t0"], identity
        end = job["t1"]
        clock = dict(clocks.get(k) or {})
        _anchor_ends(host, job, clock, previous, anchors, now)
        if job["t1"] != end:
            rows[i] = _P.encode_room_job(job)
            if clock:
                clocks[k] = clock
    return dict(room, jobs=rows, identities=identities, **({"run_clocks": clocks} if clocks else {}))


def _sample_peers(w, ctx, previous, anchored, now):
    peers = {h: dict({k: st[k] for k in ("pool_holds", "disk_gate", "gate", "overrides", "t", "job_limit_revision", "job_limit_error") if k in st},
                     shared_room=peer_room(st)) for h, st in w.peer_st.items()}
    epoch = (getattr(w, "plan_meta", None) or {}).get("planner_epoch", getattr(w, "_prev_plan_epoch", 0))
    decoded: dict = {h: {} for h in set(ctx["members"]).union(*ctx["speers"].values()) if h != w.host}
    for h in decoded:
        peers[h]["shared_room"] = _anchor_room(h, peers[h]["shared_room"], w.peer_st[h].get("running") or (),
                                                previous, anchored, now, decoded[h])
        meta = w.peer_st[h].get("plan_meta") or {}
        peers[h]["version"] = meta.get("plan_version")
        if type(meta.get("planner_epoch")) is int:
            epoch = max(epoch, meta["planner_epoch"])
    return peers, epoch, decoded


def build_forecast_input(worker, queues, reqs, limits, now, pol, *, samples=None, marks=None):
    """采集时隔离增量缓存，成功后由 forecast 与计划一起发布。"""
    w = copy(worker)
    w._shared_paths = {}  # 仅供本轮采集，不能随增量样本写回。
    w._durk_base = worker.durk  # 首次写入时才复制，命中时沿用原缓存。
    original = vars(w).copy()
    w.envc = worker.envc.copy()
    _isolate_share(w)
    w.load_eta()
    dd = w._dead_deps_at(now)
    wait = [r for r in reqs if r["key"] not in w.running]
    events, ctx, shared, share = _forecast_samples(w, queues, wait, now, pol)
    base = w.snapshot(limits, gp=w.gp, now=now)
    previous, anchored = (w._plan_anchors or {}).get("eta", {}), {}
    for job in base["jobs"]:
        _anchor_ends(w.host, job, job, previous, anchored, now)
    base["pol"] = _P.limit_view(pol)
    base["par_t"] = {k: w.par_t[k] for k in ctx["lvl"] if k in w.par_t and w.par_t[k] + _C.PAR_STEP_S > now}
    requests = tuple(w.as_job(r, now) for r in sorted(wait, key=lambda x: x["key"]) if r.get("est"))
    resume = _P.renew_resume(w.ovr, pol.get("renew_window"))
    reg = _build_ext_reg(base, now, ctx["ext_prof"], g_whole=bool(ctx["g_whole"]), cut=w.cutoff(),
                         keep=w.keep(), other=w.other, owner_extra=ctx["g_gpus"])
    peers, epoch, decoded = _sample_peers(w, ctx, previous, anchored, now)
    caps = w._forecast_card_caps(base, ctx["cards"], ctx["shut"], ctx["throttled"], ctx["stale_cap_cards"], now)
    # 满载标记仅供共享房间编码。本机模拟由 caps 控制宽限期。
    peers[w.host] = dict(base, epoch=epoch, model=w.model(), room_full=w.ufull, pool_holds=w.pool_holds,
                         reg=reg, caps=caps, spare=w.spare_cards(ctx["cards"], now))
    ends = w.dep_base_ends()
    matches, syncing = _claim_samples(w, ctx["shared_queues"], ctx["claims"], ctx["speers"], now, ends, dd, previous, anchored)
    ctx.update(matches=matches, syncing=syncing)
    deps = dict(ends=ends, claim_ends={k: end for k, (job, end) in matches.items() if job}, syncing=syncing,
                index=w.dep_idx, dead=w.dead, blocked=dd,
                stale=frozenset(getattr(w, "dep_board_stale", None) or ()),
                running={(k, j["name"]): _DP.dep_keys(j) for k, j in w.running.items()},
                lanes=getattr(w, "dep_lanes", None) or w.peer_todo)
    models = dict(key=w.durs_key, eta=(w.eta, w.eta_prog, w.eta_verified, w.eta_t), anchored=anchored)
    # 单元申请不在清单的 durs_key 里。截止下界单独变化时，等卡后的放行时刻也要重算。
    deadline = w.cutoff()
    rows = tuple(dict({k: r[k] for k in ("key", "name", "project", "held", "wait_pool", "dur", "est", "dep", "ngpu", "scratch", "scratch_error", "excl", "share_gpu", "tag")
                       if k in r}, lane=_C.lane_key(r), joint=bool((r.get("q") or {}).get("joint")),
                      slot_cut=r.get("cut") if deadline and r.get("kind") == "slot" else None) for r in wait)
    data = dict(as_of=now, host=w.host, hosts=peers, reqs=rows, requests=requests,
                shared=shared, claims=ctx["claims"], speers=ctx["speers"], dependencies=deps,
                duration_models=models, fair_share=share, policy=pol,
                events=events, live_ram=w.live_ram_peaks(pol, now=now), overrides=tuple(w.ovr),
                previous=w.plan_key, anchors=w._plan_anchors, published_at=w.plan["t"],
                peer_versions=tuple(st["t"] for st in w.peer_st.values() if st.get("t")))

    def expand(fc, key):
        if marks is not None:
            marks.update(key=key, main=_time.monotonic(), retry_key=dict(key))
            previous = getattr(worker, "_forecast_retry", None)
            if previous:
                prior, count, end, delay = previous
                # 到期重算展开前尚未重测 fit，额外核对卡的可用显存桶。
                if key["capacity"][-1] == prior["capacity"][-1] and _same_events(key, prior):
                    marks["timeouts"] = count
                    elapsed = marks["start"] - end
                    if 0 <= elapsed < delay:
                        marks["backoff"] = delay - elapsed
                        raise _ForecastBackoff
            ctx["metrics"] = marks
        return _expand_forecast(w, fc, queues, wait, ctx, resume, key)

    frozen = _freeze(data, {})
    if marks is not None:
        marks["sample"] = _time.monotonic()
    fc = ForecastInput(expand=expand, decoded=decoded, **frozen)
    if samples is not None:
        samples.update({k: v for k, v in vars(w).items() if v is not original.get(k, _UNSET)})
    return fc
