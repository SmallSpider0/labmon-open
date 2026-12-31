"""推演：计划键、死区与失效原因。"""
import json
from collections import Counter
from . import frontier as _F
from .. import common as _C, crash as _CR, deps as _DP, pure as _P, queue as _Q, sched as _S
from .base import (
    CPU_PLAN_STEP, ETA_PLAN_STEP_S, HIST_SHARE_PLAN_STEP_H, RAM_PLAN_STEP_GB, RUN_TOT_PLAN_STEP_M,
    SCRATCH_PLAN_STEP_GB, SPEC_ID, VRAM_PLAN_STEP_MB, _check_budget, _deadband_item, _instant_spec, _plan_sample, spec_key,
)
from .room import _RoomHost, _UNSET
from .snapshot import _idle_mask, room_key


_CAP_HARD_STEPS = 4
FORECAST_SOFT_MIN_S = 60         # 连续估计变化距上次发布至少等一分钟


def _active_queues(lanes):
    qs, shl, shared = lanes[:3]
    return [q for q in list(qs) + [v for k, v in shl.items() if shared[k]["fc"]] if q["jobs"]]


def _input_counts(lanes, marks):
    active = _active_queues(lanes)
    waits = {(_Q.run_key(q, x["name"]), x["name"]): _DP.dep_keys(x, q["project"]) for q in active
             for x in (_F.dependency_rows(q["jobs"]) if _F.FORECAST_FRONTIER else q["jobs"])}
    marks.update(input_lanes=len(active), input_jobs=sum(len(q["jobs"]) for q in active),
                 dep_edges=sum(map(len, waits.values())))
    return waits


def _needs_scratch(fc, pending):
    """本机请求、在跑与展开的清单共用规格。同伴另有在跑旁表和压缩的私有待办。"""
    if any((j.get("scratch") or 0) > 0 for rows in (fc.reqs, fc.hosts[fc.host]["jobs"], pending) for j in rows):
        return True
    peers = {h for k, _, planner, _ in fc.shared if planner == fc.host for h in fc.speers[k] if h != fc.host}
    for h in peers:
        view = fc.hosts[h].get("shared_room") or {}
        if any(n > 0 for n in (view.get("scratch") or {}).values()):
            return True
        if any(len(r) > 10 and isinstance(r[10], dict) and r[10].get("sc", 0) > 0
               for lane in view.get("priv") or () if isinstance(lane, dict) for r in lane.get("j") or () if isinstance(r, (list, tuple))):
            return True
    return False


def _capacity_key(base, prev, anchors, scratch):
    return (_plan_sample(prev, anchors, "scratch", base.get("scratch_room") if scratch else None, SCRATCH_PLAN_STEP_GB),
            _plan_sample(prev, anchors, "mem", base["room"], RAM_PLAN_STEP_GB),
            _plan_sample(prev, anchors, "cpu", base["cpu_room"], CPU_PLAN_STEP),
            tuple((c["uuid"], _plan_sample(prev, anchors, ("free", c["uuid"]), c["free"], VRAM_PLAN_STEP_MB))
                  for c in base["cards"]))


def _limits(base):
    return (base.get("scratch_margin"), base["cpu_cap"], base["limit"], base.get("mem_cap"),
            tuple(sorted(base["tags"].items())))


def _near_capacity(a, b):
    """容量用量化桶比较，卡按原顺序核对。"""
    def near(x, y):
        return x == y or x is not None and y is not None and abs(x - y) < _CAP_HARD_STEPS
    return (len(a[3]) == len(b[3]) and all(near(x, y) for x, y in zip(a[:3], b[:3]))
            and all(i == j and near(x, y) for (i, x), (j, y) in zip(a[3], b[3])))


def _deadband_map(prev, items, step, omit_zero=False):
    """对排序后的 (key, val) 序列统一套 _deadband_item，返回 (缓存键元组, 新锚点字典)。"""
    out, nxt = [], {}
    for k, val in items:
        tok, anch = _deadband_item(prev, k, val, step, omit_zero=omit_zero)
        nxt[k] = anch
        if not (omit_zero and tok == 0):
            out.append((k, tok))
    return tuple(out), nxt


