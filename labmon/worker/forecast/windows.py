"""推演：依赖窗口与阻塞归因。"""
import bisect
import math
from . import frontier as _F
from . import res_index as _R
from .. import common as _C, deps as _DP, pure as _P, queue as _Q, sched as _S
from ..pure import _fin, _rel_t1
from .base import _SIM_EPHEMERAL_KEYS, _init_card_cap, _init_ufull
from .rate import _ps_apply_t1, _ps_init_live, _run_clock
from .snapshot import _norm_ext_reg, sim_snapshot
from .wake import VersionedEvents


def _stuck_reason(k, never, blocked, gang, on_dep, project, dep_keys, *,
                  ends=None, dead=(), dead_deps=(), horizon_end=None, ext_unk=False, gang_why=None, fallback=None):
    """推演（simulate 与 backlog_sched 共用）未排完车道的停滞原因归因与 on_dep 标记。"""
    if on_dep is not None and (never["hold"] if never else blocked or gang):
        on_dep[k] = (never or blocked or gang)["name"]
    if never:
        return "前面的占位任务不知道何时放行" if never["hold"] else "前面的 %s 不知道要跑多久（没估时也没有同类历史）" % never["name"]
    if blocked:
        if ends is not None or dead or dead_deps:
            failed, unknown, late = _DP.dep_blocked(dep_keys, ends, dead, dead_deps=dead_deps, horizon_end=horizon_end)
            if failed and unknown:
                return "%s 等的 %s 跑失败了，另有 %s 跑不成或不知道何时跑完" % (
                    blocked["name"], _DP.dep_names(failed, project), _DP.dep_names(unknown, project))
            if failed:
                return "%s 等的 %s 跑失败了" % (blocked["name"], _DP.dep_names(failed, project))
            if unknown:
                return "%s 等的 %s 跑不成或不知道何时跑完" % (blocked["name"], _DP.dep_names(unknown, project))
            if late:
                return "%s 等的 %s 推演视界内跑不完" % (blocked["name"], _DP.dep_names(late, project))
            if (project, blocked["name"]) in (dead_deps or ()):
                return "%s 陷入依赖成环，不会放行" % blocked["name"]
        if dep_keys:
            return "%s 等的 %s 跑不成或不知道何时跑完" % (blocked["name"], _DP.dep_names(dep_keys, project))
        return fallback or ("%s 前置依赖未就绪，跑不成或不知道何时跑完" % blocked["name"])
    if gang_why and gang:
        return gang_why
    if ext_unk:
        return "共享清单在池内别的主机上认领着的行不知道何时跑完（所在主机失联或推演不出），占满了全池并行数"
    if gang:
        return "%s 是成组 %s 的，同组还排不上（凑不齐、成环，或别的主机上的成员说不出何时能放行）" % (gang["name"], gang["gang"])
    return fallback


def _cycle_rows(q, dead):
    # 无失败源时，并行清单中没有出边的行既不在环上，也不会依赖环。串行相邻边仍需全部行。
    jobs = q.get("jobs") or ()
    if (_R.enabled.get() and _F.FORECAST_FRONTIER and not dead and (q.get("par") or 1) > 1
            and isinstance(jobs, _F.LazyLaneView)):
        return _F.dependency_rows(jobs)
    return jobs


def _sim_dead_deps(queues, ends, dead, dead_deps):
    """推演（simulate 与 backlog_sched 共用）获取固有不可自愈死依赖任务集合（#870）：
    - 若调用方已显式传入 dead_deps（如 Worker.forecast 透传 self.dead_deps），直接复用、零重复计算；
    - 否则若存在 par > 1 队列且存在已失败集 dead 或依赖边，调用唯一 deps.dead_dep_closure() 推导传递闭包。"""
    if dead_deps is not None:
        return set(dead_deps)
    if not any((q.get("par") or 1) > 1 for q in queues or ()):
        return set()
    has_dep = bool(dead) or any(any(_F.dependency_rows(q.get("jobs") or ())) for q in queues or ())
    if not has_dep:
        return set()
    dep_idx = {k: "done" for k, v in (ends or {}).items() if v == 0}
    for k in dead or ():
        dep_idx[k] = "failed"
    lanes_in, active = [], set()
    for q in queues or ():
        proj = q.get("project")
        jnames, dmap, any_map = [], {}, {}
        for x in _cycle_rows(q, dead):
            nm = x["name"]
            jnames.append(nm)
            k = (proj, nm)
            active.add(k)
            dep_idx[k] = "pending"
            dk = _DP.dep_keys(x, proj)
            if dk:
                dmap[nm] = [[p, n] for p, n, _ in dk]
                hard_set = {(p, n) for p, n, a in dk if not a}
                any_only = [[p, n] for p, n, a in dk if a and (p, n) not in hard_set]
                if any_only:
                    any_map[nm] = any_only
        if jnames:
            lanes_in.append((proj, jnames, dmap, any_map, q.get("par") or 1))
    return set(_DP.dead_dep_closure(dep_idx, lanes_in, dep_where=active))


