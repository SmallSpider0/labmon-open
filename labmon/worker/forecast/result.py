"""推演：单轮求解与整版结果装配。"""
import time as _time
from dataclasses import replace
from functools import partial
from .. import common as _C, deps as _DP, measure as _M, plan_view as _PV, sched as _S
from ..pure import _fin
from .base import _check_budget, _forecast_start, _forecast_work, _priv_lanes, _soft_expired
from .input import _FrozenDict, _SimInputs, _input_counts
from .passes import _Passes, _add_ends, _backlog_base, _simulate, _with_par
from .rate import _dep_time
from .snapshot import _live_runs


def _begin_passes(marks, full):
    # 空前缀重建沿用实际消耗的试放和事件计数，不把中断事件的放行写进计划。
    marks.update(phase="main", pass_completed=0, partial=False, launched=0, horizon_covered_s=0)
    if marks.get("tail_only"):
        return {}
    marks.update(ticks=0, fit_calls=0, ready_calls=0, max_candidates=0)
    return full


def _prefix(rows, covered):
    if covered is None:
        return rows
    return {k: j for k, j in rows.items() if k[0] != "stuck" and j["t0"] <= covered}


def _refresh_hold_ends(base, waits, ends, dead, now):
    """下一遍只有在跑占位任务的依赖结束会变，资源、估计与回收事件沿用本轮快照。"""
    jobs = []
    for j in base["jobs"]:
        keys = waits.get((j["key"], j["name"])) if j["hold"] else None
        if keys:
            end = _DP.dep_end(keys, j["t0"], ends, dead)
            if end is not None:
                end = max(now, end + _M.job_sus(j, now))
            j = dict(j, t1=end)
        jobs.append(j)
    return dict(base, jobs=jobs)


def solve_forecast(fc, marks=None):
    """比较与求解共用一份输入。命中或软节流时没有待发布的新计划。"""
    if marks is None:
        marks = {"passes": 0}
    if fc.reuse:
        if fc.reuse == "soft_throttled":
            marks["soft"] = marks["key"] = fc.key
        _check_budget()
        return {}
    token = None
    if not _fin(_forecast_start.get()):
        token = _forecast_start.set(marks.get("start", _time.monotonic()))
    work = _forecast_work.set(marks)
    try:
        result = _ForecastRun(fc).forecast(fc, marks)
        _check_budget()
        return dict(result, _plan_anchors=fc.next_anchors)
    finally:
        _forecast_work.reset(work)
        if token is not None:
            _forecast_start.reset(token)