def _eta_plan_key(running, eta, eta_prog, eta_verified, eta_t, now):
    """缓存直接比较已锚定的释放时刻，保留进度来源与过期事件。"""
    out = []
    for k, j in sorted(running.items()):
        if j["hold"]:
            continue
        ek = "%s|%s" % (j.get("project"), j["name"])
        e = eta.get(ek)
        source = (ek in eta_prog, ek in eta_verified, e > now) if e and eta_t >= j["t0"] else None
        out.append((k, _P.run_identity(j), source, j["t1"]))
    return tuple(out)


def _durs_plan_key(durs_key, prev):
    """保留 durs_key 全部结构与依赖版本，仅对 durs_key[4]（run_tot 分钟数）套 5 分钟死区（#1595）。"""
    if not durs_key or len(durs_key) < 5:
        return durs_key, {}
    nxt = {}

    def sample(group, row):
        if len(row) < 2 or type(row[1]) not in (int, float):
            return row
        k = (group, row[0], row[2] if len(row) >= 3 else None)
        return (row[0], _plan_sample(prev, nxt, k, row[1], RUN_TOT_PLAN_STEP_M), *row[2:])

    groups = tuple((g, tuple(sample(g, r) for r in rows)) for g, rows in durs_key[4])
    return durs_key[:4] + (groups,) + durs_key[5:], nxt


def _hist_share_plan_key(sig, prev):
    """对 DecayAcc 累计卡·时签名套 0.1 卡·时死区（过滤短任务微抖动，保留实质用量与 late 刷新，#1595）。"""
    if sig is None:
        return (), {}
    out, nxt = [], {}
    for k, items in (("raw", sig[0]), ("late", (("late", sig[1]),))):
        key, nxt[k] = _deadband_map((prev or {}).get(k), items, HIST_SHARE_PLAN_STEP_H, omit_zero=True)
        out.append(key)
    return tuple(out), nxt


def _shared_changes(old, new):
    """共享清单按队列、同伴对齐。同一台的容量签名只比较一次，不透出动态字段名。"""
    before = {row[0]: row[1:] for row in old}
    seen = set()
    if tuple(before) != tuple(row[0] for row in new):
        yield "shared.queues"
    for key, fc, proxy, claims, peers in new:
        if key not in before:
            continue
        for field, a, b in zip(("fc", "proxy", "claims"), before[key], (fc, proxy, claims)):
            if a != b:
                yield "shared." + field
        prev = before[key][-1]
        hosts = {row[0]: row[1:] for row in prev}
        if tuple(hosts) != tuple(row[0] for row in peers):
            yield "shared.peers"
        for h, take, room in peers:
            if h not in hosts:
                continue
            old_take, old_room = hosts[h]
            if old_take != take:
                yield "peer_take"
            if h in seen or old_room == room:
                continue
            seen.add(h)
            left, right = json.loads(old_room or "{}"), json.loads(room or "{}")
            for field in ("mem", "cpu", "mem_hi", "cards", "jobs", "run_clocks", "job_util", "live_cards", "priv", "plan_runs", "ram_hint"):
                if left.pop(field, _UNSET) != right.pop(field, _UNSET):
                    yield "peer_room." + field
            if left != right or not old_room or not room:
                yield "peer_room"


def _pool_reservations(local, local_holds, states, peers):
    """初始预约和缓存键共用同一组规范任务标识。"""
    for host in [local] + [h for h in peers if h != local]:
        holds = local_holds if host == local else states[host].get("pool_holds")
        for item in holds or ():
            if isinstance(item, (list, tuple)) and len(item) == 2:
                yield host, (str(item[0]), str(item[1]))


def _room_events(raw):
    """只在同伴摘要变化时比较离散事件，保留任务身份、卡归属、门控和依赖。"""
    if not raw:
        return None
    # room_key 已去掉连续计时。保留限额、触线和越过死区的自然结束时间。
    v = json.loads(raw)
    for field in ("job_util", "live_cards", "plan_runs", "reclaim", "ps_d0", "ps_cr", "ps_k", "ram_hint", "est_t1", "cu"):
        v.pop(field, None)
    mem = v.get("mem")
    v["capacity"] = (v.pop("scratch_room", None), mem.pop(0) if mem else None, v.pop("cpu", None),
                     tuple((c[0], c.pop(2)) for c in v["cards"]))
    v["jobs"] = [(i, {k: val for k, val in zip(_P.ROOM_JOB, row) if k not in ("t0", "t1", "vram", "ram", "cpu")})
                 for i, row in v["jobs"]]
    _private_events(v)
    if v.get("ext_reg"):
        v["ext_reg"] = v["ext_reg"][4:]
    return v


