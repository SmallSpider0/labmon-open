"""联合堆停在完整事件。远景只消费本遍剩余窗口，不回写逐行结果。"""
import json
import math
import time as _time
from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import replace

from ... import plan_view as _PV, pure as _P, sched as _S
from ..base import _NearTimeout, _check_budget, _dyn_wpar_allowed, _priv_lanes
from ..fluid import _fluid_probe_host
from ..frontier import LazyLaneView, has_bans, trial_cap
from ..keys import _active_queues
from ..rate import _dep_time, _ps_recalc, _ps_sync, _timeout_at, _wall_end
from .exact import IndexedDES


class HybridFluid(IndexedDES):
    name = "hybrid_fluid"
    capabilities = IndexedDES.capabilities.union(("aggregate",))

    def solve(self, ir, budget, *, prev_state=None):
        marks = budget.marks
        summary = {}
        shared = ir.source.queues[1]
        # 按清单规模而非机器速度选档。小队列照常跑到自然收尾或预算边界。
        if sum(len(q["jobs"]) for k, q in shared.items() if ir.source.queues[2][k]["fc"]) > 384:
            budget = _near_budget(budget)

        def collect(runner):
            marks.pop("near_limit", None)
            start = _time.monotonic()
            try:
                summary.update(_Tail(runner, ir.source).solve() or {})
            finally:
                marks["tail_s"] = _time.monotonic() - start

        marks["tail"] = collect
        try:
            result = super().solve(ir, budget, prev_state=prev_state)
        except _NearTimeout:
            # 半个事件不能发布，也不能让它改写远景的占用和依赖。用原输入重建空前缀。
            marks.pop("near_limit")
            marks["tail_only"] = True
            result = super().solve(ir, budget, prev_state=prev_state)
        finally:
            marks.pop("next_cache", None)
            marks.pop("tail_only", None)
            marks.pop("near_limit", None)
            marks.pop("tail")
        _attach_summary(result.publication, summary)
        return result


def _attach_summary(data, summary):
    meta = data["plan_meta"]
    if summary and meta["stale_reason"] == "partial":
        data["plan"]["aggregate"] = summary
        complete = all(v["eta"] is not None for v in summary["projects"].values())
        meta["aggregate_complete"] = complete
        meta["precision"].update(far="bulk", far_complete=complete)
        meta["plan_version"] = _PV.digest([meta["plan_version"], summary])


def _near_budget(budget):
    """用完一半软预算后在完整事件交接，六成强制退出。另为远景留出半轮与 1.5 秒中的较小值。"""
    soft, hard = budget.soft_s, budget.hard_s
    limit = .6 * soft if soft >= 0 else math.inf
    if hard >= 0:
        limit = min(limit, max(hard / 2, hard - 1.5))
    budget.marks["near_limit"] = limit
    target = budget.near_s or max(300, budget.marks.get("prev_horizon", 0))
    return replace(budget, near_s=target, soft_s=min(limit, .5 * soft if soft >= 0 else limit))


def _banned(s, runner):
    return any(has_bans(runner.H[h].S["pol"], s["L"]) for h in s["hosts"])


def _foldable(s, runner):
    q = s["L"]
    jobs = q["jobs"]
    if not isinstance(jobs, LazyLaneView) or q.get("moves") or runner.resume:
        return False
    # 串行清单不能跳过受禁队首。
    if (q.get("par") or 1) <= 1 and (len(jobs.representatives) > 1 or jobs.dependent or runner.dep_targets
                                    or _banned(s, runner)):
        return False
    return all(not (x.get("hold") or x.get("gang") or x.get("timeout_min") or x.get("v_tail")) for x in jobs.representatives)


def _hosts(s, runner, x):
    q = s["L"]
    return tuple(h for h in s["hosts"] if h not in (x.get("miss_hosts") or ())
                 and not _P.job_block(runner.H[h].S["pol"], x, q["project"], q))


