"""联合堆停在完整事件。远景只消费本遍剩余窗口，不回写逐行结果。"""
import json
import math
from collections import Counter
from dataclasses import replace

from ... import plan_view as _PV, pure as _P, sched as _S
from ..base import _check_budget, _priv_lanes
from ..fluid import _fluid_probe_host
from ..frontier import LazyLaneView
from .indexed import IndexedDES


class HybridFluid(IndexedDES):
    name = "hybrid_fluid"
    capabilities = IndexedDES.capabilities.union(("aggregate",))

    def solve(self, ir, budget, *, prev_state=None):
        marks = budget.marks
        summary = {}
        local, shared = ir.source.queues[:2]
        # 按清单规模而非机器速度选档。小队列照常跑到自然收尾或预算边界。
        if not budget.near_s and sum(len(q["jobs"]) for k, q in shared.items() if ir.source.queues[2][k]["fc"]) > 384:
            budget = replace(budget, near_s=max(300, marks.get("prev_horizon", 0)))

        def collect(runner):
            summary.update(_Tail(runner, local).solve() or {})

        marks["tail"] = collect
        try:
            result = super().solve(ir, budget, prev_state=prev_state)
        finally:
            marks.pop("tail")
        meta = result.publication["plan_meta"]
        if summary and meta["stale_reason"] == "partial":
            result.publication["plan"]["aggregate"] = summary
            meta["aggregate_complete"] = all(v["eta"] is not None for v in summary["projects"].values())
            meta["precision"].update(far="bulk", far_complete=meta["aggregate_complete"])
            meta["plan_version"] = _PV.digest([meta["plan_version"], summary])
        return result


def _foldable(s, runner):
    q = s["L"]
    jobs = q["jobs"]
    if not isinstance(jobs, LazyLaneView) or q.get("moves") or runner.resume:
        return False
    if (q.get("par") or 1) <= 1 and (len(jobs.representatives) > 1 or jobs.dependent or runner.dep_targets):
        return False
    return all(not (x.get("hold") or x.get("gang") or x.get("timeout_min"))
               and (x.get("known_short") or not runner.has_limits) for x in jobs.representatives)


def _fold(s, targets, runner):
    """并行窗内只合并同一只读模板。单独结算依赖目标与整机屏障。"""
    q, left = s["L"], s["left"]
    jobs, groups = q["jobs"], {}
    stage = 0
    owners = q.get("wait_pools") or {}
    for i in left:
        if not i % 1024:
            _check_budget()
        x = jobs.templates[i]
        if x["excl"] == "host" or (q["project"], jobs.names[i]) in targets or s["dk"][i]:
            stage += 1
            groups[i] = [i, 1]
            continue
        group = groups.setdefault((stage, id(x), owners.get(jobs.names[i])), [i, 0])
        group[1] += 1
    left.clear()
    batches = {}
    for i, n in groups.values():
        x = jobs[i]
        hosts = tuple(h for h in s["hosts"] if h not in (x.get("miss_hosts") or ())
                      and not _P.job_block(runner.H[h].S["pol"], x, q["project"], q))
        if hosts:
            batches.setdefault(hosts, []).append([i, n])
    return {h: list(reversed(g)) for h, g in batches.items()}