def _private_events(v):
    for lane in v.get("priv", ()):
        lane[2] = lane[6] = None
        for job in lane[-1]:
            job[2:5] = [None] * 3
            job[7:9] = [None] * 2
            job[10] = {k: val for k, val in (job[10] or {}).items() if k in ("g", "d", "da", "nm", "am", "sc", "se")}


def _share_members(rows):
    return Counter((r[0],) + tuple(r[2:]) for r in rows)


def _shared_events(rows):
    rooms = {}
    lanes = []
    for k, fc, proxy, claims, peers in rows:
        for h, _, raw in peers:
            if h not in rooms:
                rooms[h] = _room_events(raw)
        lanes.append((k, fc, proxy, [claim[:-1] for claim in claims], [(h, take) for h, take, _ in peers]))
    return (lanes, rooms), {h: v.pop("capacity") for h, v in rooms.items() if v}


def _hard_part(name, value):
    """默认按硬事件处理。混合分量只取离散部分，提示不进键。"""
    if name in ("live_ram", "hist_share", "ext_profile"):
        return None
    if name in ("wait", "running"):
        return [r[:2] + r[3:] if name == "running" else r[:3] + r[5:] for r in value]
    if name == "unacct":
        return [r[:1] + r[2:] for r in value]
    if name == "peer_ends":
        return value[0], [k for k, _ in value[1]]
    if name == "durs" and value and len(value) >= 5:
        return value[:3], [(g, [r[0] for r in rows]) for g, rows in value[4]]
    return _share_events(name, value)


def _share_events(name, value):
    if name == "peer_share":
        return _share_members(value)
    if name == "pool_ledgers" and value:
        return value[0], {pid: (row[0], _share_members(row[1]), row[-1]) for pid, row in value[1].items()}
    if name == "backlog_share" and value:
        return value[0], _share_members(value[1]), value[-1]
    return value


def _parts(k, v):
    if k == "capacity":
        return None, {None: v}
    if k == "shared":
        return _shared_events(v)
    return _hard_part(k, v), {}


def _events(key, previous):
    """仅用于缓存、软节流和退避。"""
    for k, v in key.items():
        if k not in previous:
            yield k
        elif v != previous[k]:
            a, x = _parts(k, v)
            b, y = _parts(k, previous[k])
            if a != b or any(not _near_capacity(x[h], y[h]) for h in x.keys() & y.keys()):
                yield k


def _same_events(key, previous):
    return not any(_events(key, previous))


def _pending_specs(fc):
    """沿用已展开的待排清单，按资源规格去重。命中路径不重读清单、不保留估时闭包。"""
    if not fc.queues:
        return (fc.anchors or {}).get("pending", ())
    qs, shl = fc.queues[:2]
    specs = {}
    for lane in list(qs) + list(shl.values()):
        if lane["kind"] != "queue":
            continue
        for job in _F.representatives(lane["jobs"]):
            _check_budget()
            x = dict(job, key=lane["key"], project=lane["project"], allowed=lane["allowed"], shared=lane.get("shared"))
            if lane.get("per_host"):
                x.update(per_host=lane["per_host"], lane=lane["key"])
            for field in SPEC_ID[1:]:
                x.pop(field, None)
            specs.setdefault(spec_key(x), x)
    return list(specs.values())