def _fold(s, runner):
    """只合并原序相邻的同质行。依赖和整机屏障单独结算。"""
    q, left = s["L"], s["left"]
    jobs, batches, cache = q["jobs"], {}, {}
    owners = q.get("wait_pools") or {}
    last = None
    for i in left:
        if not i % 1024:
            _check_budget()
        x, name = jobs.templates[i], jobs.names[i]
        # 模板已含脚本签名，限时池还按真实基础名封禁和占用试跑名额。
        spec = (id(x), runner.has_limits and not x.get("known_short") and _P.base_name(name))
        if spec not in cache:
            cache[spec] = _hosts(s, runner, jobs[i])
        hosts = cache[spec]
        if not hosts:
            continue
        groups = batches.setdefault(hosts, [])
        key = None if x["excl"] == "host" or (q["project"], name) in s["separate"] or s["dk"][i] else (spec, owners.get(name))
        if key and key == last and groups[-1][0] + groups[-1][1] == i:
            groups[-1][1] += 1
        else:
            groups.append([i, 1])
        last = key
    left.clear()
    for hosts, groups in batches.items():
        s["batch"].setdefault(hosts, [])[:0] = reversed(groups)


def _head(s, h=None):
    """各机只看本机能接的最早一段。跨池取走段首后重新找，不能沿用上台的候选。"""
    groups, q = s["batch"], s["L"]
    i = n = 0
    eligible = None
    for hosts, batches in groups.items():
        if (h is None or h in hosts) and (eligible is None or batches[-1][0] < i):
            eligible = hosts
            i, n = batches[-1]
    if eligible:
        x = q["jobs"][i]
        return dict(s=s, lkey=q["key"], project=q["project"], name=x["name"], i=i,
                    eligible=eligible, r=x, since=q["since"], ngpu=x["ngpu"], excl=x["excl"], n=n, group=eligible)