def _resume_at(snapshot, lane, now, pool=None):
    """模拟时间轴上的解禁事件。无限期不产生可放行时刻，实际放行仍须重新准入。"""
    rules = snapshot.get("target_pause")
    if rules:
        hit = _P.target_pause_hit(rules, lane["project"], now, pool if lane.get("joint") else lane.get("shared"))
        if hit:
            # 状态按整数秒输出，不能四舍五入到实际解除之前。
            return math.ceil(hit["until"]) if hit.get("until") else float("inf")
    return now


class _LaneWindow:
    """下标始终指向原清单。串行保留全部行，只在队首复核依赖。"""

    def __init__(self, q):
        self.q = q
        self.par = q.get("par") or 1
        self.version = self.dep_generation = 0
        self.frontier = _F.LaneFrontier(q) if _F.FORECAST_FRONTIER else None
        self.ready, self.dk, self.pending = [], [], {}
        self.met = {}
        self.first_dead = None

    def fill(self, stop):
        """无依赖、无死行的区间直接登记原下标。"""
        start = len(self.dk)
        self.ready.extend(range(start, stop))
        self.dk.extend([()] * (stop - start))

    def blocked(self):
        return min(self.pending) if self.pending else self.first_dead


def _clear_pending(lanes, ends):
    # 本轮待排上游只能由本轮放行写入完成时间，不能沿用上轮的排期。
    for q in lanes:
        jobs = q["jobs"]
        if ends:
            names = jobs.names if isinstance(jobs, _F.LazyLaneView) else (job["name"] for job in jobs)
            for name in names:
                ends.pop((q["project"], name), None)
        for name in q.get("_priv_nms") or ():
            ends.pop((q["project"], name), None)