def _fit_key(fc, specs):
    """比较试放结果与整机独占门控。每次探测独占预约副本，绝不写回真实留卡表。"""
    base, now = fc.hosts[fc.host], fc.as_of

    cache = {}

    def fits(x, snap):
        if not (x.get("gang") or snap.get("cut") or snap.get("holds") or snap.get("gholds")):
            # 短键碰撞时仍比较完整即时规格。保留每个原始规格的键位置。
            key = id(snap), x["key"], x.get("ngpu"), x.get("vram"), x.get("cpus"), x.get("ram")
            row = _instant_spec(x)
            old = cache.get(key)
            if _P.job_block(snap.get("pol") or snap, x):
                return False
            if old and old[0] == row:
                return old[1]
            cache[key] = row, probe_fit(x, snap)
            return cache[key][1]
        return probe_fit(x, snap)

    def probe_fit(x, snap):
        probe = _S.probe_snapshot(snap, brief=True)
        cards, _, _ = _S.evaluate_candidate(x, probe, now)
        # 成组成员放得下时只记最早可放时刻，仍需等其余成员。
        return cards is not None or bool(probe["gfirst"])

    result, hosts = [], {}
    for x in specs:
        _check_budget()
        result.append(fits(x, base))
        for h in sorted(fc.speers.get(x["key"], {})):
            if h == fc.host:
                continue
            if h not in hosts:
                view = fc.hosts[h].get("shared_room")
                if not view:
                    continue
                hosts[h] = _RoomHost(view, drop_book=True).at(now)
            result.append(fits(x, hosts[h]))
    # 即使另有资源不足，整机独占对外部 CPU 的门槛也必须立即生效。
    if any(x.get("excl") == "host" for rows in (specs, fc.reqs, base["jobs"]) for x in rows):
        result.append(fc.events["ext_cpu"])
        result.extend(s["cpu"] is not None and s["cpu"] > _C.VOID_CPU for s in hosts.values())
    return tuple(result)


def _policy(value):
    if isinstance(value, dict):
        return {k: _policy(v) for k, v in value.items() if k not in ("trial_serial", "external_contended", "sleeping")}
    if isinstance(value, (list, tuple)):
        return [_policy(v) for v in value]
    return value


def _control_change(old, new):
    """抢占仅认控制事件。估计、占用、可加行卡和任务进展只进缓存键。"""
    if old.get("component") != new.get("component"):
        return "planner" if old.get("component", (None,))[0] != new.get("component", (None,))[0] else "topology"
    if new.get("empty") and not old.get("empty"):
        return "empty"
    for k in ("topology", "overrides", "gate", "disk_gate", "allow_shared_gpu", "peer_controls", "guest_whole", "guest_gpus",
              "limits", "quotas", "policy", "job_limits", "host_pref", "controls", "inventory", "peer_inventory"):
        a, b = old.get(k), new.get(k)
        if a != b and _changed(k, a, b):
            return k


def _changed(k, a, b):
    if k == "controls":
        return bool(a and b and any(a[h][1:] != b[h][1:] or not _P.control_matches(a[h][0], b[h][0])
                                    for h in a.keys() & b.keys()))
    if k == "peer_inventory":
        return bool(a and b and any(a[h] != b[h] for h in a.keys() & b.keys() if None not in (a[h], b[h])))
    if k == "inventory":
        return a is not None and b is not None
    return k not in ("policy", "job_limits") or _policy(a) != _policy(b)


def _plan_changes(old, new):
    """只解释已发生的键差异，不参与命中判定。"""
    changed = []
    for name, value in new.items():
        prev = old.get(name, _UNSET)
        if prev == value:
            continue
        parts = []
        if name == "shared":
            parts = list(dict.fromkeys(_shared_changes(prev, value)))
        elif name == "wait" and [r[:2] for r in prev] == [r[:2] for r in value]:
            parts = ["wait." + field for i, field in enumerate(("held", "dur", "est", "dep", "spec"), 2)
                     if any(a[i] != b[i] for a, b in zip(prev, value))]
        elif name == "peer_share":
            # 签名按卡数优先排序，换卡可使同项目各行换序。
            if _share_members(prev) == _share_members(value):
                parts = ["peer_share.cards"]
        changed.extend(parts or [name])
    return changed


