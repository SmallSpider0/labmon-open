"""推演：单机事件模拟、阻塞归因与依赖推进。"""
import bisect
import heapq
import math
from . import common as _C
from . import forecast_frontier as _F
from . import crash as _CR
from . import pure as _P
from . import runtime as _RT
from .pure import _fin, _rel_t1
from . import queue as _Q
from . import deps as _DP
from . import sched as _S
from .forecast_base import (
    FLUID_ENABLED, RESERVE_REUSE, _SIM_EPHEMERAL_KEYS, _apply_sim_gates, _cap_sub, _check_budget, _eff_card_cap,
    _init_card_cap, _init_ufull, _near_place, _refresh_parallel, _sticky_release,
)
from .forecast_rate import (
    _cut_bar_retry, _fluid_agg_add, _fluid_agg_flush, _fluid_attach_ps, _fluid_cacc_rows, _fluid_dep_targets,
    _fluid_job_ok, _fluid_probe_host_domains, _fluid_spec_id, _prefer_cards, _ps_apply_t1, _ps_init_live,
    _bind_limits, _run_clock, _ps_job_meta, _ps_launch_hook, _ps_needs_clock, _ps_recalc, dur_on,
)
from .forecast_room import (
    _apply_ext_reg, _norm_ext_reg, sim_snapshot,
)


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
        for x in q.get("jobs") or ():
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


class _DepWindows:
    """一次推演共用一份反向索引。事件到时才解锁，拼卡改期后旧事件失效。"""

    def __init__(self, lanes, now, ends, dead, dset):
        self.t, self.ends, self.dead, self.dset = now, ends, dead, dset
        self.lanes, self.downstream, self.events = {}, {}, []
        self.index = _F.DepBarrierIndex() if _F.FORECAST_FRONTIER else None
        if self.index:
            self.downstream = self.index.downstream
        self.seq = 0
        self.wake = None
        # 本轮待排上游只能由本轮放行写入完成时间，不能沿用上轮的排期。
        for q in lanes:
            jobs = q["jobs"]
            if ends:
                names = jobs.names if isinstance(jobs, _F.LazyLaneView) else (job["name"] for job in jobs)
                for name in names:
                    ends.pop((q["project"], name), None)
            for name in q.get("_priv_nms") or ():
                ends.pop((q["project"], name), None)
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
                self._event(key, self.ends[key])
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

    def _event(self, key, end):
        self.seq += 1
        heapq.heappush(self.events, (end, self.seq, key))

    def set_end(self, key, end):
        self.ends[key] = end
        if key in self.downstream and end is not None:
            self._event(key, end)

    def advance(self, t):
        self.t = t
        while self.events and self.events[0][0] <= t:
            at, _, key = heapq.heappop(self.events)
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