class _DepWindows:
    """一次推演共用一份反向索引。事件到时才解锁，拼卡改期后旧事件失效。"""

    def __init__(self, lanes, now, ends, dead, dset):
        self.t, self.ends, self.dead, self.dset = now, ends, dead, dset
        self.lanes, self.downstream, self.timeline = {}, {}, VersionedEvents()
        self.events = self.timeline.heap
        self.index = _F.DepBarrierIndex() if _F.FORECAST_FRONTIER else None
        if self.index:
            self.downstream = self.index.downstream
        self.wake = None
        _clear_pending(lanes, ends)
        for q in lanes:
            lane = self.lanes[q["key"]] = _LaneWindow(q)
            jobs = q["jobs"]
            if self.index and not dset and isinstance(jobs, _F.LazyLaneView):
                for i in jobs.dependent:
                    lane.fill(i)
                    self.add(q, jobs[i])
                lane.fill(len(jobs))
            elif self.index and not dset and not any(_F.dependency_rows(jobs)):
                lane.fill(len(jobs))
            else:
                for job in jobs:
                    self.add(q, job)
        if self.index:
            # 后补的私有行按当时的终态登记，不能复用已消费过事件的旧屏障。
            self.index.groups.clear()

    def subscribe(self, keys, target, shared=False):
        met = count = 0
        for edge in keys:
            end = _DP.dep_end((edge,), 0, self.ends, self.dead)
            if end is not None and end <= self.t:
                met = max(met, end)
                continue
            key = edge[:2]
            if key not in self.downstream and self.ends.get(key) is not None:
                self.timeline.set(key, self.ends[key])
            self.downstream.setdefault(key, []).append((target, edge) if shared else target)
            count += 1
        return met, count

    def add(self, q, job):
        lane = self.lanes[q["key"]]
        i = len(lane.dk)
        keys = _DP.dep_keys(job, q["project"])
        lane.dk.append(keys)

        def waiting(project, row):
            if not keys:
                return False
            if self.index:
                return self.index.wait(self, lane, i, keys)
            met, count = self.subscribe(keys, (lane, i))
            if count:
                lane.pending[i] = count
            else:
                lane.met[i] = met
            return i in lane.pending

        ready, dead = _Q.pick_window_indices([i], q["jobs"], q["project"], lane.par, 1, self.dset, waiting=waiting)
        lane.ready.extend(ready)
        lane.version += 1
        if lane.first_dead is None:
            lane.first_dead = dead

    def ready_at(self, lane, i, since):
        """并行只读取已解锁的行，多上游任务受资源阻挡时不必反复遍历依赖。"""
        if not lane.dk[i]:
            return None
        if lane.par == 1:
            return _DP.dep_end(lane.dk[i], since, self.ends, self.dead)
        return max(since, lane.met[i])

    def set_end(self, key, end):
        self.ends[key] = end
        if key in self.downstream:
            self.timeline.set(key, end)

    def advance(self, t):
        self.t = t
        for at, key in self.timeline.due(t):
            if self.ends.get(key) != at:
                continue
            if self.index:
                self.index.finish(self, key, at)
                continue
            for lane, i in self.downstream.pop(key, ()):
                if isinstance(self.ends[key], _DP.TimeoutEnd) and any(e[:2] == key and not e[2] for e in lane.dk[i]):
                    continue
                lane.pending[i] -= 1
                if not lane.pending[i]:
                    del lane.pending[i]
                    lane.met[i] = at
                    bisect.insort(lane.ready, i)
                    lane.version += 1

    def schedule(self, push):
        # 外部依赖可能没有本机资源释放事件。只向公共时钟登记最近一次唤醒。
        if self.events and self.events[0][0] != self.wake:
            self.wake = self.events[0][0]
            push(self.wake)

    def sync_waits(self, syncing):
        """沿未解锁的依赖边传播。只作归因，所有前置都在等同步才传给下一行，环不会解开。"""
        if not syncing or not self.downstream:
            return syncing
        waiting = set(syncing)
        todo, counts = list(waiting), {}
        while todo:
            key = todo.pop()
            for w, i in self.index.syncing(self.lanes, key, counts) if self.index else self.downstream.get(key, ()):
                if not self.index:
                    counts[w, i] = counts.get((w, i), 0) + 1
                    if counts[w, i] != w.pending[i]:
                        continue
                job = w.q["jobs"][i]
                pair = w.q["project"], job["name"]
                if pair in waiting or pair in self.dset or not job.get("dur") or job.get("miss") or job.get("gang"):
                    continue
                waiting.add(pair)
                todo.append(pair)
        return waiting

    def sync_only(self, q, syncing, horizon_end, quota=False, hosts=()):
        """只看实际挡住窗口的行。串行只查队首，并行不能靠第一条依赖替整条车道下结论。"""
        w = self.lanes[q["key"]]
        if not syncing or w.first_dead is not None:
            return False
        if w.par > 1 and w.ready and not quota:
            return False
        indices = w.ready[:1] if w.par == 1 else w.pending
        if quota and w.par > 1:
            indices = list(indices) + w.ready
        for i in indices:
            job = q["jobs"][i]
            if (q["project"], job["name"]) in self.dset or job.get("miss") or job.get("gang"):
                return False
            if job.get("miss_hosts") and hosts and not set(hosts).difference(job["miss_hosts"]):
                return False
            failed, unknown, late = _DP.dep_blocked(w.dk[i], self.ends, self.dead, self.dset, horizon_end)
            if failed or late or not (unknown or quota):
                return False
            if any(d[:2] not in syncing or d[:2] in self.dset for d in unknown):
                return False
        return bool(indices or quota)

    def fluid_limit(self, horizon):
        """等待行和就绪行交错时逐事件重选。整条车道都在等时，其他车道最多推进到最近的解锁点。"""
        for w in self.lanes.values():
            if w.par > 1 and w.ready and (w.pending or w.dk[w.ready[0]]):
                return self.t
        return min(horizon, self.events[0][0]) if self.events else horizon


def _fluid_dep_targets(lanes):
    """收集所有待排车道显式依赖引用的目标 (project, name) 集合（防止流体跳过下游等待目标，#920）。"""
    out = set()
    for q in lanes or ():
        proj = q.get("project")
        for x in list(q.get("_priv_dep_rows") or ()) + list(q.get("jobs") or ()):
            for dp, dn, _ in _DP.dep_keys(x, proj):
                out.add((dp, dn))
    return out