def _forecast_plan_key(fc, pending=None, decoded=None):
    """只从本轮输入和上次成功发布的锚点生成比较键，探测不移动锚点。"""
    pending = _pending_specs(fc) if pending is None else pending
    scratch = _needs_scratch(fc, pending)
    now, pol, wait = fc.as_of, fc.policy, fc.reqs
    base, dep, share = fc.hosts[fc.host], fc.dependencies, fc.fair_share
    base_ends, live_ram = dep["ends"], fc.live_ram
    # 周期刷新从空锚点采样，所有分量共用这一次判定。
    fresh = fc.fresh
    pa = {} if fresh else fc.anchors or {}
    anchors: dict = dict(eta=fc.duration_models["anchored"], acct_ram={}, claims={}, rooms={}, wait={}, bh0={}, bh1={})
    peer_none = tuple(sorted(k for k, v in base_ends.items() if v is None))
    peer_num_items = sorted((k, float(v)) for k, v in base_ends.items() if v is not None and v != 0)
    peer_num_key, anchors["peer_ends"] = _deadband_map(pa.get("peer_ends"), peer_num_items, ETA_PLAN_STEP_S)
    running = {j["key"]: j for j in base["jobs"]}
    run_rows = []
    for k, j in sorted(running.items()):
        rtok = _plan_sample(pa.get("acct_ram"), anchors["acct_ram"], k, j["ram"], RAM_PLAN_STEP_GB)
        run_rows.append((k, j["name"], rtok, bool(j.get("ram_no_shrink")),
                         bool(j.get("vrel")), (j.get("use") or {}).get("v_off") is not None,
                         j.get("pool_max_job_min"), j.get("timeout_min"), j.get("equiv_rate"), j.get("overrun_at"),
                         j["t0"], tuple(j["gpus"]), _idle_mask(j, j["gpus"]), j.get("scratch"), j.get("excl"), j.get("pool"), j.get("fair_charge"), j.get("fair_owner"), j.get("fair_epoch"),
                         _P.run_identity(j), j.get("share_gpu")))
    live_ram_key, anchors["live_ram"] = _deadband_map(
        pa.get("live_ram"),
        sorted((k, float(v)) for k, v in live_ram.items()),
        RAM_PLAN_STEP_GB,
    )
    durs_key, anchors["run_tot"] = _durs_plan_key(fc.duration_models["key"], pa.get("run_tot"))

    def wait_dur(r):
        if not r.get("dur"):
            return r.get("dur")
        k = (r["key"], r["name"])
        return _plan_sample(pa.get("wait"), anchors["wait"], k, r["dur"], RUN_TOT_PLAN_STEP_M)

    key: dict = {
        **fc.events, "pool_ledgers": (),
        "wait": tuple(sorted((r["key"], r["name"], bool(r["held"]), wait_dur(r),
                              tuple((r.get("est") or {}).get(x) for x in ("vram", "ram", "cpus", "util")), bool(r.get("dep")),
                              (r.get("ngpu"), r.get("scratch"), r.get("scratch_error"), r.get("excl"), r.get("share_gpu"),
                               r.get("tag"), r.get("wait_pool"), r.get("slot_cut"))) for r in wait)),
        "running": tuple(run_rows),
        "live_ram": live_ram_key,
        "ram_off": (base["ram_shrink_off"], base["ram_oom_cool"]),
        # 只复核上次实际引用的版本。被引用方不订阅发布机的每轮更新。
        "plan_refs": tuple((h, fc.hosts.get(h, {}).get("version"))
                           for h, _ in (fc.previous or {}).get("plan_refs", ())),
        "durs": durs_key,
        "overrides": fc.overrides,
        "eta": _eta_plan_key(running, *fc.duration_models["eta"], now=now),
        "policy": pol,
        "dep_idx": frozenset(dep["index"].items()),
        "dead_deps": frozenset((k, v[0]) for k, v in dep["blocked"].items()),
        "dep_board_stale": dep["stale"],
        "peer_ends": (peer_none, peer_num_key),
    }
    previous = {} if fresh else fc.previous

    def history(book, prefix="", pid=None):
        out = []
        for i, sig in enumerate(book["hist"]):
            k = prefix + str(i)
            if pid is None:
                part, anchors[k] = _hist_share_plan_key(sig, pa.get(k))
            else:
                part, anchors[k][pid] = _hist_share_plan_key(sig, pa.get(k, {}).get(pid))
            out.append(part)
        return tuple(out)

    bl_extra_key = ()
    extra = share["extra"]
    if share["expanded"] and "pools" in extra:
        ledgers = {}
        prior = (previous.get("pool_ledgers") or (None, {}))[1]
        for pid, book in extra["pools"].items():
            runs = _S.peer_runs_plan_key(book["peer_runs"], prior[pid][1] if pid in prior else ())
            ledgers[pid] = (book["pol"], runs, *history(book, "bh", pid), tuple(sorted(book["peer_wait"])))
        key["pool_ledgers"] = (extra["host_pool"], ledgers)
    elif share["expanded"]:
        old_bl = previous.get("backlog_share")
        bl_extra_key = (extra["hosts"], _S.peer_runs_plan_key(extra["runs"], old_bl[1] if old_bl else ()),
                        *history(extra, "bh"), tuple(sorted(extra["wait"])))
    # 同一台同伴机可能消费多条清单，每次构造 plan_key 只解码一次。
    room_keys = {}
    claim_ends = dep["claim_ends"]

    def peer_key_for(h, x):
        st = fc.hosts[h]
        if h not in room_keys:
            anchors["rooms"][h] = {}
            room_keys[h] = room_key(st.get("shared_room"), pa.get("rooms", {}).get(h), anchors["rooms"][h],
                                    scratch=scratch, now=now, decoded=(decoded or {}).get(h))
        gates = bool(x.get("take")), bool((st.get("gate") or {}).get("on")), bool((st.get("disk_gate") or {}).get("on"))
        return h, gates, room_keys[h]

    def claim_key(qk, project, c):
        key = qk, c[0]
        ev = claim_ends.get(key)
        # 最后一项是连续估计，其余均为硬事件，同步到期不受软节流影响。
        state = (c[0], c[3], c[4], (project, c[0]) in dep["syncing"], key in claim_ends, ev is not None)
        if ev is None:
            return state + (0,)
        ak = (qk, c[0], c[3])
        return state + (_plan_sample(pa.get("claims"), anchors["claims"], ak, ev, ETA_PLAN_STEP_S),)

    key.update({
        "job_limits": (base.get("pol"), tuple(sorted((h, st.get("job_limit_revision"), st.get("job_limit_error"))
                                                    for h, st in fc.hosts.items()
                                                    if st.get("job_limit_revision") or st.get("job_limit_error")))),
        "gangs": tuple((gk, g["at"] and (0 if g["at"] <= now else round(g["at"] / 60)), tuple(sorted((k, n, e and e <= now) for (k, n), e in g["local"].items())))
                       for gk, g in sorted(base["gangs"].items())),
        "excl_hold": tuple((k, h["until"], tuple(h["names"])) for k, h in _CR.active(base["holds"], now).items()),
        "pool_holds": tuple(sorted(_pool_reservations(fc.host, base["pool_holds"], fc.hosts, fc.hosts))),
        "peer_wait": tuple(sorted(share["wait"])),
        "peer_share": _S.peer_runs_plan_key(share["runs"], previous.get("peer_share", ())),
        "hist_share": history(share),
        "backlog_share": bl_extra_key,
        "shared": tuple((k, fch, sig,
                         tuple(sorted(claim_key(k, project, c) for c in fc.claims[k])),
                         tuple(sorted(peer_key_for(h, x)
                                      for h, x in fc.speers[k].items() if h != fc.host)) if fch == fc.host else ())
                        for k, project, fch, sig in fc.shared),
    })
    key["capacity"] = _capacity_key(base, pa.get("capacity"), anchors.setdefault("capacity", {}), scratch)
    key["limits"] = _limits(base)
    anchors["needs_scratch"] = scratch
    if fc.queues:
        _pending_fit(fc, key, anchors, pending)
    else:
        key["fit"] = (fc.previous or {}).get("fit", ()) if fresh else _fit_key(fc, list(fc.requests) + pending)
    return key, anchors


def _pending_fit(fc, key, anchors, specs):
    anchors["pending"] = specs
    # 非周期重算在比较旧键时已用本轮快照试放。规格与顺序未变时直接沿用本轮结果。
    if "fit" not in key or fc.fresh or specs != (fc.anchors or {}).get("pending"):
        key["fit"] = _fit_key(fc, list(fc.requests) + specs)
