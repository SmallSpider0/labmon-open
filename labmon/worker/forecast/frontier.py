"""推演清单的冻结行、依赖屏障和策略窗口。所有可变索引只属于一遍求解。"""
import bisect
import heapq
import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .. import deps as _DP
from .. import pure as _P
from .. import queue as _Q
from .. import runtime as _RT
from .base import _check_budget


FORECAST_FRONTIER = os.getenv("LABMON_FORECAST_FRONTIER", "1").strip().lower() not in ("0", "false", "off")
PAGE = 256


class SpecInterner:
    """同一遍的所有清单共用编号，沿用原规格键的等价关系。"""

    def __init__(self, key):
        self.key, self.ids, self.templates = key, {}, {}

    def intern(self, row):
        return self.ids.setdefault(self.key(row), len(self.ids))

    def lane(self, jobs):
        return _SpecIds(self, jobs)


class _SpecIds(dict):
    def __init__(self, table, jobs):
        self.table, self.jobs = table, jobs

    def __missing__(self, i):
        if isinstance(self.jobs, LazyLaneView):
            row = self.jobs.templates[i]
            cache = self.table.templates
            if id(row) not in cache:
                cache[id(row)] = self.table.intern(row)
            self[i] = value = cache[id(row)]
            return value
        self[i] = value = self.table.intern(self.jobs[i])
        return value


@dataclass(frozen=True, eq=False)
class LazyLaneView(Sequence):
    """冻结时分离行名和只读模板。只合并除名称外完全相同的行。"""

    names: tuple
    templates: tuple
    representatives: tuple
    dependent: tuple

    @classmethod
    def capture(cls, jobs, freeze, memo):
        names, templates, representatives, dependent = [], [], [], []
        buckets = {}
        for i, job in enumerate(jobs):
            if not i % 1024:
                _check_budget()
            name = job["name"]
            # 短键只定位可能相同的模板。逐字段相等且曲线同一才复用，碰撞只影响命中率。
            key = (id(job.get("durk")), job.get("dur"), job.get("vram"), job.get("cpus"),
                   job.get("admit_min"), job.get("excl"), job.get("known_short"))
            bucket = buckets.get(key)
            if bucket is None:
                bucket = buckets[key] = []
            for previous, template in bucket:
                previous["name"] = name
                if previous == job:
                    break
            else:
                template = freeze(job, memo)
                # 限制碰撞时的比较次数，独立依赖长链也只线性遍历。
                if len(bucket) < 4:
                    bucket.append((job.copy(), template))
                representatives.append(template)
            names.append(name)
            templates.append(template)
            if job.get("deps") or job.get("deps_any"):
                dependent.append(i)
        return cls(tuple(names), tuple(templates), tuple(representatives), tuple(dependent))

    def __len__(self):
        return len(self.names)

    def __getitem__(self, i) -> Any:
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        template = self.templates[i]
        if template["name"] == self.names[i]:
            return template
        return type(template)(template, name=self.names[i])

    def __eq__(self, other):
        return isinstance(other, Sequence) and len(self) == len(other) and all(x == y for x, y in zip(self, other))


def representatives(jobs):
    return jobs.representatives if isinstance(jobs, LazyLaneView) else jobs


def dependency_rows(jobs):
    if isinstance(jobs, LazyLaneView):
        return (jobs[i] for i in jobs.dependent)
    return (x for x in jobs if x.get("deps") or x.get("deps_any"))


def dependency_lanes(lanes):
    """流体护栏只需显式依赖，私有块的旁表仍随清单传递。"""
    return (dict(q, jobs=dependency_rows(q["jobs"])) for q in lanes) if FORECAST_FRONTIER else lanes


class _Barrier:
    def __init__(self, keys):
        self.keys = keys
        self.remaining = self.met = 0
        self.children = {}