class _SimRunner:
    """单机混合推演状态机（近景精确 DES + 远景流体批聚合，#920）。"""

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

    def _shadow(self, r):
        t = self.t
        c = self.smemo.get((r["key"], r["name"]))
        if RESERVE_REUSE and c is not None and (c[0] is None or (t <= c[0] and all(e is not None and e <= c[0] for e in self.ends_at[c[1]:]))):
            return c[0]
        q = {"key": r["key"], "kind": r["kind"], "project": r["project"], "allowed": r["allowed"], "since": r["since"],
             "jobs": [dict(r, gang=None, lane=None, wpar_lim=None, gpar_empty=False)]}
        o, _ = simulate(t, self.S, [q], self.focus, self.cut, self.now + self.horizon - t, self.pol,
                        ends=self.ends, dead=self.dead, owner_extra=self.owner_extra, keep_owner=self.keep_owner)
        u = o[0]["t0"] if o else None
        self.smemo[(r["key"], r["name"])] = (u, len(self.ends_at))
        return u

    def _sync_ps_sim(self, y, new_t1, new_vrel_t):
        _ps_apply_t1(y, new_t1, new_vrel_t, self.deps.set_end, ends_at=self.ends_at, live_out=self.live_out)
        self.smemo.clear()
        if self.push_fn is not None:
            for ts_p in (new_t1, new_vrel_t):
                if ts_p is not None and ts_p > self.t:
                    self.push_fn(ts_p)

    def _launch(self, r, cs):
        S, t, book = self.S, self.t, self.book
        window = self.deps.lanes[r["lane"]]
        dk = window.dk[r["_i"]]
        d = dur_on(r, S, cs, cache=self.ps_cache)
        e = {"key": r["key"], "lane": r["lane"], "_i": r["_i"], "name": r["name"], "project": r["project"], "t0": t,
             "gpus": [c["uuid"] for c in cs],
             "t1": _DP.dep_end(dk, t, self.ends, self.dead) if r["hold"] and dk else t + d * 60 if d is not None else None,
             "after": [f for f in self.freed][:3] if t > r["since"] else [], **({"gang": r["gang"]} if r.get("gang") else {})}
        yj = _S.apply_charge(r, pol=self.pol, S=S, cs=cs, t=t, end=e["t1"])
        if yj.get("fair_charge") is False:
            yj["cards"] = 0.0
        elif "fair_exempt_projects" in self.pol:
            yj.update(fair_charge=True, pool=self.pol.get("pool"), fair_owner=self.pol["own"].get(r["project"]))
        yj.update(e, **_ps_job_meta(r))
        _bind_limits(yj, r, self.pol)
        rc = _S.job_reclaim_events(yj, t, S, live_ram=self.sim_live_ram, tail_min=r.get("v_tail"), end_t=e["t1"], is_new=True)
        if rc:
            yj["reclaim"] = rc
        yj["_out"], yj["_ea_i"] = e, len(self.ends_at)
        if book is not None:
            bk = dict(yj, **({"vram": dict(yj["vram"])} if yj.get("vram") else {}), **({"reclaim": [list(ev) for ev in rc]} if rc else {}))
            yj["_book"] = bk
            book.append(bk)
        S["jobs"].append(yj)
        self.out.append(e)
        self.ends_at.append(e["t1"])
        window.ready.remove(r["_i"])
        window.version += 1
        _ps_launch_hook(yj, r, cs, S["jobs"], t, e["t1"], None, self.ps_cache, self._sync_ps_sim)
        if book is not None and yj.get("_ps"):
            yj["_book"]["_ps_d0"] = float(yj["_ps"][2])
        adj = self._ext_adj.get((r["key"], r["name"])) if self._ext_adj else None
        if adj and adj[0] is not None and adj[0] > t and not r["hold"]:
            e["t1"] = yj["t1"] = self.ends_at[yj["_ea_i"]] = adj[0]
            if adj[1] is not None and yj.get("reclaim"):
                for ev in yj["reclaim"]:
                    if ev[1] == "vram":
                        ev[0] = adj[1]
                        break
            yj.pop("_ps", None)
            if len(adj) > 2:
                yj["_ext_clock"] = adj[2]
        self.deps.set_end((r["project"], r["name"]), e["t1"])
        _run_clock(S["jobs"], S, t, self._sync_ps_sim)
        if self.push_fn is not None:
            for ts_p in ([e["t1"]] if e["t1"] is not None else []) + [ev[0] for ev in (yj.get("reclaim") or ())]:
                self.push_fn(ts_p)

    def _eff_card_cap(self, S_probe, cur_t):
        return _eff_card_cap(S_probe["jobs"], self.card_cap, self.cap_until, self.cap_init_lanes, cur_t)

    def _check_dyn(self, cand, S_probe):
        rp = S_probe.get("_ext_reg")
        if rp and rp[4] and self.t < rp[0]:
            return None
        xr, _, _ = _apply_sim_gates(cand, S_probe, self.t, card_cap=self.card_cap,
                                    cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes,
                                    check_gpar=True, check_wpar=True)
        return xr

    def _wait_for_cards(self, r, cs, pref):
        """无其他车道争用时，在副本上试放一次。到释放事件仍须重新走 admit。"""
        S, t = self.S, self.t
        if (len(self.queues) != 1 or self.gangs or S["holds"] or S["gholds"] or S.get("cut")
                or r.get("_bar_until") is not None or tuple(c["i"] for c in cs) == pref[1]):
            return False
        at = _sticky_release(S, pref[1], t, min(pref[2], self.now + self.horizon))
        if at is None or any(x["ngpu"] != r["ngpu"] or x["dur"] != r["dur"] for x in self.rest):
            return False
        duration = dur_on(r, S, cs, cache=self.ps_cache)
        if duration is None or at >= t + duration * 60:
            return False
        probe = dict(S, holds={}, gholds={}, jobs=[_S.reclaimed_job(y, at) for y in S["jobs"]
                                                 if (end := _rel_t1(y)) is None or end > at])
        rx, _, _ = _apply_sim_gates(r, probe, at, card_cap=self.card_cap, cap_until=self.cap_until,
                                    cap_init_lanes=self.cap_init_lanes, check_gpar=True, check_wpar=True)
        if rx is None:
            return False
        cards = _S.place(_prefer_cards(rx, pref[1], probe, self.ps_cache), probe, at)[0]
        if not cards or tuple(c["i"] for c in cards) != pref[1]:
            return False
        later = dur_on(r, probe, cards, cache=self.ps_cache)
        return later is not None and later <= duration

    def _place(self, r):
        _check_budget()
        if self.deferred:
            return _S.SKIP
        S, t, lk, reasons = self.S, self.t, r["lane"], self.reasons
        rp = S.get("_ext_reg")
        if rp and rp[4] and t < rp[0]:
            if reasons is not None:
                self.r_wait.add(lk)
            self.stuck_res[lk] = True
            return "借来的主机：对方超出预留，暂不放行", False
        rx, sub_g, why_g = _apply_sim_gates(r, S, t, card_cap=self.card_cap,
                                            cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes,
                                            check_gpar=True, check_wpar=True)
        if rx is None:
            if sub_g == "per_host":
                r.update(code=sub_g, skip_reservation=True)
                _S.release_quota_holds(r, S)
                return why_g, False
            if reasons is not None:
                self.r_wait.add(lk)
                if sub_g:
                    cc = self.r_caps.setdefault(lk, {})
                    cc[sub_g] = cc.get(sub_g, 0) + 1
            return why_g, False
        pref = _near_place(self.prev_place.get((r["project"], r["name"])), r, self.now, t) if self.prev_place else None
        if pref and pref[0] is None:
            rx = _prefer_cards(rx, pref[1], S, self.ps_cache)
        dyn = _S.gpu_dyn_reserve(S, self.rest, t, check=self._check_dyn) if _S.job_ngpu(r) == 0 else 0.0
        cs, why, res = _S.evaluate_candidate(rx, S, t, dyn=dyn)
        cut_u, bar_u = S.get("cut"), r.get("_bar_until")
        if cs is not None and (cut_u or bar_u is not None or _CR.active(S["holds"], t)) and not rx["hold"]:
            cs, _, _, fcode, fwhy, fres = _cut_bar_retry(rx, S, t, cs, cut_u=cut_u, bar_u=bar_u,
                                                         cache=self.ps_cache, clear_ghold=True)
            if cs is None:
                why, res = fwhy, fres
                if fcode:
                    S["code"] = fcode
        r["code"] = S["code"]
        self.gstuck.pop(lk, None)
        if cs is not None:
            if pref and pref[0] is None and self._wait_for_cards(r, cs, pref):
                self.deferred = True
                return _S.SKIP
            if reasons is not None and t > r["since"]:
                self.r_wait.add(lk)
            result = self._launch(r, cs)
            if result is None:
                _CR.take(S["holds"], r, t)
            return result
        if reasons is not None:
            self.r_wait.add(lk)
            if S["code"] == "cut":
                self.r_cut.add(lk)
            else:
                sub = _cap_sub(S["code"])
                if sub:
                    cc = self.r_caps.setdefault(lk, {})
                    cc[sub] = cc.get(sub, 0) + 1
        self.stuck_res[lk] = res
        if S["code"] == "gang_unk":
            self.gstuck[lk] = r
        return why, res

    def _release_done(self, cur_t):
        S = self.S
        self.freed = []
        ch_r, vrel_u = _S.apply_reclaims(S["jobs"], cur_t)
        if ch_r:
            self.smemo.clear()
        if vrel_u:
            for y in S["jobs"]:
                if y.get("vrel") and y["cards"] and y["project"]:
                    self.sim_uacc.add(y.get("_fair_key", y["project"]), y["cards"], y.get("_charge_t", y["t0"]), y["vrel"], cur_t)
                    y["cards"] = 0.0
        dirty = set(vrel_u)
        while True:
            _check_budget()
            done = [y for y in S["jobs"] if _rel_t1(y) is not None and _rel_t1(y) <= cur_t]
            if done:
                _refresh_parallel(S, S["jobs"], cur_t)
                for y in done:
                    lane = self.deps.lanes.get(y.get("lane") or y["key"])
                    if lane and lane.frontier:
                        lane.frontier.running_generation += 1
                    rt1 = _rel_t1(y)
                    if not y["hold"] and y["project"] and y["cards"] > 0 and rt1 is not None and rt1 > y["t0"]:
                        self.sim_uacc.add(y.get("_fair_key", y["project"]), y["cards"], y.get("_charge_t", y["t0"]), rt1, cur_t)
                S["jobs"] = [y for y in S["jobs"] if not (_rel_t1(y) is not None and _rel_t1(y) <= cur_t)]
                self.freed.extend([y["project"], y["name"]] for y in done if not y["hold"])
                dirty |= {u for y in done if not y["hold"] for u in y["gpus"]}
            if not dirty:
                break
            d_now, dirty = dirty, set()
            _ps_recalc(S["jobs"], cur_t, d_now, cache=self.ps_cache, on_update=self._sync_ps_sim)
            _run_clock(S["jobs"], S, cur_t, self._sync_ps_sim)

    def _advance_clock(self, cur_t):
        self.t = cur_t
        if self.first_tick:
            self.first_tick = False
        else:
            if self.cuse0 is not None and cur_t > self.prev_t:
                pt = self.prev_t
                for y in self.S["jobs"]:
                    if not self.prev_contended or y["hold"] or not y["project"] or y["cards"] <= 0:
                        continue
                    rt1 = _rel_t1(y)
                    e = cur_t if rt1 is None else min(cur_t, rt1)
                    if e > pt:
                        self.sim_cacc.add(y.get("_fair_key", y["project"]), y["cards"], pt, e, cur_t)
                for row in self.pruns:
                    p, n, a, b = row[:4]
                    if not _S.run_contended(row, self.prev_contended) or not p or n <= 0:
                        continue
                    s0 = max(pt, a)
                    e = cur_t if b is None else min(cur_t, b)
                    if e > s0:
                        self.sim_cacc.add(p, n, s0, e, cur_t)
            self._release_done(cur_t)
            self.prev_t = cur_t
        if self.S.get("renew_resume") and cur_t >= self.S["renew_resume"]:
            self.cut = self.S["cut"] = None
            del self.S["renew_resume"]
            self.smemo.clear()
        reg_c = self.S.get("_ext_reg")
        if reg_c and cur_t >= reg_c[0]:
            _apply_ext_reg(self.S, reg_c)
            self.smemo.clear()

    def _collect_reqs(self, push):
        t, S = self.t, self.S
        self.deps.advance(t)
        busy, reqs = {}, []
        for y in S["jobs"]:
            busy[y.get("lane") or y["key"]] = busy.get(y.get("lane") or y["key"], 0) + 1
        for q in self.queues:
            k = q["key"]
            if self.resume and t < self.resume[k]:
                continue
            par_q = q.get("par") or 1
            gu = q.get("gpar_until")
            gactive = gu is None or t < gu
            eff_wpar = q.get("wpar") if gactive else None
            eff_gpar = q.get("gpar") if gactive else None
            eff_gpar_empty = bool(gactive and q.get("gpar_empty"))
            eff_allowed = q["allowed"]
            window = self.deps.lanes[k]
            has_live = bool(window.ready or window.pending)
            if gu is not None and t < gu and (q.get("wpar") or q.get("gpar") or q.get("gpar_empty")) and has_live:
                push(gu)
            xb = sum(1 for e in q.get("ext") or () if e is None or e > t)
            if has_live:
                for e in q.get("ext") or ():
                    if e is not None and e > t:
                        push(e)
            win_par = par_q if (eff_gpar_empty and eff_wpar is not None) else (eff_wpar or par_q)
            limited = _P.job_policy(self.pol, q).get("max_job_min") or self.pol.get("job_limit_error")
            cap = win_par - busy.get(k, 0) - xb
            active = (y.get("name") for y in S["jobs"] if (y.get("lane") or y["key"]) == k)
            if window.frontier:
                win = window.frontier.pick(window, par_q, cap, None, self.pol if limited else None, active)
            else:
                blocked = _RT.forecast_block(self.pol, q, active) if limited else None
                win, _ = _Q.pick_window_indices(window.ready, q["jobs"], q["project"], par_q, cap, blocked=blocked)
            if win:
                self.blocked.pop(k, None)
            base_rs = self.base_rs_map[k]
            for i in win:
                r_job = q["jobs"][i]
                rs = self.row_since[k].get(i)
                if rs is None:
                    if base_rs is not None:
                        rs = base_rs.pop(r_job["name"], t)
                    else:
                        rs = q["since"] if not self.init_done else t
                    self.row_since[k][i] = rs
                r = dict(r_job, shared=q.get("shared"), key=_Q.run_key(q, r_job["name"]), lane=k, _i=i, kind=q["kind"], project=q["project"],
                         since=rs, allowed=eff_allowed, per_host=q.get("per_host"), par=q.get("par") or 1, par_lvl=q.get("par_lvl") or 0, gpar=eff_gpar,
                         wpar_lim=eff_wpar if (eff_gpar_empty and eff_wpar is not None) else None,
                         gpar_empty=bool(eff_gpar_empty and eff_wpar is not None),
                         **({"cap_new": True} if q.get("cap_new") else {}))
                r["charge"] = _S.charge_hours(r["cards"], r["dur"])
                dk = window.dk[i]
                d = self.deps.ready_at(window, i, rs)
                if dk and d is None:
                    self.blocked.setdefault(k, r)
                elif d is not None and d > t:
                    if d > self.now + self.horizon:
                        self.blocked.setdefault(k, r)
                    push(d)
                else:
                    if d is not None:
                        self.row_since[k][i] = r["since"] = max(rs, d)
                    reqs.append(r)
        self.deps.schedule(push)
        self.init_done = True
        return reqs

    def _tick(self, cur_t, push):
        self.push_fn = push
        self.deferred = False
        self._advance_clock(cur_t)
        S, t = self.S, self.t
        while True:
            _check_budget()
            reqs = self._collect_reqs(push)
            if S["holds"]:
                for k in S["holds"].keys() - {r["key"] for r in reqs if not r.get("no_hold")}:
                    h = S["holds"][k]
                    if not h.get("crash") or h["until"] <= t:
                        del S["holds"][k]
            if self.cuse0 is not None:
                cur_contended = self._is_contended_at(t, reqs)
                rej = _S.admit(reqs, self.focus, self.pol, self._used(), t, self._place, self._shadow,
                               before=lambda r, rest: setattr(self, "rest", rest),
                               cuse=self._cused(cur_contended), contended=cur_contended, holds=S["holds"], forecast=True)
            else:
                rej = _S.admit(reqs, self.focus, self.pol, self._used(), t, self._place, self._shadow,
                               before=lambda r, rest: setattr(self, "rest", rest), holds=S["holds"], forecast=True)
            self.last.update({r["lane"]: why for r, why, _ in rej})
            if rej and S["par_t"]:
                for lane in {r["lane"] for r, _, _ in rej if r["ngpu"]}:
                    if lane in S["par_t"]:
                        push(S["par_t"][lane] + _C.PAR_STEP_S)
            if self.reasons is not None and rej:
                cont_r = cur_contended if self.cuse0 is not None else self._is_contended_at(t, reqs)
                if cont_r:
                    for r, _, pos in rej:
                        if (pos or {}).get("n", 1) > 1 or (pos or {}).get("behind"):
                            self.r_fair[r["lane"]] = self.r_fair.get(r["lane"], 0) + 1
            S["gholds"] = {k: h for k, h in S["gholds"].items() if h["seen"] >= t}
            for _gk, g in sorted(self.gangs.items()):
                loc = sorted(g["local"])
                hs = [S["gholds"].get(k) for k, _ in loc]
                if not loc or any(h is None or h["name"] != n for h, (_, n) in zip(hs, loc)):
                    continue
                if g["at"] <= t:
                    for h in hs:
                        del S["gholds"][h["key"]]
                        self._launch(h["x"], h["cards"])
                else:
                    push(g["at"])
            if not any(w.ready or w.pending for w in self.deps.lanes.values()) and not _ps_needs_clock(S["jobs"], t):
                return False
            if self.cap_until:
                for cu in self.cap_until.values():
                    if cu > t:
                        push(cu)
            if not any(_rel_t1(y) is not None and _rel_t1(y) <= t for y in S["jobs"]):
                if self.cuse0 is not None:
                    self.prev_contended = self._is_contended_at(t, [r for r, _, _ in rej])
                tj = None if self.deferred else self._try_fluid_sim(rej, push)
                return tj if tj is not None else True
            self._release_done(t)

    def _fluid_collect_sim(self, rej_list):
        t, S, pol = self.t, self.S, self.pol
        if (not FLUID_ENABLED or t - self.now < _C.FLUID_NEAR_S or len(self.out) < _C.FLUID_NEAR_EV
                or self.gangs or S.get("holds") or S.get("gholds") or self._ext_adj):
            return None
        t_mile = self.deps.fluid_limit(min(float(self.now + self.horizon), S.get("renew_resume", float("inf"))))
        if t_mile <= t:
            return None
        if any(y.get("hold") or _rel_t1(y) is None or y.get("_uf_init") or "_cc_init" in y for y in S["jobs"]):
            return None
        rp = S.get("_ext_reg")
        if rp and rp[4] and t < rp[0]:
            return None
        if rp and rp[0] > t:
            t_mile = min(t_mile, float(rp[0]))
        for cu in (self.cap_until or {}).values():
            if _fin(cu) and cu > t:
                t_mile = min(t_mile, float(cu))
        for y in S["jobs"]:
            for ev in y.get("reclaim") or ():
                if ev[0] > t:
                    t_mile = min(t_mile, float(ev[0]))
        for row in self.pruns:
            if len(row) >= 4 and row[3] is not None and row[3] > t:
                t_mile = min(t_mile, float(row[3]))
        bar_reqs = [r for r, _, _ in rej_list if not r.get("hold") and self.stuck_res.get(r["lane"], False) and t - r["since"] >= pol["cap"]]
        fl_rem, fl_spec = {}, {}
        for q in self.queues:
            k = q["key"]
            rem = self.deps.lanes[k].ready
            if not rem or k in self.blocked or k in self.gstuck:
                continue
            if self.resume and t < self.resume[k]:
                t_mile = min(t_mile, self.resume[k])
                continue
            gu = q.get("gpar_until")
            gactive = gu is None or t < gu
            if gu is not None and t < gu and (q.get("wpar") or q.get("gpar") or q.get("gpar_empty")):
                t_mile = min(t_mile, float(gu))
            if gactive and q.get("gpar_empty"):
                return None
            par_q = q.get("par") or 1
            eff_par = min(par_q, (q.get("wpar") if gactive and q.get("wpar") else par_q),
                          (q.get("gpar") if gactive and q.get("gpar") else par_q))
            xb = 0
            for e_ext in q.get("ext") or ():
                if e_ext is None:
                    xb += 1
                elif e_ext > t:
                    xb += 1
                    t_mile = min(t_mile, float(e_ext))
            eff_par -= xb
            if eff_par <= 0:
                continue
            r0 = q["jobs"][rem[0]]
            if _P.job_block(pol, r0, q["project"], q):
                return None
            window = self.deps.lanes[k]
            if window.dk[rem[0]]:
                d0 = self.deps.ready_at(window, rem[0], self.row_since[k].get(rem[0], q["since"]))
                if d0 is not None and d0 > t:
                    t_mile = min(t_mile, d0)
                continue
            if not _fluid_job_ok(r0, q["project"], self.dep_targets, self.sim_live_ram):
                if self.stuck_res.get(k, True):
                    return None
                continue
            keep_min = max(2, min(_C.FLUID_TAIL_ROWS, eff_par))
            if len(rem) <= keep_min:
                if self.stuck_res.get(k, True):
                    return None
                continue
            seg = self.fl_seg.get(k)
            i0 = rem[0]
            if seg is not None and seg[3] <= i0 and (seg[2] is None or i0 < seg[2]):
                sp = seg[0]
                cnt = len(rem) if seg[2] is None else bisect.bisect_left(rem, seg[2])
            else:
                sp = _fluid_spec_id(r0, q.get("allowed"), (par_q > 1) or bool(q.get("cap_new")), cache=self.ps_cache, sig_memo=self.fl_sig_memo)
                cnt, stop_i = 1, None
                while cnt < len(rem):
                    _check_budget()
                    rx = q["jobs"][rem[cnt]]
                    if (not _fluid_job_ok(rx, q["project"], self.dep_targets, self.sim_live_ram)
                            or _fluid_spec_id(rx, q.get("allowed"), (par_q > 1) or bool(q.get("cap_new")), cache=self.ps_cache, sig_memo=self.fl_sig_memo) != sp):
                        stop_i = rem[cnt]
                        break
                    cnt += 1
                self.fl_seg[k] = (sp, r0, stop_i, i0)
            keep_n = min(cnt, max(2, min(_C.FLUID_TAIL_ROWS, eff_par)))
            if cnt <= keep_n:
                if self.stuck_res.get(k, True):
                    return None
                continue
            fl_rem[k] = rem[:cnt - keep_n]
            fl_spec[k] = (sp, r0, q, eff_par)
        if not fl_rem or sum(len(v) for v in fl_rem.values()) < _C.FLUID_MIN_ROWS:
            return None
        if bar_reqs:
            fl_sps = {v[0] for v in fl_spec.values()}
            if len(fl_sps) > 1 or any(r["lane"] not in fl_rem or r.get("excl") in ("gpu", "host") or (r.get("ngpu") or 0) > 1 for r in bar_reqs):
                return None
        for y in S["jobs"]:
            lk_y = y.get("lane") or y["key"]
            if lk_y not in fl_rem and _rel_t1(y) is not None and _rel_t1(y) > t:
                t_mile = min(t_mile, float(_rel_t1(y)))
        if t_mile <= t + 60.0:
            return None
        return t_mile, fl_rem, fl_spec

    def _fluid_commit_sim(self, t_jump, fl_cont, dom_res, fl_rem, fl_spec, q_by_k, dom_info, push):
        S, t, book = self.S, self.t, self.book
        if self.cuse0 is not None and fl_cont:
            for y in S["jobs"]:
                if not y["hold"] and y["project"] and y["cards"] > 0:
                    rt1 = _rel_t1(y)
                    e_c = t_jump if rt1 is None else min(t_jump, rt1)
                    if e_c > t:
                        self.sim_cacc.add(y.get("_fair_key", y["project"]), y["cards"], t, e_c, t_jump)
            _fluid_cacc_rows(self.sim_cacc, self.pruns, t, t_jump)
        keep_jobs = []
        for y in S["jobs"]:
            rt1 = _rel_t1(y)
            if rt1 is not None and rt1 <= t_jump:
                if not y["hold"] and y["project"] and y["cards"] > 0 and rt1 > y["t0"]:
                    self.sim_uacc.add(y.get("_fair_key", y["project"]), y["cards"], y.get("_charge_t", y["t0"]), rt1, t_jump)
            else:
                keep_jobs.append(y)
        S["jobs"] = keep_jobs
        pos_l, proj_agg, emitted_all = {k: 0 for k in fl_rem}, {}, set()
        for done_it, bound_it, em in dom_res:
            emitted_all.update(em)
            for lid, t0_j, t1_j, cs in done_it:
                idx_j = fl_rem[lid][pos_l[lid]]
                pos_l[lid] += 1
                q = q_by_k[lid]
                r = q["jobs"][idx_j]
                rk = _Q.run_key(q, r["name"])
                e = {"key": rk, "lane": lid, "_i": idx_j, "name": r["name"], "project": q["project"],
                     "t0": t0_j, "gpus": [c["uuid"] for c in cs], "t1": t1_j, "after": []}
                self.out.append(e)
                self.ends[(q["project"], r["name"])] = t1_j
                self.deps.lanes[lid].ready.remove(idx_j)
                self.deps.lanes[lid].version += 1
                pr_l = dom_info[fl_spec[lid][0]][2]
                if book is not None:
                    book.append(dict(e, **_S.acct_job(dict(r, key=rk, lane=lid, project=q["project"], cards=pr_l["cards"]), cs, t0_j, t1_j, S["cpu_cap"], _S.snap_ngpus(S))))
                if q["project"] and pr_l["cards"] > 0 and t1_j > t0_j:
                    _fluid_agg_add(proj_agg, q["project"], pr_l["cards"] * (t1_j - t0_j), t0_j, t1_j)
                if self.reasons is not None and t0_j > q["since"]:
                    self.r_wait.add(lid)
            for lid, t0_j, t1_j, cs in bound_it:
                idx_j = fl_rem[lid][pos_l[lid]]
                pos_l[lid] += 1
                q = q_by_k[lid]
                r = q["jobs"][idx_j]
                rk = _Q.run_key(q, r["name"])
                pr_l = dom_info[fl_spec[lid][0]][2]
                e = {"key": rk, "lane": lid, "_i": idx_j, "name": r["name"], "project": q["project"],
                     "t0": t0_j, "gpus": [c["uuid"] for c in cs], "t1": t1_j, "after": []}
                yj = dict(e, **_S.acct_job(dict(r, key=rk, lane=lid, project=q["project"], cards=pr_l["cards"]), cs, t0_j, t1_j, S["cpu_cap"], _S.snap_ngpus(S)),
                          **({"cap_new": True} if q.get("cap_new") else {}),
                          **_ps_job_meta(r))
                yj["_out"], yj["_ea_i"] = e, len(self.ends_at)
                _fluid_attach_ps(yj, r, t0_j, t1_j, t_jump, cache=self.ps_cache)
                if book is not None:
                    bk = dict(yj, **({"vram": dict(yj["vram"])} if yj.get("vram") else {}))
                    if yj.get("_ps"):
                        bk["_ps_d0"] = float(yj["_ps"][2])
                    yj["_book"] = bk
                    book.append(bk)
                S["jobs"].append(yj)
                self.out.append(e)
                self.ends_at.append(t1_j)
                self.ends[(q["project"], r["name"])] = t1_j
                self.deps.lanes[lid].ready.remove(idx_j)
                self.deps.lanes[lid].version += 1
                push(t1_j)
                if self.cuse0 is not None and fl_cont and q["project"] and pr_l["cards"] > 0 and t_jump > max(t, t0_j):
                    self.sim_cacc.add(q["project"], pr_l["cards"], max(t, t0_j), t_jump, t_jump)
                if self.reasons is not None and t0_j > q["since"]:
                    self.r_wait.add(lid)
        _fluid_agg_flush(proj_agg, self.sim_uacc, self.sim_cacc if self.cuse0 is not None else None, t, t_jump, fl_cont)
        if self.reasons is not None and fl_cont and len(fl_spec) > 1:
            for lid in emitted_all:
                self.r_fair[lid] = self.r_fair.get(lid, 0) + 1
        self.smemo.clear()
        self.prev_t = t_jump
        if self.cuse0 is not None:
            self.prev_contended = fl_cont
        return t_jump

    def _try_fluid_sim(self, rej_list, push):
        if self.pol.get("max_job_min") or any(c.get("max_job_min") for c in self.pol.get("claim") or ()):
            return None
        if self.pol.get("fair_scope") or self.pol.get("fair_exempt_projects"):
            return None
        if any(q.get("per_host") for q in self.queues):
            return None
        got = self._fluid_collect_sim(rej_list)
        if got is None:
            return None
        t_mile, fl_rem, fl_spec = got
        t, S, pol = self.t, self.S, self.pol
        rp_f = S.get("_ext_reg")
        persist = [y for y in S["jobs"] if _rel_t1(y) is None or _rel_t1(y) > t_mile]
        fail_key = (tuple(sorted((k, v[0], v[3]) for k, v in fl_spec.items())),
                    bool(rp_f and rp_f[4] and t < rp_f[0]),
                    tuple(sorted((self.cap_until or {}).items())), len(persist))
        if self.fl_fail is not None and self.fl_fail[0] == fail_key and t < self.fl_fail[1]:
            return None
        retiring = [y for y in S["jobs"] if _rel_t1(y) is not None and t < _rel_t1(y) <= t_mile]
        spec_reqs, fl_par_map = {}, {}
        for k, (sp, r0, q, eff_par) in fl_spec.items():
            n_pers_k = sum(1 for y in persist if (y.get("lane") or y["key"]) == k)
            fl_par_k = eff_par - n_pers_k
            if fl_par_k <= 0:
                continue
            fl_par_map[k] = fl_par_k
            if sp not in spec_reqs:
                sx = dict(r0, key=_Q.run_key(q, r0["name"]), lane=k, project=q["project"],
                          allowed=q.get("allowed"), par=q.get("par") or 1, par_lvl=q.get("par_lvl") or 0,
                          **({"cap_new": True} if q.get("cap_new") else {}))
                spec_reqs[sp] = [sx, r0, fl_par_k]
            else:
                spec_reqs[sp][2] += fl_par_k
        if not spec_reqs:
            return None
        dom_info = _fluid_probe_host_domains("_", S, persist, retiring, {sp: tuple(v) for sp, v in spec_reqs.items()}, t,
                                             card_cap=self.card_cap, cap_until=self.cap_until,
                                             cap_init_lanes=self.cap_init_lanes, ps_cache=self.ps_cache)
        if dom_info is None:
            self.fl_fail = (fail_key, t_mile)
            return None
        if not dom_info:
            return None
        self.fl_fail = None
        own_projs = set(pol.get("owner_projects") or ())
        fl_lanes, host_t0, dom_slots, dom_meta, dom_cut_s, ret_by_lane = [], {}, {}, {}, {}, {}
        max_cut_s = 0.0
        for k, fl_par_k in fl_par_map.items():
            sp, r0, q, _ep = fl_spec[k]
            if sp not in dom_info:
                continue
            vh, dom, pr, sl_r, ht0 = dom_info[sp]
            host_t0[vh] = ht0
            dom_slots.setdefault(vh, {})[sp] = sl_r
            dom_meta.setdefault(vh, {})[k] = (sp, pr["dur_eff"])
            dom_cut_s.setdefault(vh, {})[k] = pr["cut_s"]
            ret_by_lane[k] = [(vh, float(_rel_t1(y))) for y in retiring if (y.get("lane") or y["key"]) == k]
            if pr["cut_s"] > max_cut_s:
                max_cut_s = pr["cut_s"]
            fl_lanes.append({"id": k, "project": q["project"], "owner_prio": bool(q["project"] in own_projs),
                             "focus": bool(q["project"] in self.focus), "par": fl_par_k, "avail": len(fl_rem[k]),
                             "domain": dom, "hosts": {vh: (pr["n"], pr["dur_eff"], pr["cards"])},
                             "since": self.row_since[k].get(fl_rem[k][0], q["since"])})
        if not fl_lanes:
            return None
        cut_u = S.get("cut")
        cut_h = float(cut_u[0]) if (cut_u and cut_u[0] is not None) else None
        if cut_h is not None and cut_h > t:
            t_cm = cut_h - 2.0 * max_cut_s
            t_mile = min(t_mile, t_cm if t_cm > t + 60.0 else cut_h)
        cur_u = self._used()
        fl_cont = _S.contended_from(pol, self._cur_active_runs() + [(L["project"], 1.0) for L in fl_lanes if L["project"]], (), now=t)
        cur_cu = self._cused(fl_cont) if self.cuse0 is not None else None
        plan = _P.fluid_plan(fl_lanes, host_t0, t, t_mile, pol, cur_u, cur_cu)
        if not plan:
            return None
        t_jump = plan["t_jump"]
        init_pq_by_vh = {}
        for lid, pm_l in plan["permits"].items():
            for vh_a, rts_a in _P.fluid_assign_init_pq(pm_l, fl_par_map[lid], ret_by_lane.get(lid) or ()).items():
                init_pq_by_vh.setdefault(vh_a, {})[lid] = rts_a
        dom_res, tot_em = [], 0
        for vh in sorted(host_t0):
            cnt_h = {lid: ch[vh] for lid, ch in plan["counts"].items() if vh in ch and ch[vh] > 0}
            if not cnt_h:
                continue
            pm_h = {lid: pm[vh] for lid, pm in plan["permits"].items() if vh in pm}
            di, bi, _sk, em = _P.fluid_emit_host(t_jump, dom_slots[vh], dom_meta[vh], cnt_h, pm_h,
                                                 cut_h=cut_h, cut_s_map=dom_cut_s[vh], init_pq=init_pq_by_vh.get(vh), check_budget=_check_budget)
            if em:
                dom_res.append((di, bi, em))
                tot_em += sum(em.values())
        if tot_em < 1:
            return None
        return self._fluid_commit_sim(t_jump, fl_cont, dom_res, fl_rem, fl_spec, {q["key"]: q for q in self.queues}, dom_info, push)

    def _initial_events(self):
        S, now, horizon = self.S, self.now, self.horizon
        ev0 = [_rel_t1(y) for y in S["jobs"] if _rel_t1(y) is not None]
        ev0.extend(h["until"] for h in _CR.active(S["holds"], now).values())
        ev0.extend(self.resume.values())
        ev0.extend(t + _C.PAR_STEP_S for t in S["par_t"].values())
        ev0.append(S.get("renew_resume"))
        ev0 += [ev[0] for y in S["jobs"] for ev in (y.get("reclaim") or ()) if now < ev[0] < now + horizon]
        if S.get("_ext_reg") and now < S["_ext_reg"][0] < now + horizon:
            ev0.append(S["_ext_reg"][0])
        if self.pruns:
            ev0 += [row[3] for row in self.pruns if len(row) >= 4 and row[3] is not None and now < row[3] < now + horizon]
        return ev0

    def _build_result(self, hit_end):
        never = {y.get("lane") or y["key"]: y for y in self.S["jobs"] if _rel_t1(y) is None}
        unknown = "、".join(y["name"] for y in never.values() if not y["hold"])
        stuck = {}
        waiting = self.deps.sync_waits(self.syncing)
        for q in self.queues:
            k = q["key"]
            window = self.deps.lanes[k]
            bi = window.blocked()
            if not window.ready and bi is None:
                continue
            y, b, g = never.get(k), self.blocked.get(k), self.gstuck.get(k)
            if bi is not None:
                b = dict(q["jobs"][bi], project=q["project"])
            if (not y and not g and not q.get("ext") and self.resume.get(k, self.now) <= self.now + self.horizon
                    and self.deps.sync_only(q, waiting, self.now + self.horizon)):
                continue
            fallback = ("等 %s 腾出资源，它不知道要跑多久" % unknown if unknown and self.stuck_res.get(k)
                        else "推演到 %d 天后还没轮到" % (self.horizon / 86400) if hit_end
                        else "一直排不上，" + (self.last.get(k) or "原因不明"))
            stuck[k] = _stuck_reason(k, y, b, g, self.on_dep, b["project"] if b else q["project"], _DP.dep_keys(b) if b else (),
                                     ends=self.ends, dead=self.dead, dead_deps=self.dset, horizon_end=self.now + self.horizon,
                                     ext_unk=(None in (q.get("ext") or ()) and len(window.ready) == len(q["jobs"])), fallback=fallback)
        if self.reasons is not None:
            end_by = {}
            for e in self.out:
                if e.get("t1") is not None:
                    lk = e["lane"]
                    if e["t1"] > end_by.get(lk, 0):
                        end_by[lk] = e["t1"]
            for q in self.queues:
                k = q["key"]
                rs = []
                waited = k in self.r_wait or k in stuck
                if self.init_ext_n > 0 and waited:
                    rs.append({"k": "ext_busy", "n": self.init_ext_n})
                if self.init_unk_n > 0 and (waited or any((y.get("lane") or y["key"]) == k and y.get("est_end") for y in self.snap.get("jobs") or ())):
                    rs.append({"k": "unknown_run", "n": self.init_unk_n})
                if self.cut and not self.S.get("renew_resume") and self.cut[0] and (k in self.r_cut or end_by.get(k, 0) > self.cut[0]):
                    rs.append({"k": "host_cut", "n": 1, "at": int(round(self.cut[0]))})
                if self.r_fair.get(k):
                    rs.append({"k": "fair_share", "n": self.r_fair[k]})
                if self.r_caps.get(k) and waited:
                    sub, cnt = max(self.r_caps[k].items(), key=lambda kv: (kv[1], kv[0]))
                    rs.append({"k": "static_cap", "sub": sub, "n": cnt})
                cleaned = _P.clean_eta_reasons(rs)
                if cleaned:
                    self.reasons[k] = cleaned
        return self.out, stuck

    def run(self):
        hit_end = _P.event_clock(self.now, self._tick, self._initial_events(), self.now + self.horizon)
        return self._build_result(hit_end)