class _ForecastRun(_Passes):
    """每次求解独占的临时状态。只接收快照，不持有 worker。"""
    dep_met = _DP.DepsMixin.dep_met
    dep_waiting = _DP.DepsMixin.dep_waiting

    def __init__(self, fc):
        self.host = fc.host
        self._next_cache = {}
        self.peer_st = fc.hosts
        local = fc.hosts[fc.host]
        self.info = {"gpus": local["cards"]}
        self.ufull, self.pool_holds = local["room_full"], local["pool_holds"]
        self.ovr = fc.overrides
        dep = fc.dependencies
        self.dead, self.dead_deps, self.dep_lanes = dep["dead"], dep["blocked"], dep["lanes"]
        self.dep_idx, self.dep_board_stale = dep["index"], dep["stale"]

    def model(self):
        return self.peer_st[self.host]["model"]

    def forecast(self, fc, marks):
        now, pol, wait = fc.as_of, fc.policy, fc.reqs
        base, speers, live_ram = fc.hosts[fc.host], fc.speers, fc.live_ram
        sim_base, ext_reg = fc.sim_base, base["reg"]
        card_cap, card_cap_until = base["caps"]
        base_ends, dd = fc.dependencies["ends"], self.dead_deps
        g_gpus = fc.events["guest_gpus"]
        peer_wait, peer_runs = fc.fair_share["wait"], fc.fair_share["runs"]
        hist_use, hist_cuse = fc.fair_share["use"], fc.fair_share["cuse"]
        qs, shl, shared, full, info, guest_stuck_lanes, reg_lanes, syncing = fc.queues
        waits = _input_counts(fc.queues, marks)
        full = _begin_passes(marks, full)
        shq = {k: dict(v) for k, v in shared.items()}
        more = self.par_more({k: q for k, q in full.items() if k not in shq or shq[k]["take"]}, base, now,
                             base["spare"], fc.events["shut"] and fc.events["throttled"]) if full else {}
        for k, n in more.items():
            if k in shq and n:
                shq[k]["more"] = n
        focus = {o.get("target") for o in self.ovr if o["kind"] == "focus"}
        # 互通组在每个事件按同行实际时段重新衰减，不能提前衰减尚未发生的未来预记。
        use = hist_use if pol.get("fair_scope") else _S.usage(peer_runs, now, pol["hl"], hist_use, default_min=_C.DEFAULT_CHARGE_MIN)
        own_past = _live_runs(sim_base, now, pol)
        cuse = _S.usage_cuse(list(peer_runs) + own_past, now, pol["hl"], hist_cuse, contended=None)
        waits.update(fc.dependencies["running"])
        waits = {k: v for k, v in waits.items() if v}
        gangs = base["gangs"]
        local_ends, run_ends, bl_ext = {}, None, {}
        need_iter = bool(waits or any(e is None for g in gangs.values() for e in g["local"].values()))
        max_pass = 6 if (need_iter or (shl and qs)) else 1
        t_go = _forecast_start.get()
        over = False
        self.shv = None
        local_wait = [r for r in wait if not r.get("held") and not r.get("dep")]
        sim_peer_wait = peer_wait | _S.wait_gpu_projs([r for r in local_wait if r["lane"] in shl])
        bl_peer_wait = peer_wait | _S.wait_gpu_projs([r for r in local_wait if r["lane"] not in shl])
        reasons = {}
        sim_run = sim_base
        sim = _SimInputs(now, sim_base, qs, focus, cut=self.cutoff(), pol=pol, use=use, dead=self.dead,
                         card_cap=card_cap, owner_extra=g_gpus, cuse=cuse, peer_runs=peer_runs,
                         peer_wait=sim_peer_wait, dead_deps=dd, live_ram=live_ram, syncing=syncing,
                         card_cap_until=card_cap_until, ext_reg=ext_reg)
        bl = bl_base = _backlog_base(sim, hist_use, bl_peer_wait)
        prev_place = fc.prev_place
        for i in range(max_pass):
            _check_budget()
            marks.update(passes=i + 1, phase="simulate", horizon_covered_s=0)
            ends_in = dict(base_ends)
            ends_in.update(local_ends)
            ends_in.update(((y["project"], y["name"]), y["t1"]) for y in base["jobs"])
            if run_ends:
                ends_in.update(run_ends)
            on_dep, reasons, first, book, live_sim = {}, {}, {}, [], []
            sim = replace(sim, snap=sim_base, gangs=gangs, ends=ends_in)
            out, stuck = _simulate(sim, on_dep=on_dep, first=first, book=book, live_out=live_sim,
                                   reasons=reasons, _ext_adj=bl_ext or None, prev_place=prev_place)
            sim_run = dict(sim_base, jobs=live_sim) if live_sim else sim_base
            next_bl_ext, bo = {}, []
            if shl:
                marks["phase"] = "backlog"
                combined = dict(ends_in)
                _add_ends(combined, sim_run["jobs"], out)
                sim = replace(sim, ends=combined)
                bl_runs = list(peer_runs) + _live_runs(sim_run, now, pol)
                bl_adj, bl_priv = {}, {}
                bl, (bo, bstuck) = self._main_backlog(
                    replace(sim, snap=sim_run), bl_base, shl, shq, speers, book, waits, reg_lanes,
                    bl_runs, bl_adj, fc, on_dep=on_dep, reasons=reasons,
                    priv_out=bl_priv, prev_place=prev_place, marks=marks)
                if bl_adj:
                    sim_run, next_bl_ext = self._forecast_apply_bl_adj(sim_run, out, bl_adj)
                # 前缀里尚无私有行放行时也要撤掉单机预排。
                out = self._private_rows(out, stuck, qs, bl_priv, partial=marks["partial"])
                out = out + bo
                stuck.update(bstuck)
            new_local = {(e["project"], e["name"]): _dep_time(e) for e in out}
            new_run = {(y["project"], y["name"]): _dep_time(y) for y in sim_run["jobs"]}
            ends_out = dict(base_ends)
            ends_out.update(new_run)
            ends_out.update(new_local)
            if marks["partial"]:
                break
            marks["pass_completed"] += 1
            unk = any(e is None for g in gangs.values() for e in g["local"].values())
            if i + 1 >= max_pass or (not unk and not need_iter and next_bl_ext == bl_ext) or (not unk and new_local == local_ends and new_run == run_ends and next_bl_ext == bl_ext):
                break
            over = _time.monotonic() - t_go > _C.FORECAST_BUDGET_S
            if over:
                break
            # 私有预排不能替代共享放行。反馈只认本遍实际产出的共享行。
            if bo and _soft_expired():
                marks["partial"] = True
                break
            local_ends, run_ends, bl_ext = new_local, new_run, next_bl_ext
            gangs = {gk: dict(g, local={x: first.get(x) if e is None else e for x, e in g["local"].items()}) for gk, g in gangs.items()}
            sim_base = _refresh_hold_ends(sim_base, waits, ends_out, self.dead, now)
        covered = None
        if "local_tail" in marks and "tail" in marks:
            marks["local_tail"](marks, qs, sim_run["jobs"], out)
        if marks["partial"]:
            covered = now + marks["horizon_covered_s"]
            stuck, on_dep = {}, {}
            out = [e for e in out if e["t0"] <= covered]
            first = {k: t for k, t in first.items() if t is not None and t <= covered}
            ends_out = {k: t if t is None or t <= covered else None for k, t in ends_out.items()}
            visible = {e.get("lane") or e["key"] for e in out}
            reasons = {k: v for k, v in reasons.items() if k in visible}
        for k, why in guest_stuck_lanes.items():
            stuck.setdefault(k, why)
        over = over or _time.monotonic() - t_go > _C.FORECAST_BUDGET_S

        marks.update(phase="eta_hi", eta_hi=_time.monotonic())
        eta_hi = {} if covered is not None else self._calc_eta_hi(
            replace(sim, gangs=base["gangs"]), bl, t_go, over, base_ends, waits, sim_run, out, stuck, reg_lanes)
        marks.update(phase="par_hints", par_hints=_time.monotonic())
        rerun = partial(self.rerun, sim, bl, reg_lanes, bl_ext)
        hints = {} if covered is not None or over or not full else self.par_hints(now, full, more, shq, speers, out, rerun)
        finished = _time.monotonic()
        marks["done"] = marks["par_hints"] if covered is not None or over or not full else finished
        marks["phase"] = "publish"
        over = over or finished - t_go > _C.FORECAST_BUDGET_S
        _check_budget()
        lanes = self.plan_lanes(sim_run["jobs"], out, stuck, info, waits, on_dep, more=hints, reasons=reasons, eta_hi=eta_hi, covered=covered)
        plan = {"t": now, "lanes": lanes}
        if over:
            plan["over"] = round(_time.monotonic() - t_go)
        publication = self._publication(fc, qs, info, over, bl, covered)
        return dict(plan=plan, ends=ends_out, shv=self.shv, gang_eta=first, **publication,
                    starts={(e["key"], e["name"]): round(e["t0"]) for e in out},
                    shq={k: v for k, v in shq.items() if not v.get("_proxy")})

    def rerun(self, sim, bl, reg_lanes, bl_ext, pars):
        """调并行只改选中清单，私有队列改变时重建本机视图。"""
        private = any(q["key"] in pars for q in sim.queues)
        shared = any(q["key"] in pars for q in bl.lists)
        out, stuck, book, live = [], {}, [], []
        if private:
            queues = _with_par(sim.queues, pars, ("wpar", "gpar_until", "gpar_empty", "par_lvl"))
            sim = replace(sim, queues=queues)
            out, stuck = _simulate(sim, book=book, live_out=live, _ext_adj=bl_ext or None)
        rebuild = private and self.host in bl.views
        if not bl.lists or not (shared or rebuild):
            return out
        if shared:
            bl = replace(bl, lists=_with_par(bl.lists, pars, ("par_lvl",)))
        if rebuild:
            if live:
                sim = replace(sim, snap=dict(sim.snap, jobs=live))
            bl = self._rebuild_backlog(bl, sim, book, reg_lanes, out)
        priv = {} if private else None
        rows, _ = self._solve_backlog(sim.now, bl, priv_out=priv, priv_host=self.host if private else None)
        out = self._private_rows(out, stuck, sim.queues, priv)
        return out + rows if shared else out

    def _publication(self, fc, qs, info, over, bl, covered):
        """只发布最后一次联合求解。索引独立于匿名压缩行，不改变旧版容量协议。"""
        planner, members = fc.events["component"]
        inputs = {h: fc.as_of if h == fc.host else fc.hosts[h].get("t") or 0
                  for h in sorted(set(members).union(fc.views))}
        index = []
        if self.shv and self.shv.get("priv"):
            index = [[info[q["key"]], [r["name"] for r in q["jobs"]]] for q in _priv_lanes(qs)]
            self.shv["priv_key"] = _PV.digest(index)
        peers = {h: _PV.pack_peer(fc.views[h], _prefix(rows, covered), covered) for h, rows in getattr(self, "peer_out", {}).items()}
        # 求解后才知道哪些车道引用原机版本。暂缺版本也记录，首次发布时立即重算。
        refs = []
        if planner == fc.host and covered is None:
            for h in inputs:
                if h == fc.host:
                    continue
                if not bl.lists:
                    kind = "fixed"
                elif (fc.views.get(h) or {}).get("nkeep"):
                    kind = "gang"
                else:
                    continue
                version = fc.hosts[h].get("version")
                refs.append((h, version))
                if version:
                    peers.setdefault(h, {})[kind] = version
        reason = "budget" if over else "no_fc" if not planner else None
        if not reason and fc.events.get("missing_joint"):
            reason = "peer_stale"
        if not reason and any(not v or fc.as_of - v > _C.STATUS_STALE_S for v in inputs.values()):
            reason = "peer_stale"
        if covered is not None and not reason:
            reason = "partial"
        meta = _PV.metadata(fc.host, planner, inputs, fc.as_of, fc.hosts[fc.host]["epoch"], reason)
        if covered is not None:
            meta["horizon_covered_s"] = covered - fc.as_of
        meta.update(exact_until=meta["horizon_end"] if covered is None else covered,
                    precision=dict(near="exact", near_complete=True), aggregate_complete=meta["complete"])
        revisions = {h: (fc.policy if h == fc.host else fc.hosts[h]).get("job_limit_revision") for h in inputs if h in fc.hosts}
        if any(revisions.values()):
            meta["job_limits"] = revisions
        meta["plan_version"] = _PV.digest([meta["plan_version"], revisions, meta["exact_until"]])
        return dict(plan_meta=meta, plan_index=index, plan_peers=peers,
                    plan_key=_FrozenDict(fc.key, plan_refs=tuple(refs)))