class DepBarrierIndex:
    """每个上游只订阅一次相同的 AND 屏障。边保留 afterany 位，展示沿用各行原序。"""

    def __init__(self):
        self.groups = {}
        self.downstream = {}

    def wait(self, deps, lane, i, keys):
        signature = frozenset(keys)
        gate = self.groups.get(signature)
        if gate is None:
            gate = self.groups[signature] = _Barrier(keys)
            gate.met, gate.remaining = deps.subscribe(keys, gate, shared=True)
        elif keys == gate.keys:
            lane.dk[i] = gate.keys
        if not gate.remaining:
            lane.met[i] = gate.met
            return False
        gate.children.setdefault(lane.q["key"], []).append(i)
        lane.pending[i] = gate
        return True

    def finish(self, deps, key, at):
        self.groups.clear()
        for gate, edge in self.downstream.pop(key, ()):
            if _DP.dep_end((edge,), 0, deps.ends, deps.dead) is None:
                continue
            gate.remaining -= 1
            if gate.remaining:
                continue
            for lane_key, indices in gate.children.items():
                lane = deps.lanes[lane_key]
                for i in indices:
                    del lane.pending[i]
                    lane.met[i] = at
                if len(indices) == 1:
                    bisect.insort(lane.ready, indices[0])
                else:
                    lane.ready[:] = heapq.merge(lane.ready, indices)
                lane.version += 1
                lane.dep_generation += 1
            gate.children.clear()

    def syncing(self, lanes, key, counts):
        for gate, _ in self.downstream.get(key, ()):
            counts[gate] = counts.get(gate, 0) + 1
            if counts[gate] == gate.remaining:
                for lane_key, indices in gate.children.items():
                    for i in indices:
                        yield lanes[lane_key], i


class _RunRow(list):
    """拼卡改期通过原有 _run_ref 原位回写。"""

    def __init__(self, row, dirty):
        super().__init__(row)
        self.dirty = dirty

    def __setitem__(self, index, value):
        if self[index] != value:
            self.dirty[0] = True
        super().__setitem__(index, value)


class RunningRows(list):
    def __init__(self, rows):
        self.dirty = [True]
        self.generation = 0
        self.active = ()
        self.expiry = float("inf")
        for row in rows:
            self.append(row)

    def append(self, row):
        self.dirty[0] = True
        super().append(_RunRow(row, self.dirty))

    def at(self, t):
        if self.dirty[0] or t >= self.expiry:
            active = tuple((x[1], x[3]) for x in self if x[2] is None or x[2] > t)
            self.expiry = min((x[2] for x in self if x[2] is not None and x[2] > t), default=float("inf"))
            self.dirty[0] = False
            if active != self.active:
                self.generation += 1
                self.active = active
        return self.active


def has_bans(pol, q):
    """只判断模板能否代表整组，单行准入仍由 job_block 裁定。"""
    return _P.job_policy(pol, q).get("trial_bans", {}).get(q["project"])


class FrontierPager:
    """页间延续同一个试跑占用集，等价于按原序一次扫描整个就绪集合。"""

    def __init__(self, jobs):
        self.jobs = jobs
        self.pages = 0
        self.tail = None
        self.excluded = {}

    def _family(self, i):
        jobs = self.jobs
        if isinstance(jobs, LazyLaneView):
            template = jobs.templates[i]
            job = dict(name=jobs.names[i], hold=template.get("hold"), _bn=template.get("_bn"))
            return _RT.canary_key(job, True, template.get("known_short"))
        job = jobs[i]
        return _RT.canary_key(job, True, job.get("known_short"))

    def _busy_tail(self, i, blocked):
        # 静态摘要覆盖原始后缀（含尚未就绪的行），占用必须用本次执行策略重新核实。
        if blocked(self.jobs[i], reserve=False) != _P.CANARY_WAIT:
            return False
        n = len(self.jobs)
        if self.tail is None or self.tail[0] != n:
            start, family = n - 1, self._family(n - 1)
            while family and start > i and self._family(start - 1) == family:
                if not start % 1024:
                    _check_budget()
                start -= 1
            self.tail = n, start, family
        _, start, family = self.tail
        return family and i >= start

    def _all_blocked(self, pol, q):
        jobs = self.jobs
        if not isinstance(jobs, LazyLaneView) or len(jobs.representatives) > PAGE or has_bans(pol, q):
            return False
        # job_block 还通过名称识别占位。只有所有模板均被拒且没有占位名才可外推。
        return (all(_P.job_block(pol, x, q["project"], q) for x in jobs.representatives)
                and not any(map(_P.is_hold, jobs.names)))

    def pick(self, window, par, cap, blocked, policy, pol):
        ready, q = window.ready, window.q
        project = q["project"]
        if par <= 1 or not blocked or cap <= 0:
            return _Q.pick_window_indices(ready, self.jobs, project, par, cap)[0]
        win = []
        # 只记整页都被静态策略拒绝的前缀。新解锁行可能插在前缀中，必须重新验证。
        generation, boundary = self.excluded.get(policy, (None, 0))
        first = bisect.bisect_left(ready, boundary) if generation == window.dep_generation else 0
        for offset in range(first, len(ready), PAGE):
            _check_budget()
            self.pages += 1
            page = ready[offset:offset + PAGE]
            win.extend(_Q.pick_window_indices(page, self.jobs, project, par, cap - len(win), blocked=blocked)[0])
            end = offset + len(page)
            if not win and offset == first and all(_P.job_block(pol, self.jobs[i], project, q) for i in page):
                if not offset and end < len(ready) and self._all_blocked(pol, q):
                    self.excluded[policy] = window.dep_generation, len(self.jobs)
                    break
                self.excluded[policy] = window.dep_generation, page[-1] + 1
                first = end
            if len(win) >= cap or end == len(ready) or self._busy_tail(ready[end], blocked):
                break
        return win


