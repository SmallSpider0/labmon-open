"""联合堆停在完整事件。远景只消费本遍剩余窗口，不回写逐行结果。"""
import json
import math
import time as _time
from collections import Counter
from dataclasses import replace

from ... import plan_view as _PV, pure as _P, sched as _S
from ..base import _NearTimeout, _check_budget, _dyn_wpar_allowed, _priv_lanes
from ..fluid import _fluid_probe_host
from ..frontier import LazyLaneView, trial_cap
from ..rate import _dep_time, _timeout_at, _wall_end
from .indexed import IndexedDES


class HybridFluid(IndexedDES):
    name = "hybrid_fluid"
    capabilities = IndexedDES.capabilities.union(("aggregate",))

    def solve(self, ir, budget, *, prev_state=None):
        marks = budget.marks
        summary = {}
        local, shared = ir.source.queues[:2]
        # 按清单规模而非机器速度选档。小队列照常跑到自然收尾或预算边界。
        if sum(len(q["jobs"]) for k, q in shared.items() if ir.source.queues[2][k]["fc"]) > 384:
            budget = _near_budget(budget)

        def collect(runner):
            marks.pop("near_limit", None)
            start = _time.monotonic()
            try:
                summary.update(_Tail(runner, local).solve() or {})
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


def _foldable(s, runner):
    q = s["L"]
    jobs = q["jobs"]
    if not isinstance(jobs, LazyLaneView) or q.get("moves") or runner.resume:
        return False
    if (q.get("par") or 1) <= 1 and (len(jobs.representatives) > 1 or jobs.dependent or runner.dep_targets):
        return False
    return all(not (x.get("hold") or x.get("gang") or x.get("timeout_min")) for x in jobs.representatives)


def _fold(s, targets, runner):
    """只合并原序相邻的同质行。依赖和整机屏障单独结算。"""
    q, left = s["L"], s["left"]
    jobs, groups = q["jobs"], []
    owners = q.get("wait_pools") or {}
    last = None
    for i in left:
        if not i % 1024:
            _check_budget()
        x, name = jobs.templates[i], jobs.names[i]
        key = None if x["excl"] == "host" or (q["project"], name) in targets or s["dk"][i] else (id(x), owners.get(name))
        if key and key == last and groups[-1][0] + groups[-1][1] == i:
            groups[-1][1] += 1
        else:
            groups.append([i, 1])
        last = key
    left.clear()
    return _batches(s, groups, runner)


def _batches(s, groups, runner):
    q, batches, cache = s["L"], {}, {}
    for i, n in groups:
        x = q["jobs"].templates[i]
        if id(x) not in cache:
            cache[id(x)] = tuple(h for h in s["hosts"] if h not in (x.get("miss_hosts") or ())
                                 and not _P.job_block(runner.H[h].S["pol"], x, q["project"], q))
        hosts = cache[id(x)]
        if hosts:
            batches.setdefault(hosts, []).append([i, n])
    return {h: list(reversed(g)) for h, g in batches.items()}


def _head(s, h=None):
    """各机只看本机能接的最早一段。跨池取走段首后重新找，不能沿用上台的候选。"""
    groups, q = s["batch"], s["L"]
    if len(groups) == 1:
        eligible = next(iter(groups))
        if h is not None and h not in eligible:
            return
    else:
        eligible = min((k for k in groups if h is None or h in k), key=lambda k: groups[k][-1][0], default=None)
        if not eligible:
            return
    i, n = groups[eligible][-1]
    x = q["jobs"].templates[i]
    return dict(s=s, lkey=q["key"], project=q["project"], name=q["jobs"].names[i], i=i,
                eligible=eligible, r=x, since=q["since"], ngpu=x["ngpu"], excl=x["excl"], n=n, group=eligible)