def simulate(now, snap, queues, focus, cut=None, horizon=None, pol=None, use=None, ends=None, dead=(), on_dep=None, gangs=None, first=None, card_cap=None, owner_extra=None, book=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None, card_cap_until=None, reasons=None, live_out=None, _ext_adj=None, ext_reg=None, keep_owner=False, prev_place=None, syncing=()):
    """单机离散事件推演：按 admit / place 规则从 now 推进至排完或 now+horizon（含 PS 拼卡动态加减速、UTIL_FULL 吃满门控、外部占用统计回归与稳态资源回收事件，详述见 docs/scheduler.md）。
    返回 (排上列表, 排不上原因字典)。"""
    return _SimRunner(now, snap, queues, focus, cut=cut, horizon=horizon, pol=pol, use=use, ends=ends, dead=dead,
                      on_dep=on_dep, gangs=gangs, first=first, card_cap=card_cap, owner_extra=owner_extra, book=book,
                      cuse=cuse, peer_runs=peer_runs, peer_wait=peer_wait, dead_deps=dead_deps,
                      live_ram=live_ram, card_cap_until=card_cap_until, reasons=reasons, live_out=live_out,
                      _ext_adj=_ext_adj, ext_reg=ext_reg, keep_owner=keep_owner, prev_place=prev_place, syncing=syncing).run()