class _Tail:
    """消费联合堆的依赖索引和分池账本。每个同质批次只保存一波占用。"""
    step = 21600

    def __init__(self, runner, source):
        self.queues = source.queues
        local = self.queues[0]
        self.r = runner
        self.end = runner.now + runner.horizon
        self.start = runner.following
        self.visible = runner.now + runner.marks["horizon_covered_s"]
        self.marks = runner.marks
        self.marks.update(tail_ticks=0, tail_probes=0)
        runner.marks = None
        self.overlap = {}
        self.protected = {h: max((x["until"] for x in v.reserved.values()), default=0)
                          for h, v in runner.H.items()}
        self.until = dict.fromkeys(runner.H, 0)
        self._bookings(runner)
        self.pending, self.changes = 0, {}
        self.quotas = any(s["L"].get("per_host") for s in runner.st)
        self.misses, self.slots = set(), {}
        self.cache, self.busy = {}, {h: [] for h in runner.H}
        self.bins, self.projects = Counter(), {}
        self.fast, self.slow = [], []
        self._projects(runner)
        # 封禁会分出不同的可执行主机组，同档主机按逐行窗口的顺序取段首。
        self.hosts = list(runner.H.items())
        if any(_banned(s, runner) for s in self.fast):
            self.hosts.sort()
        included = {q["key"] for q in _priv_lanes(local)}
        for q in local:
            if q["key"] not in included and q["jobs"]:
                self._pending(q["project"], len(q["jobs"]))

    def _bookings(self, runner):
        # 近景已经停止改期。只认原对象，回收后的临时副本不能跨事件复用。
        self.bookings = {h: starts for h, v in runner.H.items() if (starts := v.future(runner.now)) or v.waiters}
        self.fixed = {id(y) for v in runner.H.values() for y in v.own + v.jobs if not y.get("reclaim")}
        separate = runner.dep_targets | {key for v in runner.H.values() for key in v.waiters}
        for s in runner.st:
            s["separate"] = separate

    def _pending(self, p, n):
        row = self.projects.setdefault(p, dict(total=0, overflow=0, eta=0))
        row["total"] += n
        row["overflow"] += n

    def _near(self, job, n=1):
        p, end = job["project"], job["t1"]
        self._finish(p, end, n)
        if job["t0"] > self.visible and end is not None and end <= self.end:
            self.bins[p, "", max(0, math.ceil((end - self.r.now) / self.step) - 1)] += n

    def _projects(self, runner):
        for s in runner.st:
            (self.fast if _foldable(s, runner) else self.slow).append(s)
            s["batch"] = {}
            lane = s["L"]
            n = len(lane["jobs"])
            if lane.get("_priv"):
                packed = runner.views[lane["hosts"][0]]["priv"][lane["_priv_pi"]]
                n = sum(x[0] for x in packed["j"])
            self._pending(lane["project"], n)
        for v in runner.H.values():
            for job in v.own:
                if job.get("project") in self.projects:
                    self._finish(job["project"], job.get("t1"), 0)
        for job in runner.out:
            self._near(job)
        for rows in runner.private.values():
            for key, job in rows.items():
                self._near(job, key[3] if key[0] == "z" else 1)

    def _finish(self, p, end, n=1):
        row = self.projects[p]
        if end is None or end > self.end:
            row["eta"] = None
            return
        if row["eta"] is not None:
            row["eta"] = max(row["eta"], round(end))
        row["overflow"] -= n

    def solve(self):
        r = self.r
        events = [x[2] for s in r.st for x in s["run"]]
        events.extend(self.protected.values())
        events.extend(e[0] for e in r.deps.events)
        events.extend(at for _, times in r.resume for at in times.values())
        for h, v in r.H.items():
            self.changes[h] = set(v._times()).union(self.bookings.get(h, ()))
            events.extend(self.changes[h])
        _P.event_clock(self.start, self.tick, events, self.end)
        if self.pending:
            for jobs in self.busy.values():
                for y in jobs:
                    if "waves" in y:
                        self._settle(y, self.end)
        return self._summary()

    def _joint(self):
        info = self.queues[4]
        joint = {}
        for q in _active_queues(self.queues):
            if not q.get("joint"):
                continue
            jobs = q["jobs"]
            names = jobs.names if isinstance(jobs, LazyLaneView) else (x["name"] for x in jobs)
            gen = q.get("generation") or info[q["key"]].get("generation") or 0
            row = [gen, _PV.digest(sorted(names))]
            ctl = q.get("ctl")
            if ctl:
                row.append(_P.control_stamp(ctl))
                self.projects[q["project"]].setdefault("joint_counts", {})[q["joint"]] = len(jobs)
            joint[q["joint"]] = row
        return joint

    def _summary(self):
        for row in self.projects.values():
            if row["overflow"]:
                row["eta"] = None
        data: dict = dict(schema=1, step_s=self.step, projects=self.projects,
                    buckets=[[*k, n] for k, n in sorted(self.bins.items())],
                    overflow=sum(row["overflow"] for row in self.projects.values()))
        joint = self._joint()
        if joint:
            data["joint"] = joint
        if len(json.dumps(data).encode()) > 192 * 1024:
            totals = Counter()
            for (_, _, i), n in self.bins.items():
                totals[i] += n
            data.update(buckets=[[i, n] for i, n in sorted(totals.items())], scope="component")
            if len(json.dumps(data).encode()) > 192 * 1024:
                return
        return data

    def _heads(self, t, push):
        r = self.r
        rows = r._collect_cands(t, push, self.slow)
        for s in self.fast:
            q, left = s["L"], s["left"]
            if left:
                _fold(s, r)
            if len(s["run"]) >= (q.get("par") or 1) or s.get("until", 0) > t:
                continue
            if s["batch"]:
                c = _head(s)
                assert c is not None
                if len(s["batch"]) > 1:
                    c["eligible"] = s["hosts"]
                c["eligible"] = r._quota_hosts(s, t, c["eligible"])
                if c["eligible"]:
                    rows.append(c)
        return rows

    def _advance(self, t):
        r = self.r
        for book in r.books.values():
            if book in self.overlap:
                for p, n, a, b in book.active_sim:
                    book.sim_cacc.add(p, n * self.overlap[book], max(r.prev_t, a), min(t, b or t), t)
            book.advance(r.prev_t, t, book.prev_contended)
        r.prev_t = t
        r._restore_capacity(t)
        for s in r.st:
            s["run"][:] = [x for x in s["run"] if x[2] is None or x[2] > t]
        for s, times in r.resume:
            s["hosts"] = [h for h, at in times.items() if at <= t]
            s["scopes"] = dict.fromkeys(r.by_host[h] for h in s["hosts"])

    def _overlap(self, book, t):
        # 仅同一清单占用池内所有卡时，按换批首尾两个交界均摊竞争时间。
        active = []
        for h, jobs in self.busy.items():
            if self.r.by_host[h] is not book:
                continue
            running = [x for x in jobs if x["t1"] > t]
            if len({g for x in running for g in x["gpus"]}) < len(self.r.H[h].S["cards"]):
                return 1
            active.extend(running)
        return 2 / (1 + len(active)) if len({x["lane"] for x in active}) == 1 else 1

    def _charge(self, groups, t):
        self.overlap.clear()
        for b, rows in groups.items():
            b.prev_contended = b._is_contended_at(t, rows)
            if b.prev_contended or not self.fast or b.sim_cacc is None or "external_contended" in b.pol:
                continue
            demand = [x["project"] for x in rows if x["ngpu"] and x.get("n")
                      and not (x["s"]["L"].get("wait_pools") or {}).get(x["name"])]
            if _S.contended_from(b.pol, b._cur_active_runs(t), demand, now=t, charged_runs=True):
                self.overlap[b] = self._overlap(b, t)

    def tick(self, t, push):
        _check_budget()
        r = self.r
        self.marks["tail_ticks"] += 1
        self.misses.clear()
        self._advance(t)
        for h, v in self.hosts:
            if self.busy[h] and self.until[h] <= t:
                self._release(h, v, t)
        cands = self._heads(t, push)
        groups = r._partition(cands)
        shares = self._shares(t, groups, cands)
        if len(cands) == 1 and cands[0].get("n", 0) > 1:
            self._split(cands[0], t, shares)
        for h, v in self.hosts:
            if self.until[h] > t:
                continue
            b = r.by_host[h]
            rows = self._rows(groups[b], h, t)
            if rows:
                self._fill(h, v, b, rows, shares[b], t, push)
        self._schedule(t, push)
        self._charge(groups, t)
        return bool(self.pending) or any(s["batch"] or r._hl(s) for s in r.st)

    def _schedule(self, t, push):
        # 同一主机只登记下一次释放。改期后在该事件重新取最早终点。
        for h, jobs in self.busy.items():
            if self.until[h] <= t and jobs:
                push(min(y["t1"] for y in jobs))
                if self.slow:
                    for y in jobs:
                        for ev in y.get("reclaim", ()):
                            push(ev[0])

    def _shares(self, t, groups, cands):
        # 同项目内只比入窗顺序。仍逐事件记账，跨机分摊和多项目竞争时才展开份额。
        if (len(cands) == 1 and cands[0].get("n", 0) > 1) or len({c["project"] for c in cands}) > 1:
            return self.r._shares(t, groups)
        return dict.fromkeys(groups, ({}, None, False))

    @staticmethod
    def _rows(group, h, t):
        rows = []
        for c in group:
            s = c["s"]
            if s.get("until", 0) > t or h not in (c["eligible"] or s["hosts"]):
                continue
            if "group" not in c:
                if c.get("n", 1):
                    rows.append(c)
                continue
            groups = s["batch"]
            if len(groups) == 1 and c["group"] in groups and groups[c["group"]][-1][0] == c["i"]:
                rows.append(c.copy())
                continue
            current = _head(s, h)
            if current:
                if "split" in c and c["i"] <= current["i"] < c["i"] + c["n"]:
                    current["split"] = c["split"]
                rows.append(current)
        return rows

    def _split(self, c, t, shares):
        """最后一个批次按各机空闲槽位和速率分摊，避免第一台独吞尾批。"""
        hosts = [h for h in c["group"] if h in c["eligible"]]
        if len(hosts) < 2:
            return
        r, s = self.r, c["s"]
        free = (s["L"].get("par") or 1) - len(s["run"])
        rates = {}
        for h in hosts:
            v = r.H[h]
            active = self._active(h, v, t)
            if active is None:
                continue
            probe = self._probe(h, v, c, active, min(c["n"], free), t)
            if probe:
                rates[h] = probe["n"], probe["dur_eff"], probe["cards"]
        if len(rates) > 1:
            lane = dict(id=0, project=c["project"], par=free, hosts=rates, avail=c["n"])
            plan = _P.fluid_plan([lane], {}, t, self.end, r.local.pol, *shares[r.local][:2], min_jobs=1)
            if plan:
                c["split"] = plan["counts"][0]

    def _width(self, x, s, h, v, active, width, t):
        q = s["L"]
        width = min(width, (q.get("par") or 1) - len(s["run"]))
        if q.get("per_host"):
            width = min(width, q["per_host"] - sum(y[3] == h for y in s["run"]))
        if x.get("gpar") and x["ngpu"]:
            width = min(width, x["gpar"] - len(s["run"]))
        if x.get("wpar_lim") is not None:
            allowed, ok = _dyn_wpar_allowed(x, dict(v._base_snap(t), jobs=active), len(s["run"]))
            if not ok:
                return 0
            x["allowed"] = allowed
        return trial_cap(self.r, s, h, x, width)

    @staticmethod
    def _blocked(v, c, active):
        if c["excl"] == "host":
            return True
        if not c["ngpu"]:
            return False
        if c["excl"] == "gpu":
            return len({u for y in active for u in y["gpus"]}) == len(v.S["cards"])
        return sum(len(y["gpus"]) for y in active if y["excl"] == "gpu") == len(v.S["cards"])

    def _probe(self, h, v, c, active, width, t):
        r, s = self.r, c["s"]
        if active and not c["r"].get("share_gpu") and self._blocked(v, c, active):
            return
        x = c["r"]
        if h in self.bookings:
            return self._window(h, v, c, v.spec_for(r._cand_job(s, x, t), r.ps_cache), active, width, t)
        if s["L"].get("_priv") or x.get("wpar_lim") is not None or not self._stable(v, active, x, t):
            x = r._cand_job(s, x, t)
            width = self._width(x, s, h, v, active, width, t)
            if width > 0:
                return self._transient(v, c, x, active, width, t)
            return
        width = self._width(x, s, h, v, active, width, t)
        if width < 1:
            return
        return self._cached(h, v, c, active, width, t)

    def _cached(self, h, v, c, active, width, t):
        x, s = c["r"], c["s"]
        # 卡位和清单决定占用，不能因行名或放行顺序不同而重复试放。
        slots = tuple(sorted(y["_slot"] if "_slot" in y else id(y) for y in active))
        same = sum(y.get("lane") == c["lkey"] for y in active)
        key = (h, c["lkey"], s["sk"][c["i"]], id(x.get("durk")), slots, same)
        caps = self.cache.setdefault(key, {})
        if width not in caps:
            # 未用尽并发额度说明已碰到物理上限，增大额度无需重复测量。
            if 0 in caps and (not caps[0] or caps[0]["n"] <= width):
                return caps[0]
            probe = self._measure(v, c, self.r._cand_job(s, x, t), active, width, t)
            if not probe or probe["n"] < width:
                caps[0] = probe
            caps[width] = probe
        return caps[width]

    def _window(self, h, v, c, x, active, width, t):
        # 段首和目标机决定可见预约。只在扩大的区间新覆盖预约时重试，绝不缩短已查边界。
        starts = self.bookings[h]
        end = t + (x.get("dur") or 0) * 60
        while True:
            rows = v.at(t, end, x, readonly=True)["jobs"] + active
            cap = self._width(x, c["s"], h, v, rows, width, t)
            if cap < 1:
                return
            probe = self._measure(v, c, x, rows, cap, t)
            if not probe:
                return
            last = t + max(slot[1] for slot in probe["slots"])
            if last <= end or bisect_left(starts, end) == bisect_left(starts, last):
                i = bisect_right(starts, t)
                if i < len(starts):
                    # 最慢槽位也必须在下一个未核对的预约前收尾。
                    waves = max(1, int((starts[i] - t) / (last - t)))
                    probe["boundary"] = t + waves * probe["dur_eff"]
                return probe
            end = last

    def _transient(self, v, c, x, active, width, t):
        # 同一轮补位只追加占用。清单、规格和并发槽位相同的失败只测一次。
        s = c["s"]
        key = (id(v), id(s), s["sk"][c["i"]], id(x.get("durk")), width, len(active), t)
        if key not in self.misses:
            probe = self._measure(v, c, x, active, width, t)
            if not probe:
                self.misses.add(key)
            return probe

    def _measure(self, v, c, x, active, width, t):
        r, s = self.r, c["s"]
        if x["hold"] or any(x.get(k) for k in ("joint_error", "miss")) or not (x.get("dur") or 0) > 0:
            return
        self.marks["tail_probes"] += 1
        snap = v._base_snap(t)
        snap.setdefault("_demands", {})
        probe = _fluid_probe_host(snap, active, v.spec_for(x, r.ps_cache), t, width, indexed=not x["excl"],
                                  model=v.model, card_cap=v.card_cap, cap_until=v.cap_until,
                                  cap_init_lanes=v.cap_init_lanes, ps_cache=r.ps_cache, hw_vram=v.hw_vram)
        if probe:
            # 有墙钟上限的行不折批，按单行释放时刻推进，超时不解锁成功依赖。
            if x.get("timeout_min"):
                probe["dur_eff"], probe["timeout_risk"], _ = _wall_end(probe["dur_eff"], _timeout_at(x, 0))
            for y in probe["placed"]:
                # 在跑槽位只按物理占用和车道区分，时长不改变后续试放。
                slot = (id(s) if v.card_cap or self.quotas else None, tuple(y["vram"].items()), tuple(y["gpus"]), y["ram"], y["cpu"], y["excl"],
                        y["tag"], y.get("scratch"), y.get("util"), y.get("cap_new"))
                y["_slot"] = self.slots.setdefault(slot, len(self.slots))
        return probe

    def _stable(self, v, active, x, t):
        # 限时基线到期前仍逐次测量。其余卡级基线只由初始在跑行与当前槽位决定。
        return ((not v.cap_until or max(v.cap_until.values()) <= t) and not v.ext_reg and not v.S["cut"] and not x.get("gpar_empty")
                and all("_slot" in y or id(y) in self.fixed for y in active))

    def _active(self, h, v, t):
        if v.ext_paused(t) or self.until[h] > t or self.protected[h] > t or any(x["until"] > t for x in v.repairs.values()):
            return
        return self.busy[h][:] if h in self.bookings else v._jobs_at(t, None, ()) + self.busy[h]

    def _fill(self, h, v, book, rows, share, t, push):
        active = self._active(h, v, t)
        if active is None:
            return
        first = None
        for c, _ in _S.candidate_order(rows, self.r.focus, book.pol, *share[:2], forecast=True):
            if any(y["excl"] == "host" for y in active):
                break
            before = len(active)
            self._launch(h, v, book, c, active, share, t)
            if c["excl"] == "host" and active:
                break
            if not first and len(active) > before and c.get("n") == 1:
                first = c
        if first and h not in self.bookings and self._local(first, v, active):
            self._sweep(h, v, book, first, active, share, t)
            push(self.until[h])

    def _local(self, c, v, active):
        s = c["s"]
        group = s["batch"][c["group"]]
        return (len(group) > 1 and group[-2][1] == 1 and not self.slow and not s["L"].get("per_host")
                and (len(s["batch"]) == 1 or c["r"].get("known_short"))
                and not v.card_cap and not v.ext_reg and not v.S["cut"] and all("_slot" in y for y in active))

    def _sweep(self, h, v, book, c, active, share, t):
        """同轮已试过其他清单，短散行在本机按释放事件逐行补位，遇到屏障或换批即交还全局时钟。"""
        s, stop = c["s"], t + 7200
        # 清单满窗时，下一次释放也可能给其他清单补位，交回联合堆。
        par = s["L"].get("par") or 1
        while active and c["n"] == 1 and c["excl"] != "host" and len(s["run"]) < par:
            t = min(y["t1"] for y in active)
            if t >= stop:
                break
            active[:] = self._release(h, v, t)
            s["run"][:] = [y for y in s["run"] if y[2] is None or y[2] > t]
            self.until[h] = s["until"] = t
            self._launch(h, v, book, c, active, share, t)
        if c["excl"] == "host":
            self._drain(h, v, active)

    def _drain(self, h, v, active):
        # 整机屏障前无需补位，但仍按释放顺序给同卡余量提速。
        while len(active) > 1 and any(y.get("_ps") and (y["_ps"][3] != 1 or y.get("durk") or y.get("_ps_cr")) for y in active):
            self.until[h] = min(y["t1"] for y in active)
            active = self._release(h, v, self.until[h])
        if active:
            self.until[h] = max(y["t1"] for y in active)

    def _launch(self, h, v, book, c, active, share, t):
        while True:
            n = c.get("n", 1)
            n = min(n, c.get("split", {}).get(h, n))
            probe = self._probe(h, v, c, active, n, t)
            if not probe:
                return
            placed = self._emit(h, book, c, probe, t, n, share)
            if not placed:
                return
            self._join(h, v, active, placed, t)
            if c.setdefault("n", 0) or placed[0]["excl"] == "host" or "split" in c or not c["s"]["batch"]:
                return
            head = _head(c["s"], h)
            if not head:
                return
            c.update(head)

    def _join(self, h, v, active, placed, t):
        active.extend(placed)
        busy = self.busy[h]
        if self.pending and not placed[0]["excl"] and placed[0]["gpus"] and (busy or h in self.bookings):
            dirty = {u for y in placed for u in y["gpus"]}
            if h in self.bookings:
                self._retime(v, active, active, t, dirty)
            else:
                self._retime(v, busy, active, t, dirty)
        busy.extend(placed)

    def _emit(self, h, book, c, probe, t, n, share):
        r, s = self.r, c["s"]
        width, dur = probe["n"], probe["dur_eff"]
        cut = r.H[h].S.get("cut")
        # 同一项目连续占用最多四十分钟后重新比较份额，单波耗时更长时至少推进一波。
        n = min(n, trial_cap(r, s, h, c["r"], None) or width * max(1, int(2400 / dur)))
        count, end = n // width * width, t + dur * (n // width)
        stop = min(self.end, probe.get("boundary", self.end))
        if cut or end > stop:
            stop = min(stop, end)
            slots = [(t, dur, None)] * width
            _, _, stats, _ = _P.fluid_emit_host(stop, {0: slots}, {0: (0, dur)}, {0: count}, {0: width},
                                                cut_h=cut and cut[0], cut_s_map={0: probe["cut_s"]},
                                                skip_done_lanes=(0,), no_cross_t=stop)
            if not stats:
                return
            count, _, _, end = stats[0]
        self._consume(c, count)
        return self._occupy(h, book, c, probe, t, count, end)

    def _occupy(self, h, book, c, probe, t, count, end):
        p, s = c["project"], c["s"]
        pool = book.pol.get("pool") or ""
        placed = [dict(x, name=c["name"], t0=t, t1=end) for x in probe["placed"]]
        width = len(placed)
        for y in placed:
            s["run"].append([p, c["name"], end, h, False])
            y["_run_ref"] = s["run"][-1]
        first = placed[0]
        if first["excl"] or not first["gpus"] or not (first.get("util") or first.get("durk")):
            book.add_sim(first, p, probe["cards"] * width, t, end)
            self._finish(p, end, count)
            self._bucket(p, pool, t, probe["dur_eff"], count, width)
        else:
            # 可拼卡槽位的工作量以波为单位。只登记占用，后续同卡变速不必撤回摘要。
            for y, (_, dur, base, factor) in zip(placed, probe["slots"]):
                waves = count // width
                y.update(_ps=[t, waves, base, factor], waves=waves, pool=pool, dur=dur)
                self.pending += 1
                if c["r"].get("timeout_min"):
                    y.update(timeout_at=_timeout_at(c["r"], t), timeout_risk=probe["timeout_risk"])
                else:
                    y["t1"] = y["_run_ref"][2] = t + waves * dur
                book.add_sim(y, p, probe["cards"], t, y["t1"])
        if c["r"].get("v_tail"):
            first["reclaim"] = _S.job_reclaim_events(first, t, self.r.H[h].S, tail_min=c["r"]["v_tail"],
                                                     end_t=first["t1"], is_new=True)
            first.pop("_slot", None)
        if (p, c["name"]) in self.r.dep_targets:
            self.r.deps.set_end((p, c["name"]), _dep_time(dict(first, timeout_risk=probe.get("timeout_risk"))))
        return placed

    def _settle(self, y, t):
        # 从旧终点倒推完整波次，半波剩余工作仍由 _ps_recalc 按旧倍率扣减。
        end, dur, n = y["t1"], y["dur"], y["waves"]
        remaining = max(0, math.ceil((end - t - 1e-6) / dur))
        if remaining < n:
            self._finish(y["project"], end - remaining * dur, n - remaining)
            self._bucket(y["project"], y["pool"], end - n * dur, dur, n - remaining, 1)
            y["waves"] = remaining

    def _retime(self, v, jobs, active, t, dirty):
        def update(y, end, vt):
            self._settle(y, t)
            y["dur"] = y["_ps"][2] * y["_ps"][3]
            if "timeout_at" in y:
                end, y["timeout_risk"], _ = _wall_end(end, y["timeout_at"])
            y["t1"] = end
            _ps_sync(y, end, self.r.deps.set_end, (y["project"], y["name"]) in self.r.dep_targets)

        # 只有远景副本可改期，近景行只参与倍率计算。
        affected = [y for y in jobs if "waves" in y and not dirty.isdisjoint(y["gpus"])]
        if affected and v.waiters:
            for y in affected:
                peers = v._jobs_at(t, t + 1e-6, v.skip(y)) + jobs
                _ps_recalc([y], t, dirty, v.model, self.r.ps_cache, on_update=update, peers=peers)
        elif affected:
            if jobs is active:
                active = v._jobs_at(t, t + 1e-6, ()) + jobs
            _ps_recalc(affected, t, dirty, v.model, self.r.ps_cache, on_update=update, peers=active)

    def _release(self, h, v, t):
        jobs, dirty = [], set()
        for y in self.busy[h]:
            if y["t1"] > t:
                jobs.append(y)
            else:
                dirty.update(y["gpus"])
                if "waves" in y:
                    self._settle(y, t)
                    self.pending -= 1
        self.busy[h] = jobs
        if self.slow:
            dirty.update(_S.apply_reclaims(jobs, t)[1])
        if not jobs or not self.pending:
            return jobs
        if t in self.changes[h]:
            dirty.update(u for y in jobs for u in y["gpus"])
        if dirty:
            self._retime(v, jobs, jobs, t, dirty)
        return jobs

    def _consume(self, c, count):
        s = c["s"]
        if "n" in c:
            c["n"] -= count
            group = s["batch"][c["group"]]
            group[-1][0] += count
            group[-1][1] -= count
            if not c["n"]:
                group.pop()
            if not group:
                del s["batch"][c["group"]]
        elif c["i"] == s["left"][0]:
            self.r._bl_skip_n(s, count)
        else:
            s["left"].remove(c["i"])
            s["window"].version += 1

    def _bucket(self, p, pool, start, dur, count, width):
        # 只写远景完成量。桶从计划起点算起，整点完成计入前一桶。
        offset = start - self.r.now
        while count:
            slot = max(0, math.ceil((offset + dur) / self.step) - 1)
            waves = max(1, int(((slot + 1) * self.step - offset) / dur))
            n = min(count, width * waves)
            self.bins[p, pool, slot] += n
            count -= n
            offset += waves * dur