class _Tail:
    """消费联合堆的依赖索引和分池账本。每个同质批次只保存一波占用。"""
    step = 21600

    def __init__(self, runner, local):
        self.r = runner
        self.end = runner.now + runner.horizon
        self.start = runner.following
        self.visible = runner.now + runner.marks["horizon_covered_s"]
        runner.marks = None
        self.overlap = {}
        self.protected = {h: max((x["until"] for x in v.reserved.values()), default=0)
                          for h, v in runner.H.items()}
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
            free = (q.get("par") or 1) - len(s["run"])
            if not s["batch"] or free <= 0:
                continue
            for eligible, group in s["batch"].items():
                i, n = group[-1]
                x = q["jobs"][i]
                hosts = r._quota_hosts(s, t, eligible)
                if hosts:
                    rows.append(dict(s=s, lkey=q["key"], project=q["project"], name=x["name"], i=i,
                                     eligible=hosts, r=x, since=q["since"], ngpu=x["ngpu"], excl=x["excl"],
                                     n=n, group=eligible))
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

    def _overlap(self, book, t, rows):
        # 单批占满整机时，联合队列里别的需求只在换批时与独占波次重合。
        # 按首尾两个交界在一波槽位间均摊；已有实际竞争或指定竞争态时沿用原账。
        active = [x for h, jobs in self.busy.items() if self.r.by_host[h] is book for x in jobs if x["t1"] > t]
        if not active or not active[0]["excl"] or not any(not c["s"]["L"].get("joint") for c in rows):
            return 1
        return 2 / (1 + len(active))

    def _charge(self, groups, t):
        self.overlap.clear()
        for b, rows in groups.items():
            b.prev_contended = b._is_contended_at(t, rows)
            if b.prev_contended or not self.fast or b.sim_cacc is None or "external_contended" in b.pol:
                continue
            demand = [x["project"] for x in rows if x["ngpu"] and x.get("n")
                      and not (x["s"]["L"].get("wait_pools") or {}).get(x["name"])]
            if _S.contended_from(b.pol, b._cur_active_runs(t), demand, now=t, charged_runs=True):
                self.overlap[b] = self._overlap(b, t, rows)

    def tick(self, t, push):
        _check_budget()
        r = self.r
        self._advance(t)
        cands = self._heads(t, push)
        groups = r._partition(cands)
        shares = r._shares(t, groups)
        if len(cands) == 1 and cands[0].get("n", 0) > 1:
            self._split(cands[0], t, shares)
        for h, v in r.H.items():
            b = r.by_host[h]
            rows = [c for c in groups[b] if c.get("n", 1) and h in (c["eligible"] or c["s"]["hosts"])]
            if rows:
                self._fill(h, v, b, rows, shares[b], t, push)
        self._charge(groups, t)
        return any(s["batch"] or r._hl(s) for s in r.st)

    def _split(self, c, t, shares):
        """最后一个批次按各机空闲槽位和速率分摊，避免第一台独吞尾批。"""
        hosts = c["eligible"]
        if len(hosts) < 2:
            return
        r, s = self.r, c["s"]
        free = (s["L"].get("par") or 1) - len(s["run"])
        rates = {}
        for h in hosts:
            v = r.H[h]
            if self.protected[h] > t or any(x["t1"] > t for x in self.busy[h]) or v._jobs_at(t, None, ()):
                continue
            probe = self._probe(h, v, c, (), min(c["n"], free), t)
            if probe:
                rates[h] = probe["n"], probe["dur_eff"], probe["cards"]
        if len(rates) > 1:
            lane = dict(id=0, project=c["project"], par=free, hosts=rates, avail=c["n"])
            plan = _P.fluid_plan([lane], {}, t, self.end, r.local.pol, *shares[r.local][:2], min_jobs=1)
            if plan:
                c["split"] = plan["counts"][0]

    def _probe(self, h, v, c, active, width, t):
        r, s = self.r, c["s"]
        x = r._cand_job(s, c["r"], t)
        if x["hold"] or any(x.get(k) for k in ("joint_error", "miss", "timeout_min")) or not (x.get("dur") or 0) > 0:
            return
        spare = x.get("per_host") or width
        if x.get("per_host"):
            spare -= sum(y[3] == h for y in s["run"])
        width = min(width, spare, x.get("gpar") or width)
        if width < 1:
            return
        key = (h, c["lkey"], s["sk"][c["i"]], id(x.get("durk")), width)
        cache = self.cache if not active and not v.card_cap and not v.ext_reg else {}
        if key not in cache:
            cache[key] = _fluid_probe_host(v._base_snap(t), active, v.spec_for(x, r.ps_cache), t, width,
                                           model=v.model, card_cap=v.card_cap, cap_until=v.cap_until,
                                           cap_init_lanes=v.cap_init_lanes, ps_cache=r.ps_cache, hw_vram=v.hw_vram)
        return cache[key]

    def _fill(self, h, v, book, rows, share, t, push):
        u, cu, _ = share
        if self.protected[h] > t or any(x["until"] > t for x in v.repairs.values()):
            return
        self.busy[h] = [x for x in self.busy[h] if x["t1"] > t]
        if any(x.get("_bulk") for x in self.busy[h]):
            return
        active = v._jobs_at(t, None, ()) + self.busy[h]
        for c, _ in _S.candidate_order(rows, self.r.focus, book.pol, u, cu, forecast=True):
            n = c.get("n", 1)
            n = min(n, c.get("split", {}).get(h, n))
            s = c["s"]
            free = (s["L"].get("par") or 1) - len(s["run"])
            probe = self._probe(h, v, c, active, min(n, free), t)
            if not probe:
                continue
            placed = self._emit(h, book, c, probe, t, probe["n"] if active else n, share)
            if placed:
                c.setdefault("n", 0)
                push(placed[0]["t1"])
                self.busy[h].extend(placed)
                active.extend(placed)
                if placed[0]["_bulk"]:
                    break

    def _emit(self, h, book, c, probe, t, n, share):
        r, s, p = self.r, c["s"], c["project"]
        width, dur, cards = probe["n"], probe["dur_eff"], probe["cards"]
        cut = r.H[h].S.get("cut")
        # 同一项目连续占用最多四十分钟后重新比较份额，单波耗时更长时至少推进一波。
        n = min(n, width * max(1, int(2400 / dur)))
        if n > width:
            lane = dict(id=0, project=p, par=width, hosts={h: (width, dur, cards)}, avail=n)
            plan = _P.fluid_plan([lane], {}, t, self.end, book.pol, *share[:2], min_jobs=1, steps=8)
            n = plan["counts"][0][h] if plan else width
        stop = min(self.end, t + dur * (n // width))
        slots = [(t, dur, None)] * width
        _, _, stats, _ = _P.fluid_emit_host(stop, {0: slots}, {0: (0, dur)}, {0: n}, {0: width},
                                            cut_h=cut and cut[0], cut_s_map={0: probe["cut_s"]},
                                            skip_done_lanes=(0,), no_cross_t=stop)
        if not stats:
            return
        count, _, _, end = stats[0]
        self._consume(c, count)
        if (p, c["name"]) in r.dep_targets:
            r.deps.set_end((p, c["name"]), end)
        for _ in range(width):
            s["run"].append([p, c["name"], end, h, False])
        book.add_sim({}, p, cards * width, t, end)
        self._finish(p, end, count)
        self._bucket(p, book.pol.get("pool") or "", t, dur, count, width)
        return [dict(x, t1=end, _bulk="group" in c) for x in probe["placed"]]

    def _consume(self, c, count):
        s = c["s"]
        if "group" in c:
            group = s["batch"][c["group"]]
            group[-1][1] -= count
            c["n"] -= count
            if not group[-1][1]:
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
