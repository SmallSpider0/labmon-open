"""推演：依赖窗口与阻塞归因。"""
import bisect
import math
from . import frontier as _F
from . import res_index as _R
from .. import deps as _DP, pure as _P, queue as _Q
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