class _SimState:
    def __init__(self, now, snap, queues, focus, cut=None, horizon=None, pol=None, use=None, ends=None, dead=(),
                 on_dep=None, gangs=None, first=None, card_cap=None, owner_extra=None, book=None, cuse=None,
                 peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None,
                 card_cap_until=None, reasons=None, live_out=None, _ext_adj=None, ext_reg=None, keep_owner=False, prev_place=None, syncing=()):
        self.now, self.snap, self.queues, self.focus, self.cut = now, snap, queues, focus, cut
        self.prev_place = prev_place or {}
        self.syncing = syncing
        self.resume = {q["key"]: _resume_at(snap, q, now) for q in queues} if snap.get("target_pause") else {}
        self.horizon = _C.FORECAST_S if horizon is None else horizon
        self.pol = pol or _C.POLICY
        self.use0, self.ends, self.dead = use or {}, dict(ends or {}), dead
        self.on_dep, self.gangs, self.first = on_dep, gangs or {}, first
        self.card_cap, self.owner_extra, self.keep_owner, self.book = card_cap, owner_extra, keep_owner, book
        self.cuse0 = None if cuse is None else dict(cuse)
        self.pruns, self.pwait = [r for raw in peer_runs or () if (r := _S.fair_run(raw, self.pol)) is not None], set(peer_wait or ())
        self.reasons, self.live_out, self._ext_adj = reasons, live_out, _ext_adj
        S = self.S = sim_snapshot(snap, cut, self.gangs, first, owner_extra=owner_extra, keep_owner=keep_owner)
        S["pol"] = self.pol
        if ext_reg is not None:
            nr = _norm_ext_reg(ext_reg)
            if nr:
                S["_ext_reg"] = nr
            else:
                S.pop("_ext_reg", None)
        S["sim_util_gate"] = True
        if not isinstance(S.get("ufull_init"), dict):
            _init_ufull(S, S["jobs"], S.get("ufull") or S.get("ufull_init"))
        if S.get("clock_full"):
            measured = {}
            _init_ufull(measured, S["jobs"], set(S["clock_full"]) - set(card_cap_until or ()))
            S["clock_init"] = measured["ufull_init"]
        self.cap_init_lanes, self.cap_until = _init_card_cap(S["jobs"], card_cap, card_cap_until, now)
        self.sim_live_ram = (dict(live_ram) if live_ram is not None
                             else _S.live_ram_peaks(S["jobs"], now=now,
                                                    mem={"oom_kill": S.get("oom_kill")} if S.get("oom_kill") is not None else None,
                                                    skip_local=bool(S.get("ram_oom_cool")) or _S.ram_in_oom_cool(S, now)))
        self.dset = _sim_dead_deps(queues, self.ends, dead, dead_deps)
        self.out, self.freed, self.last, self.blocked = [], [], {}, {}
        self.gstuck, self.stuck_res = {}, {}
        self.row_since = {q["key"]: {} for q in queues}
        self.base_rs_map = {q["key"]: dict(q["row_since"]) if isinstance(q.get("row_since"), dict) else None for q in queues}
        self.init_done = False
        self.init_unk_n = sum(1 for y in S["jobs"] if not y.get("hold") and y.get("est_end"))
        self.init_ext_n = max(int(S.get("ext_n") or 0), 1 if (S.get("_ext_reg") and S["_ext_reg"][4]) else 0)
        self.r_wait, self.r_caps, self.r_fair, self.r_cut = set(), {}, {}, set()
        self.ps_cache, self.ends_at, self.smemo = {}, [], {}
        self.sim_uacc = _S.DecayAcc(self.pol["hl"], now)
        self.sim_cacc = _S.DecayAcc(self.pol["hl"], now) if self.cuse0 is not None else None
        self.dep_targets = _fluid_dep_targets(_F.dependency_lanes(queues))
        self.fl_sig_memo, self.fl_seg, self.fl_fail = {}, {}, None
        self.t, self.prev_t, self.prev_contended = now, now, False
        self.push_fn, self.rest, self.first_tick = None, (), True
        self.card_runs = _R.runs()
        self._init_live_jobs()
        self.deps = _DepWindows(queues, now, self.ends, dead, self.dset)
        _run_clock(S["jobs"], S, now, self._sync_ps_sim)

    def _init_live_jobs(self):
        S, now, live_out, _ext_adj = self.S, self.now, self.live_out, self._ext_adj
        for y in S["jobs"]:
            if y.get("project") and y.get("name"):
                self.ends.setdefault((y["project"], y["name"]), y.get("t1"))
            y["_fair_key"] = _P.fair_project(self.pol, y.get("project"), y.get("fair_owner"))
            if not _S.same_source(y, self.pol) or not _P.fair_chargeable(self.pol, y.get("project"), y, legacy=True):
                # 仅清推演副本的份额，绑卡与资源占用保留到任务结束。
                y["cards"] = 0.0
            elif not y["hold"] and y.get("project") and "gpu_s" in (y.get("use") or {}) and now > y["t0"]:
                # 已跑段只结一次，后续推演按当前份额从 now 起算，不改用于估时的原开跑时刻。
                past = next(_S.run_parts(_S.run_row(y, y["cards"], now, now)))
                self.sim_uacc.add(y["_fair_key"], *past[1:], now)
                y["_charge_t"] = now
            if "reclaim" not in y:
                rc = _S.job_reclaim_events(y, now, S, vrel_ok=bool(y.get("vrel_ok")), tail_min=y.get("v_tail"), end_t=_rel_t1(y))
                if rc:
                    y["reclaim"] = rc
        if live_out is not None:
            for src, y in zip(self.snap["jobs"], S["jobs"]):
                ly = {k: v for k, v in src.items() if k not in _SIM_EPHEMERAL_KEYS}
                if y.get("reclaim"):
                    ly["reclaim"] = [list(ev) for ev in y["reclaim"]]
                if y.get("_vtail_s"):
                    ly["_vtail_s"] = y["_vtail_s"]
                y["_live_i"] = len(live_out)
                live_out.append(ly)
        _ps_init_live(S["jobs"], now, cache=self.ps_cache)
        if live_out is not None:
            for y in S["jobs"]:
                if y.get("_ps") and y.get("_live_i") is not None:
                    d0_eff = y["_ps"][1] * y["_ps"][2]
                    if _fin(d0_eff) and d0_eff > 0:
                        live_out[y["_live_i"]]["_ps_d0"] = float(d0_eff)
        if _ext_adj:
            for y in S["jobs"]:
                adj = _ext_adj.get((y["key"], y["name"]))
                if not adj or adj[0] is None or adj[0] <= now:
                    continue
                if y.get("t1") is not None:
                    y["t1"] = adj[0]
                elif y.get("est_t1") is not None:
                    y["est_t1"] = adj[0]
                if y.get("t1") is not None and y.get("project") and not y.get("hold"):
                    self.ends[(y["project"], y["name"])] = adj[0]
                if adj[1] is not None and y.get("reclaim"):
                    for ev in y["reclaim"]:
                        if ev[1] == "vram":
                            ev[0] = adj[1]
                            break
                y.pop("_ps", None)
                if len(adj) > 2:
                    y["_ext_clock"] = adj[2]

    def _cur_active_runs(self):
        return [_S.run_row(y, y["cards"], _rel_t1(y), self.t) for y in self.S["jobs"]
                if not y["hold"] and y["project"] and y["cards"] > 0] + self.pruns

    def _is_contended_at(self, cur_t, cur_reqs):
        wp = _S.wait_gpu_projs(cur_reqs)
        if cur_t <= self.now + 1e-6 and self.pwait:
            wp |= self.pwait
        return _S.contended_from(self.pol, self._cur_active_runs(), wp, now=cur_t)

    def _used(self):
        t, pol = self.t, self.pol
        d = 0.5 ** ((t - self.now) / pol["hl"])
        u = {p: v * d for p, v in self.use0.items()}
        for p, v in self.sim_uacc.value(t).items():
            u[p] = u.get(p, 0.0) + v
        live_rows: list = [[y.get("_fair_key", y["project"]), y["cards"], y.get("_charge_t", y["t0"]), _rel_t1(y)]
                     for y in self.S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0]
        if pol.get("fair_scope"):
            live_rows.extend(self.pruns)
        if live_rows:
            for p, v in _S.usage(live_rows, t, pol["hl"], default_min=_C.DEFAULT_CHARGE_MIN).items():
                u[p] = u.get(p, 0.0) + v
        return u

    def _cused(self, cur_contended):
        t, pol = self.t, self.pol
        d = 0.5 ** ((t - self.now) / pol["hl"])
        cu = {p: v * d for p, v in self.cuse0.items()}
        for p, v in self.sim_cacc.value(t).items():
            cu[p] = cu.get(p, 0.0) + v
        fut = [(y.get("_fair_key", y["project"]), y["cards"], max(y["t0"], t), _rel_t1(y), [])
               for y in self.S["jobs"] if cur_contended and not y["hold"] and y["project"] and y["cards"] > 0
               and (_rel_t1(y) is None or _rel_t1(y) > t)]
        fut += [(row[0], row[1], max(row[2], t), row[3], [])
                for row in self.pruns if _S.run_contended(row, cur_contended) and len(row) >= 4
                and row[0] and row[1] > 0 and (row[3] is None or row[3] > t)]
        if fut:
            cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
        return cu

    def _sync_ps_sim(self, y, new_t1, new_vrel_t):
        _ps_apply_t1(y, new_t1, new_vrel_t, self.deps.set_end, ends_at=self.ends_at, live_out=self.live_out)
        self.smemo.clear()
        if self.push_fn is not None:
            for ts_p in (new_t1, new_vrel_t):
                if ts_p is not None and ts_p > self.t:
                    self.push_fn(ts_p)