class _Tail:
    """消费联合堆的依赖索引和分池账本。每个同质批次只保存一波占用。"""
    step = 21600

    def __init__(self, runner, local):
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
        # 近景已经停止改期。只认原对象，回收后的临时副本不能跨事件复用。
        self.fixed = {id(y) for v in runner.H.values() for y in v.own + v.jobs if not y.get("reclaim")}
        self.misses = set()
        self.cache, self.busy = {}, {h: [] for h in runner.H}
        self.bins, self.projects = Counter(), {}
        self.fast, self.slow = [], []
        self._projects(runner)
        included = {q["key"] for q in _priv_lanes(local)}
        for q in local:
            if q["key"] not in included and q["jobs"]:
                self._pending(q["project"], len(q["jobs"]))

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
        for v in r.H.values():
            events.extend(v.times())
            events.extend(_P._rel_t1(y) for y in v.jobs)
        _P.event_clock(self.start, self.tick, events, self.end)
        return self._summary()

    def _summary(self):
        for row in self.projects.values():
            if row["overflow"]:
                row["eta"] = None
        data: dict = dict(schema=1, step_s=self.step, projects=self.projects,
                    buckets=[[*k, n] for k, n in sorted(self.bins.items())],
                    overflow=sum(row["overflow"] for row in self.projects.values()))
        if len(json.dumps(data).encode()) > 192 * 1024:
            data["buckets"] = [[i, n] for i, n in enumerate(self.totals()) if n]
            data["scope"] = "component"
            if len(json.dumps(data).encode()) > 192 * 1024:
                return
        return data

    def totals(self):
        counts = [0] * math.ceil(self.r.horizon / self.step)
        for (_, _, i), n in self.bins.items():
            counts[i] += n
        return counts

    def _heads(self, t, push):
        r = self.r
        rows = r._collect_cands(t, push, self.slow)
        for s in self.fast:
            q, left = s["L"], s["left"]
            if left:
                for hosts, groups in _fold(s, r.dep_targets, r).items():
                    s["batch"].setdefault(hosts, [])[:0] = groups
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
        cands = self._heads(t, push)
        groups = r._partition(cands)
        shares = self._shares(t, groups, cands)
        if len(cands) == 1 and cands[0].get("n", 0) > 1:
            self._split(cands[0], t, shares)
        for h, v in r.H.items():
            if self.until[h] > t:
                continue
            b = r.by_host[h]
            rows = self._rows(groups[b], h, t)
            if rows:
                self._fill(h, v, b, rows, shares[b], t, push)
        self._charge(groups, t)
        return any(s["batch"] or r._hl(s) for s in r.st)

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
            current = _head(s, h)
            if current:
                if "split" in c and c["i"] == current["i"]:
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

    def _width(self, x, s, h, v, active, width, t, name=None):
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
        return trial_cap(self.r, s, h, x, name, width)

    @staticmethod
    def _blocked(v, c, active):
        if c["excl"] == "host":
            return True
        if not c["ngpu"] or c["r"].get("share_gpu"):
            return False
        if c["excl"] == "gpu":
            return len({u for y in active for u in y["gpus"]}) == len(v.S["cards"])
        return sum(len(y["gpus"]) for y in active if y["excl"] == "gpu") == len(v.S["cards"])

    def _probe(self, h, v, c, active, width, t):
        r, s = self.r, c["s"]
        if active and self._blocked(v, c, active):
            return
        x = c["r"] if "group" in c else r._cand_job(s, c["r"], t)
        width = self._width(x, s, h, v, active, width, t, c["name"])
        if width < 1:
            return
        if not self._stable(v, active, x, t):
            return self._transient(v, c, x, active, width, t)
        # 卡位和清单决定占用，不能因行名或放行顺序不同而重复试放。
        slots = tuple(sorted(y.get("_slot") or (id(y),) for y in active))
        key = (h, c["lkey"], s["sk"][c["i"]], id(x.get("durk")), width, slots)
        if key not in self.cache:
            self.cache[key] = self._measure(v, c, x, active, width, t)
        return self.cache[key]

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
        if "group" in c:
            x = r._cand_job(s, s["L"]["jobs"][c["i"]], t)
        if x["hold"] or any(x.get(k) for k in ("joint_error", "miss")) or not (x.get("dur") or 0) > 0:
            return
        self.marks["tail_probes"] += 1
        probe = _fluid_probe_host(v._base_snap(t), active, v.spec_for(x, r.ps_cache), t, width,
                                  model=v.model, card_cap=v.card_cap, cap_until=v.cap_until,
                                  cap_init_lanes=v.cap_init_lanes, ps_cache=r.ps_cache, hw_vram=v.hw_vram)
        if probe:
            # 有墙钟上限的行不折批，按单行释放时刻推进，超时不解锁成功依赖。
            if x.get("timeout_min"):
                probe["dur_eff"], probe["timeout_risk"], _ = _wall_end(probe["dur_eff"], _timeout_at(x, 0))
            for y in probe["placed"]:
                y["_slot"] = (id(s), s["sk"][c["i"]], id(x.get("durk")), tuple(y["gpus"]))
        return probe

    def _stable(self, v, active, x, t):
        # 限时基线到期前仍逐次测量。其余卡级基线只由初始在跑行与当前槽位决定。
        return (not any(at > t for at in v.cap_until.values()) and not v.ext_reg and not v.S["cut"] and not x.get("gpar_empty")
                and all("_slot" in y or id(y) in self.fixed for y in active))

    def _active(self, h, v, t):
        if self.until[h] > t or self.protected[h] > t or any(x["until"] > t for x in v.repairs.values()):
            return
        self.busy[h] = [x for x in self.busy[h] if x["t1"] > t]
        return v._jobs_at(t, None, ()) + self.busy[h]

    def _fill(self, h, v, book, rows, share, t, push):
        u, cu, _ = share
        active = self._active(h, v, t)
        if active is None:
            return
        first = None
        for c, _ in _S.candidate_order(rows, self.r.focus, book.pol, u, cu, forecast=True):
            if any(y["excl"] == "host" for y in active):
                break
            before = len(active)
            self._launch(h, v, book, c, active, share, t)
            if c["excl"] == "host" and active:
                break
            if not first and len(active) > before and c.get("n") == 1:
                first = c
        if first and self._local(first, v, active):
            self._sweep(h, v, book, first, active, share, t)
            push(self.until[h])
        for x in self.busy[h]:
            if x["t1"] > self.until[h]:
                push(x["t1"])

    def _local(self, c, v, active):
        s = c["s"]
        group = s["batch"][c["group"]]
        return (len(group) > 1 and group[-2][1] == 1 and not self.slow and not s["L"].get("per_host")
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
            active[:] = [y for y in active if y["t1"] > t]
            s["run"][:] = [y for y in s["run"] if y[2] is None or y[2] > t]
            self.busy[h] = list(active)
            self.until[h] = s["until"] = t
            self._launch(h, v, book, c, active, share, t)
        if c["excl"] == "host":
            self.until[h] = max((y["t1"] for y in active), default=self.until[h])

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
            self.busy[h].extend(placed)
            active.extend(placed)
            if c.setdefault("n", 0) or placed[0]["excl"] == "host" or "split" in c or not c["s"]["batch"]:
                return
            head = _head(c["s"], h)
            if not head:
                return
            c.update(head)

    def _emit(self, h, book, c, probe, t, n, share):
        r, s, p = self.r, c["s"], c["project"]
        width, dur, cards = probe["n"], probe["dur_eff"], probe["cards"]
        cut = r.H[h].S.get("cut")
        # 同一项目连续占用最多四十分钟后重新比较份额，单波耗时更长时至少推进一波。
        n = min(n, trial_cap(r, s, h, c["r"], c["name"], None) or width * max(1, int(2400 / dur)))
        count, end = n // width * width, t + dur * (n // width)
        if cut or end > self.end:
            stop = min(self.end, end)
            slots = [(t, dur, None)] * width
            _, _, stats, _ = _P.fluid_emit_host(stop, {0: slots}, {0: (0, dur)}, {0: n}, {0: width},
                                                cut_h=cut and cut[0], cut_s_map={0: probe["cut_s"]},
                                                skip_done_lanes=(0,), no_cross_t=stop)
            if not stats:
                return
            count, _, _, end = stats[0]
        self._consume(c, count)
        if (p, c["name"]) in r.dep_targets:
            r.deps.set_end((p, c["name"]), _dep_time(dict(t1=end, timeout_risk=probe.get("timeout_risk"))))
        for _ in range(width):
            s["run"].append([p, c["name"], end, h, False])
        book.add_sim({}, p, cards * width, t, end)
        self._finish(p, end, count)
        self._bucket(p, book.pol.get("pool") or "", t, dur, count, width)
        return [dict(x, name=c["name"], t0=t, t1=end) for x in probe["placed"]]

    def _consume(self, c, count):
        s = c["s"]
        if "n" in c:
            c["n"] -= count
            group = s["batch"][c["group"]]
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