class LaneFrontier:
    """按执行策略各留最近一窗。公平分档、主机配额与准入在合并窗口之后重算。"""

    def __init__(self, lane):
        self.pager = FrontierPager(lane["jobs"])
        self.windows = {}
        self.rules = {}
        self.running_generation = 0
        self.candidates = {}
        self.selected = None

    def pick(self, window, par, cap, policy, pol, active, pool=None):
        stamp = (window.version, window.dep_generation, self.running_generation, par, cap)
        cached = self.windows.get(policy)
        if cached and cached[0] == stamp:
            return cached[1]
        q = window.q
        # 单机窗口无分池键，私有块解压时行名可能是占位名。
        memo = self.rules.setdefault(policy, {}) if policy is not None and not q.get("_priv") else None
        blocked = _RT.forecast_block(pol, q, active, pool, memo=memo) if pol is not None else None
        win = self.pager.pick(window, par, cap, blocked, policy, pol)
        if policy is not None and par <= 1 and blocked:
            win = [i for i in win if not blocked(q["jobs"][i])]
        self.windows[policy] = stamp, win
        return win


def policy_groups(runner, state):
    ps = [(h, runner.H[h].S["pol"]) for h in state["hosts"]]
    sig = tuple((h, p.get("max_job_min"), p.get("job_limit_revision")) for h, p in ps)
    cached = state.get("_pg")
    if cached and cached[0] == sig:
        return cached[1]
    lane, groups = state["L"], {}
    for h, pol in ps:
        rule = _P.job_policy(pol, lane)
        key = ((lane.get("host_pools") or {}).get(h) or runner._host_policy(h).get("pool"), lane.get("shared"), rule.get("max_job_min"),
               _P.limit_exempt(rule, lane["project"]), rule.get("job_limit_error"))
        groups.setdefault(key, []).append(h)
    state["_pg"] = sig, groups
    return groups


def _pool_active(q, rows, pool, hosts):
    fr = q.get("run_pools") or {}
    return (name for name, host in rows if _Q.in_claim_pool(pool, fr.get(name), not host or host in hosts))


def trial_cap(runner, state, h, x, width):
    if runner.has_limits and not x.get("known_short"):
        for k, hs in policy_groups(runner, state).items():
            if h in hs and _P.active_limit(k[2]) and not k[3]:
                if width is None:
                    return 1
                q = state["L"]
                act = _pool_active(q, ((y[1], y[3]) for y in state["run"]), k[0], hs)
                return 0 if _RT.forecast_block(runner.H[h].S["pol"], q, act, k[0])(x) else min(width, 1)
    return width


def pool_choices(runner, window, par, cap, groups, active_rows):
    choices, q = {}, window.q
    for policy, hosts in groups.items():
        pol = runner.H[hosts[0]].S["pol"]
        active = _pool_active(q, active_rows, policy[0], hosts)
        if window.frontier:
            key = policy, tuple(hosts), pol.get("job_limit_revision"), pol.get("job_limit_error")
            win = window.frontier.pick(window, par, cap, key, pol, active, policy[0])
        else:
            blocked = _RT.forecast_block(pol, q, active, policy[0])
            win, _ = _Q.pick_window_indices(window.ready, q["jobs"], q["project"], par, cap, blocked=blocked)
            if par <= 1:
                win = [i for i in win if not blocked(q["jobs"][i])]
        for i in win:
            choices.setdefault(i, []).extend(hosts)
    return sorted(choices), choices
