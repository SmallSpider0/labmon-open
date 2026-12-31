"""推演：联合求解、多遍反馈与完成上界。"""
import time as _time
from dataclasses import replace
from functools import partial
from typing import Set, Tuple
from .. import common as _C, deps as _DP, measure as _M, plan_view as _PV, pure as _P, queue as _Q, sched as _S
from ..pure import _fin, _rel_t1
from .base import _check_budget, _forecast_start, _forecast_work, _iint, _priv_lanes, _soft_expired, spec_key
from .engine import simulate
from .windows import _clear_pending
from . import res_index as _R
from .input import _BacklogInputs, _FrozenDict, _SimInputs, _backlog_share, _input_counts
from .keys import _pool_reservations
from .pool import backlog_next, backlog_sched, lane_end
from .pool.peer import _apply_priv_out, _pack_priv
from .rate import _dep_time, _run_fields
from .room import peer_room
from .snapshot import _hi_ext_reg, _live_runs, _norm_ext_reg, _room_count, shared_room, sim_snapshot


def _with_par(queues, pars, drop):
    return [dict({k: v for k, v in q.items() if k not in drop}, par=pars[q["key"]])
            if q["key"] in pars else q for q in queues]


def _backlog_base(sim: _SimInputs, hist_use, peer_wait):
    # 单机已预记同伴在跑用量，积压按事件推进，起点只取历史。
    return _BacklogInputs(pol=sim.pol, focus=sim.focus, use=hist_use, cuse=sim.cuse,
                          peer_wait=peer_wait, dead_deps=sim.dead_deps, live_ram=sim.live_ram, syncing=sim.syncing)


def _simulate(sim: _SimInputs, **outputs):
    # 空前缀的普通私有行全部由联合堆接管，免去整遍本机预排。成组仍需本机占位。
    if (_forecast_work.get() or {}).get("tail_only") and len(_priv_lanes(sim.queues)) == len(sim.queues):
        return [], {}
    return simulate(**vars(sim), **outputs)


def _add_ends(ends, jobs, out):
    ends.update(((y["project"], y["name"]), _dep_time(y)) for y in jobs if y.get("t1") is not None)
    ends.update(((e["project"], e["name"]), _dep_time(e)) for e in out)


def _uncertain_job(y, now):
    return not y.get("hold") and y.get("est_end") and _fin(y.get("est_t1")) and y["est_t1"] > now


def _uncertain_run(x, now):
    return len(x) >= 5 and x[4] and _fin(x[2]) and x[2] > now


def _hi_time(now, end):
    return min(now + _C.FORECAST_S, now + max(0.0, float(end) - now) * _C.EXT_UNK_HI_MULT)


def _shift_reclaim(now, rows, delay, rounded=False):
    shifted = []
    for row in rows:
        e = list(row)
        if len(e) >= 3 and e[1] == "vram":
            t = max(now, float(e[0]) + delay)
            e[0] = int(round(t)) if rounded else t
        shifted.append(e)
    return shifted


def _hi_jobs(now, jobs):
    result = []
    for y in jobs:
        if _uncertain_job(y, now):
            e0, e1 = float(y["est_t1"]), _hi_time(now, y["est_t1"])
            yj = dict(y, est_t1=e1)
            if _fin(y.get("_ps_d0")) and float(y["_ps_d0"]) > 0:
                yj["_ps_d0"] = float(y["_ps_d0"]) * (e1 - now) / (e0 - now)
            if y.get("reclaim") and e1 > e0:
                yj["reclaim"] = _shift_reclaim(now, y["reclaim"], e1 - e0)
            result.append(yj)
        else:
            result.append(y)
    return result


def _hi_view(now, v):
    v2 = dict(v)
    if isinstance(v2.get("est_t1"), dict):
        em = {}
        pm = dict(v2["ps_d0"]) if isinstance(v2.get("ps_d0"), dict) else None
        rm = dict(v2["reclaim"]) if isinstance(v2.get("reclaim"), dict) else None
        for k, val in v2["est_t1"].items():
            if not _fin(val):
                continue
            v0, v1 = float(val), _hi_time(now, val)
            em[k] = int(round(v1))
            if v0 <= now:
                continue
            if pm and k in pm and _fin(pm[k]) and float(pm[k]) > 0:
                pm[k] = int(round(float(pm[k]) * (v1 - now) / (v0 - now)))
            if rm and k in rm and v1 > v0 and isinstance(rm[k], list):
                rm[k] = _shift_reclaim(now, rm[k], v1 - v0, True)
        v2["est_t1"] = em
        if pm is not None:
            v2["ps_d0"] = pm
        if rm is not None:
            v2["reclaim"] = rm
    if v2.get("ext_reg"):
        ep = _hi_ext_reg(v2, _norm_ext_reg(v2["ext_reg"]), now, tuple(v2["cut"]) if v2.get("cut") else None, is_view=True)
        v2["ext_reg"] = ep
        if not ep:
            v2.pop("ext_reg", None)
    return v2


def _lane_times(rjs, ojs, mp=None):
    mp = {} if mp is None else mp
    for y in rjs:
        mp.setdefault(y.get("lane") or y["key"], []).append(_rel_t1(y))
    for e in ojs:
        mp.setdefault(e.get("lane") or e["key"], []).append(e.get("t1"))
    return mp


def _eta_bounds(now, ext_reg, bl_v, base_end, hi_by, stuck_hi):
    ers = ([ext_reg] if ext_reg else []) + [v.get("ext_reg") for v in bl_v.values() if isinstance(v, dict)]
    dw = max((float(e[0]) - now for e in ers if isinstance(e, list) and e and _fin(e[0]) and float(e[0]) > now), default=0.0)
    res = {}
    for k, bt in base_end.items():
        ts = hi_by.get(k) or []
        ht = max(float(x) for x in ts) if (k not in stuck_hi and ts and all(_fin(x) for x in ts)) else (min(now + _C.FORECAST_S, bt + dw) if dw > 0 else None)
        if ht is not None and ht - bt >= max(_C.ETA_HI_MIN_DIFF_S, _C.ETA_HI_MIN_FRAC * max(0.0, bt - now)) - 1e-6:
            eh = _P.clean_eta_hi(ht, bt)
            if eh is not None:
                res[k] = eh
    return res


class _Passes:
    host: str
    hist: list
    info: dict
    dead: Set[Tuple[str, str]]
    peer_st: dict
    pool_holds: list
    ovr: list
    ufull: set

    def par_rows(self, q):
        """调 par 能让它早开跑的行（par_more 逐行问、par_hints 封顶 N）：清单 q（forecast 的队列项）里还没开跑的非占位、非成组、依赖此刻已满足的，
        至多 PAR_MAX 行。等依赖的行调了 par 也要等依赖，占位任务不占资源，成组的要整组一起放。"""
        return [x for x in q["jobs"] if not x["hold"] and not x.get("gang") and not self.dep_waiting(q["project"], x)][:_C.PAR_MAX]

    def cutoff(self):
        """推演里的截止：最早的 deadline 指令时刻与是否允许无估时任务 (时刻, 没估时的放不放)；没有为 None。
        多条 deadline 共存时，时刻取最早者，无估时许可仅在所有生效 deadline 均允许时为 True（与 override_hit 逐条校验一致）。"""
        return _P.cutoff(self.ovr)

    def _peer_room_fallback(self, h, v, now, pol):
        """为旧版未报 est_t1 的健康同伴机 shared_room 补齐在跑未知时长任务的推演释放时刻（不改原 dict，#920）。"""
        if not isinstance(v, dict) or v.get("est_t1"):
            return v
        nrun = _room_count(v, "nrun")
        if not nrun:
            return v
        et = {}
        pm = v.get("model") or _P.gpu_model((self.peer_st.get(h) or {}).get("info") or {})
        for idx, r in _P.decode_room_jobs(v.get("jobs"), nrun):
            if r["t1"] is None and not r["hold"]:
                t_est = _S.fallback_run_end(r, now, self.hist, host=h, model=pm, pol=pol, resets=getattr(self, "hist_resets", None))
                if t_est is not None:
                    et[str(idx)] = int(round(t_est))
        if not et:
            return v
        return dict(v, est_t1=et, **({"model": pm} if pm and not v.get("model") else {}))

    def _peer_reg_ok(self, h, proj, shared):
        st = self.peer_st.get(h) or {}
        return not ((st.get("disk_gate") or {}).get("on") or (st.get("gate") or {}).get("on")
                    or _P.override_hit((o for o in st.get("overrides") or () if isinstance(o, dict)), proj, None, shared=shared, forecast=True))

    def _make_room(self, sb, book, now, cut, oe, wait, er, lmap=None, priv_qs=None, priv_refs=None, card_cap=None, card_cap_until=None, live_ram=None):
        S = sim_snapshot(sb, cut, owner_extra=oe)
        if getattr(self, "ufull", None):
            S["ufull"] = set(self.ufull) - set(card_cap_until or ())
        lm = [] if lmap is None else lmap
        kl = {q["key"] for q in (priv_qs or ()) if q.get("jobs") and any(x.get("gang") for x in q["jobs"])}
        v = shared_room(S, S["jobs"] + list(book), now, cut, wait, nrun=len(S["jobs"]), model=self.model(), _live_map=lm, ext_reg=er, keep_lanes=kl or None, card_cap=card_cap, card_cap_until=card_cap_until)
        if priv_qs:
            rbl = {}
            for jidx, pos_i in enumerate(lm[:v["nrun"]]):
                y = S["jobs"][pos_i]
                rbl.setdefault(y.get("lane") or y["key"], []).append(jidx)
            # 私有车道在联合推演中会匿名重编号。仅保留可能接管预约的行名，并把预约键映射到同一车道。
            repairs = v.get("repairs") or {}
            if repairs:
                priv_refs = set(priv_refs or ()) | {(h["project"], n) for h in repairs.values() for n in h["names"]}
                for i, q in enumerate(_priv_lanes(priv_qs)):
                    for h in repairs.values():
                        if h["lane"] == q["key"]:
                            h["priv_i"] = i
            pv = _pack_priv(priv_qs, rbl, model=self.model(), ref_names=priv_refs, live_ram=live_ram)
            if pv:
                v["priv"] = pv
        return v

    def shared_backlog(self, now, shl, shq, speers, base, book, owner_extra, ends, on_dep, waits,
                       pol=None, focus=None, use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None, reasons=None, live_out=None, ext_reg=None, reg_lanes=(), priv_qs=None, priv_out=None, card_cap=None, card_cap_until=None, prev_place=None, fc=None):
        """算力池共享清单积压快照与推演（#671/#920）。"""
        sim = _SimInputs(now, base, priv_qs or [], focus, cut=self.cutoff(), pol=pol, owner_extra=owner_extra,
                         cuse=cuse, dead_deps=dead_deps, live_ram=live_ram, card_cap=card_cap,
                         card_cap_until=card_cap_until, ext_reg=ext_reg, ends=dict(ends))
        bl = _backlog_base(sim, use, peer_wait)
        _, result = self._main_backlog(sim, bl, shl, shq, speers, book, waits, reg_lanes, peer_runs,
                                       live_out, fc, on_dep=on_dep, reasons=reasons,
                                       priv_out=priv_out, prev_place=prev_place)
        return result

    @staticmethod
    def _shared_wait(shl, book, waits):
        # 只为确实依赖共享任务的本机预订展开上游，避免给整条共享长链构造传递闭包。
        local = {(e["project"], e["name"]): {(p, n) for p, n, _ in waits.get((e["key"], e["name"])) or ()} for e in book}
        if not any(local.values()):
            return {}
        up = {(q["project"], x["name"]): {(p, n) for p, n, _ in _DP.dep_keys(x, q["project"])} for q in shl.values() for x in q["jobs"]}
        blog = set(up)
        if not any(ds & blog for ds in local.values()):
            return {}
        up.update(local)
        wait = {}
        for k, ds in local.items():
            if not ds or k in blog:
                continue
            seen, stack = set(), list(ds)
            while stack:
                _check_budget()
                d = stack.pop()
                if d not in seen:
                    seen.add(d)
                    stack.extend(up.get(d, ()))
            shared = seen & blog
            if shared:
                wait[k] = sorted([p, n] for p, n in shared)
        return wait

    def _private_refs(self, shl, priv_qs, dead_deps):
        if not priv_qs:
            return set()
        refs: Set[Tuple[str, str]] = set(dead_deps or ())
        for q in list(shl.values()) + list(priv_qs):
            for x in q.get("jobs") or ():
                refs.update((p, n) for p, n, _ in _DP.dep_keys(x, q.get("project")))
        lanes = [ln for _, _, _, ln in (getattr(self, "dep_lanes", None) or ())] or [
            x[3] for x in (getattr(self, "peer_todo", None) or ())]
        for lane in lanes:
            for key in ("deps", "deps_any"):
                for deps in (lane.get(key) or {}).values():
                    refs.update((d[0], d[1]) for d in deps or () if len(d) >= 2)
        return refs

    def _local_room(self, sim, book, reg_lanes, wait, priv_refs, own_map=None):
        return self._make_room(sim.snap, book, sim.now, sim.cut, sim.owner_extra, wait,
                               _norm_ext_reg(sim.ext_reg, bool(reg_lanes)), own_map, priv_qs=sim.queues,
                               priv_refs=priv_refs, card_cap=sim.card_cap, card_cap_until=sim.card_cap_until,
                               live_ram=sim.live_ram)

    def _backlog_views(self, view, shq, speers, now, pol, fc):
        if view and pol and pol.get("own"):
            view["owners"] = pol["own"]
        for k, v in shq.items():
            if view and v.get("forward"):
                view.setdefault("joint_lanes", {})[k] = v["forward"]
        if fc is not None:
            views = dict(fc.views)
        else:
            peers = dict.fromkeys(h for ps in speers.values() for h in ps if h != self.host)
            views = {h: self._peer_room_fallback(h, peer_room(self.peer_st[h]), now, pol) for h in peers}
        views[self.host] = view
        init_holds = {}
        for h_k, item in _pool_reservations(self.host, self.pool_holds, self.peer_st, views):
            init_holds.setdefault(item, []).append(h_k)
        return views, init_holds or None

    def _probe_next(self, now, lane, view, running):
        # 反馈只在本轮内复用。清单和策略已冻结，单机限额还受在跑行改期影响。
        work = _forecast_work.get()
        cache = getattr(self, "_next_cache", None)
        if work and "tail" in work:
            cache = work.setdefault("next_cache", cache)
        if cache is None:
            return backlog_next(now, lane, view, running, host=self.host)
        active = tuple((y["project"], y["name"], _rel_t1(y)) for y in running)
        old = cache.get(lane["key"])
        if old and old[0] == view and old[1] == active:
            return old[2]
        if work and work.get("tail_only"):
            return None
        start = _time.monotonic()
        try:
            result = backlog_next(now, lane, view, running, host=self.host)
        finally:
            if work is not None:
                work["next_s"] = work.get("next_s", 0) + (_time.monotonic() - start)
        cache[lane["key"]] = view, active, result
        return result

    def _backlog_lists(self, now, shl, shq, speers, base, views, reg_lanes):
        view = views[self.host]
        lists = []
        for k, x in shl.items():
            v = shq[k]
            own_run = [y for y in base["jobs"] if (y.get("lane") or y["key"]) == k]
            v["next"] = self._probe_next(now, x, view, own_run) if v["take"] else None
            if not (v["fc"] and x["jobs"]):
                continue
            hosts = [h for h, p in speers[k].items() if h != self.host and (
                p.get("take") or (((views.get(h) or {}).get("ext_reg") or [0, (), 0, 0, 0])[4] and self._peer_reg_ok(h, x["project"], v["pool"]))
            )] + ([self.host] if (v["take"] or k in reg_lanes) else [])
            run = [(y["project"], y["name"], _rel_t1(y), 0.0 if y.get("hold") else float(y.get("cards") or 0.0), bool(y.get("est_end") or y.get("timeout_risk")))
                   for y in own_run] + list(x["ext"] or ())
            run_hosts = [self.host] * len(own_run) + list(x.get("ext_hosts") or ())
            lists.append(dict(x, hosts=hosts, run=run, run_hosts=run_hosts, pk=v["pk"]))
        return lists

    def _pool_inputs(self, sim, bl, speers, fc):
        extra = fc.fair_share["extra"] if fc is not None else _backlog_share(self, sim.now, sim.pol, speers)
        if not extra:
            return bl
        if "pools" in extra:
            if "local_base" in extra:
                use, cuse = extra["local_base"]
                runs = [row for row in bl.peer_runs or () if len(row) <= 13]
                bl = replace(bl, use=use, cuse=_S.usage_cuse(runs, sim.now, sim.pol["hl"], cuse), peer_runs=runs)
            return replace(bl, host_pool=extra["host_pool"], pools=extra["pools"])
        pol = extra["pol"]
        runs = list(extra["runs"]) + list(extra["fallback"]) + _live_runs(sim.snap, sim.now, pol)
        cuse = _S.usage_cuse(runs, sim.now, pol["hl"], extra["cuse"], contended=False) if bl.cuse is not None else None
        wait = set(bl.peer_wait) | extra["wait"] if bl.peer_wait is not None else None
        return replace(bl, pol=pol, use=extra["use"], cuse=cuse, peer_runs=runs, peer_wait=wait)

    def _solve_backlog(self, now, bl: _BacklogInputs, **outputs):
        return backlog_sched(now=now, lists=bl.lists, views=bl.views, ends=bl.ends, dead=self.dead,
                             pol=bl.pol, focus=bl.focus, use=bl.use, cuse=bl.cuse, peer_runs=bl.peer_runs,
                             peer_wait=bl.peer_wait, dead_deps=bl.dead_deps, live_ram=bl.live_ram, syncing=bl.syncing,
                             init_holds=bl.init_holds, host_pool=bl.host_pool, pools=bl.pools, **outputs)

    def _feedback(self, now, bl, live, marks, on_dep, reasons, priv_out, prev_place):
        # 本轮清单、策略和原计划已冻结。待排行的上遍排期会被依赖窗口清空。
        # 未提供死依赖闭包时仍要用原始终态推导，不能提前清空。
        ends = bl.ends.copy()
        if bl.dead_deps is not None:
            _clear_pending(bl.lists, ends)
        key = replace(bl, ends={k: (type(v), v) for k, v in ends.items()}), on_dep.copy(), reasons.copy()
        last = getattr(self, "_feedback_cache", None)
        if last and key == last[0]:
            _, result, saved, horizon = last
            for dst, src in zip((live, on_dep, reasons, priv_out, self.peer_out), saved):
                dst.update(src)
            marks["horizon_covered_s"] = horizon
            return result
        result = self._solve_backlog(now, bl, live_out=live, priv_host=self.host, peer_out=self.peer_out,
                                     on_dep=on_dep, reasons=reasons, priv_out=priv_out, prev_place=prev_place, marks=marks)
        if not marks["partial"]:
            self._feedback_cache = key, result, (live, on_dep, reasons, priv_out, self.peer_out), marks["horizon_covered_s"]
        return result

    def _main_backlog(self, sim, bl, shl, shq, speers, book, waits, reg_lanes, peer_runs, live_out, fc, **outputs):
        wait = self._shared_wait(shl, book, waits)
        refs = self._private_refs(shl, sim.queues, sim.dead_deps)
        own_map = []
        self.shv = self._local_room(sim, book, reg_lanes, wait, refs, own_map)
        views, holds = self._backlog_views(self.shv, shq, speers, sim.now, sim.pol, fc)
        lists = self._backlog_lists(sim.now, shl, shq, speers, sim.snap, views, reg_lanes)
        bl = replace(bl, lists=lists, views=views, ends=sim.ends, wait=wait, priv_refs=refs,
                     init_holds=holds, peer_runs=peer_runs)
        bl = self._pool_inputs(sim, bl, speers, fc)
        self.peer_out = {}
        if not lists:
            return bl, ([], {})
        bl_live = {} if live_out is not None else None
        if "marks" in outputs and _R.enabled.get():
            res = self._feedback(sim.now, bl, bl_live, **outputs)
        else:
            res = self._solve_backlog(sim.now, bl, live_out=bl_live, priv_host=self.host, peer_out=self.peer_out, **outputs)
        if bl_live and live_out is not None:
            for kk, adj in bl_live.items():
                if len(kk) == 2 and kk[0] == self.host and 0 <= kk[1] < len(own_map):
                    live_out[own_map[kk[1]]] = adj
        return bl, res

    def par_more(self, full, S0, now, spare, hot):
        """调 par 提示（#671 PR3）：并行窗口占满清单此刻各还能再放几行 {队列 key: 行数}（详述见 docs/worker.md）。"""
        S = dict(S0, jobs=list(S0["jobs"]), holds=dict(S0.get("holds") or {}), gholds=dict(S0.get("gholds") or {}), cut=self.cutoff())   # S0 是 snapshot 加这一轮的 gp
        solo = {}
        items = [{"k": k, "q": full[k], "left": self.par_rows(full[k])}
                 for k in sorted(full, key=lambda k: (full[k]["since"], k))]
        out = {k: 0 for k in full}
        bad = set()

        def step(item, cur_t, _push):
            k, q = item["k"], item["q"]
            while item["left"]:
                _check_budget()
                x = item["left"].pop(0)
                hint = _S.is_hint_src(x["src" if x["ngpu"] > 0 else "ram_src"])
                al = _S.solo_cards(S, x, hint, q["allowed"] if x["ngpu"] <= 0 else [i for i in spare if q["allowed"] is None or i in q["allowed"]], solo)
                if (x["ngpu"] <= 0 and hot) or al == []:
                    continue
                sk = (spec_key(x), k if q.get("per_host") else None, q["project"], None if al is None else tuple(al))
                if sk in bad:
                    continue
                y = dict(x, key=_Q.run_key(q, x["name"]), lane=k, project=q["project"], shared=q.get("shared"), per_host=q.get("per_host"), allowed=al)
                cs, _, _ = _S.place(y, S, cur_t)
                if cs is None:
                    bad.add(sk)
                    continue
                S["jobs"].append(_S.acct_job(y, cs, cur_t, None, S["cpu_cap"], _S.snap_ngpus(S)))
                if hint:
                    _S.solo_note(solo, x, cs, x["name"])
                out[k] += 1
                return True
            return False

        _P.event_sched(now, items, step, end=now)
        return out

    def par_hints(self, now, full, more, shq, speers, out, rerun):
        """调 par 提示汇总与重推收益校验（写进 plan.lanes[].more，详述见 docs/worker.md，#671 PR3）。"""
        hints = {}
        for k, q in full.items():
            if k in shq:
                if not shq[k]["fc"]:
                    continue
                hs = {h: p["more"] for h, p in speers[k].items() if h != self.host and p.get("take") and p.get("more")}
            else:
                hs = {}
            if more.get(k):
                hs[self.host] = more[k]
            if q.get("per_host"):
                limit, used = q["per_host"], q.get("claimed", {})
                hs = {h: min(n, limit - used.get(h, 0)) for h, n in hs.items()
                      if None not in used and not _P.per_host_full(limit, used.get(h, 0))}
            if hs:
                n = min(_C.PAR_MAX, q["par"] + min(sum(hs.values()), len(self.par_rows(q))))
                if n > q["par"]:
                    hints[k] = {"par": q["par"], "n": n, "left": len(q["jobs"]), "hosts": hs}
        if not hints:
            return {}
        o2 = rerun({k: h["n"] for k, h in hints.items()})
        # 仅记录本机重推当场多放的单卡行。看板再核原计划占卡与并行窗口。
        idx = {g["uuid"]: g["i"] for g in getattr(self, "info", {}).get("gpus") or ()}
        starts = {}
        for e in o2:
            k = e.get("lane")
            if k in hints and k not in shq and e["t0"] == now and len(e["gpus"]) == 1 and e.get("t1"):
                u = e["gpus"][0]
                if u in idx:
                    starts.setdefault(k, []).append([idx[u], round(e["t1"])])
        dd = getattr(self, "dead_deps", None) or ()
        for k, h in list(hints.items()):
            fq = full[k]
            n_live = sum(1 for x in fq["jobs"] if not ((fq.get("par") or 1) > 1 and (fq["project"], x["name"]) in dd))
            n_chk = n_live or len(fq["jobs"])
            a, b = lane_end(out, k, n_chk), lane_end(o2, k, n_chk)
            if a is not None and b is not None and a - b < _C.PAR_GAIN_MIN_S:
                del hints[k]
                continue
            h.update({"from": a and round(a), "to": b and round(b)})
            if a and b and k in starts:
                h["extra"] = starts[k]
        return hints

    @staticmethod
    def _forecast_apply_bl_adj(sim_run, out, bl_adj):
        """将共享积压 PS 调整写回本机在跑与计划行副本，返回 (sim_run, next_bl_ext)。"""
        s_jobs, n_run, next_bl_ext = list(sim_run["jobs"]), len(sim_run["jobs"]), {}
        for pos_i, (new_t1, new_vt, *clock) in bl_adj.items():
            if pos_i < n_run:
                ly = dict(s_jobs[pos_i], **(clock[0] if clock else {}))
                if ly.get("t1") is not None:
                    ly["t1"] = new_t1
                elif ly.get("est_t1") is not None:
                    ly["est_t1"] = new_t1
                if new_vt is not None and ly.get("reclaim"):
                    ly["reclaim"] = [[new_vt, ev[1], ev[2]] if ev[1] == "vram" else list(ev) for ev in ly["reclaim"]]
                s_jobs[pos_i] = ly
                next_bl_ext[(ly["key"], ly["name"])] = (new_t1, new_vt, *clock)
            elif pos_i - n_run < len(out):
                eo = out[pos_i - n_run]
                eo.update(clock[0] if clock else {}, t1=new_t1)
                next_bl_ext[(eo["key"], eo["name"])] = (new_t1, new_vt, *clock)
        return dict(sim_run, jobs=s_jobs), next_bl_ext

    def _rebuild_backlog(self, bl, sim, book, reg_lanes, out, rebuild=True):
        views = bl.views
        if rebuild:
            views = dict(views)
            views[self.host] = self._local_room(sim, book, reg_lanes, bl.wait, bl.priv_refs)
        ends = dict(bl.ends)
        _add_ends(ends, sim.snap["jobs"], out)
        return replace(bl, views=views, ends=ends)

    def _private_rows(self, out, stuck, qs, priv, partial=False):
        if not priv and not partial:
            return out
        return _apply_priv_out(out, stuck, qs, priv, {g["i"]: g["uuid"] for g in self.info.get("gpus") or ()})

    def _hi_inputs(self, sim, bl, base_ends):
        now = sim.now
        jobs = _hi_jobs(now, sim.snap["jobs"])
        reg = _hi_ext_reg(sim.snap, sim.ext_reg, now, sim.cut) if sim.ext_reg else None
        ends = dict(base_ends)
        ends.update(((y["project"], y["name"]), _dep_time(y)) for y in jobs)
        views = {h: _hi_view(now, v) for h, v in bl.views.items()
                 if bl.lists and h != self.host and isinstance(v, dict)}
        lists = [dict(q, run=[(x[0], x[1], _hi_time(now, x[2]), x[3], x[4]) if _uncertain_run(x, now) else x
                              for x in q.get("run") or ()]) for q in bl.lists]
        return (replace(sim, snap=dict(sim.snap, jobs=jobs), ext_reg=reg, ends=ends),
                replace(bl, lists=lists, views=views))

    def _hi_passes(self, sim, bl, reg_lanes, run_local, rebuild, count, t_go):
        local, times, stuck = {}, {}, {}
        for i in range(count):
            step = replace(sim, ends={**sim.ends, **local})
            out, stuck, book, live, shared = [], {}, [], [], []
            if run_local:
                out, stuck = _simulate(step, book=book, live_out=live)
            jobs = live or sim.snap["jobs"]
            times = _lane_times(jobs, out)
            if bl.lists and _time.monotonic() - t_go < _C.FORECAST_BUDGET_S * 0.75:
                step = replace(step, snap=dict(sim.snap, jobs=jobs))
                inputs = self._rebuild_backlog(replace(bl, ends=step.ends), step, book, reg_lanes, out, rebuild)
                priv = {}
                shared, blocked = self._solve_backlog(sim.now, inputs, priv_out=priv, priv_host=self.host)
                if priv:
                    out = self._private_rows(out, stuck, sim.queues, priv)
                    times = _lane_times(jobs, out)
                for q in bl.lists:
                    times.setdefault(q["key"], []).extend(x[2] for x in q["run"])
                _lane_times((), shared, times)
                stuck.update(blocked)
            if i + 1 >= count or _time.monotonic() - t_go >= _C.FORECAST_BUDGET_S * 0.75:
                break
            nxt = {(e["project"], e["name"]): _dep_time(e) for e in out + shared}
            if nxt == local:
                break
            local = nxt
        return times, stuck

    def _calc_eta_hi(self, sim, bl, t_go, over, base_ends, waits, sim_run, out, stuck, reg_lanes):
        if over or _time.monotonic() - t_go > _C.FORECAST_BUDGET_S * 0.5:
            return {}
        now = sim.now
        uncertain = bool(sim.ext_reg or any(_uncertain_job(y, now) for y in sim.snap["jobs"]))
        if not (uncertain or any(isinstance(v, dict) and (v.get("ext_reg") or v.get("est_t1")) for v in bl.views.values())
                or any(_uncertain_run(x, now) for q in bl.lists for x in q.get("run") or ())):
            return {}
        times = _lane_times(sim_run["jobs"], out)
        for q in bl.lists:
            times.setdefault(q["key"], []).extend(x[2] for x in q.get("run") or ())
        base_end = {k: max(float(x) for x in ts) for k, ts in times.items() if k not in stuck and ts and all(_fin(x) for x in ts)}
        if not base_end:
            return {}
        hi, backlog = self._hi_inputs(sim, bl, base_ends)
        hi_by, stuck_hi = self._hi_passes(
            hi, backlog, reg_lanes, run_local=bool(sim.queues or (bl.lists and uncertain)),
            rebuild=isinstance(bl.views.get(self.host), dict), count=3 if waits else 1, t_go=t_go)
        return _eta_bounds(now, sim.ext_reg, bl.views, base_end, hi_by, stuck_hi)

    def plan_lanes(self, run, out, stuck, info, waits, on_dep=None, more=None, reasons=None, eta_hi=None, covered=None):
        """推演结果（simulate 的排上的与排不上的，加开始时在跑的 run）→ 状态里 plan 的车道 [{root, queue, project, kind, jobs, stuck, stuck_dep, more, eta_reasons, eta_hi}]。"""
        idx = {g["uuid"]: g["i"] for g in self.info.get("gpus") or []}
        lanes, rel_ts = {}, {}
        for e in [dict(x, run=True) for x in run] + out:
            _check_budget()
            lk = e.get("lane") or e["key"]
            rel_ts.setdefault(lk, []).append(_rel_t1(e))
            ln = lanes.setdefault(lk, dict(info[lk], jobs=[], stuck=None, stuck_dep=None))
            x = {**_run_fields(e), "name": e["name"], "t0": round(e["t0"]), "t1": e["t1"] and round(e["t1"]),
                 "gpus": [u if _iint(u) else idx.get(u) for u in e["gpus"]],
                 **(dict(_P.run_identity(e), run=True) if e.get("run") else {"after": e["after"]} if e.get("after") else {}),
                 **({"est_end": True, "est_t1": round(e["est_t1"])} if e.get("est_end") and _fin(e.get("est_t1")) else {}),
                 **({"est_overrun": True} if e.get("est_overrun") else {}),
                 **({"host": e["host"]} if e.get("host") else {}),
                 **({"gpu_n": e["gpu_n"]} if not e.get("run") and e.get("gpu_n") is not None else {}),
                 **({"excl": e["excl"]} if e.get("excl") else {"share_gpu": True} if e.get("share_gpu") else {}),
                 **({"gang": e["gang"]} if e.get("gang") else {})}     # 成组的组名：同组的在各台的推演里一起开跑
            if covered is not None and e["t1"] is not None and e["t1"] > covered:
                x["partial_end"] = True
            wf = waits.get((e["key"], e["name"]))
            if wf:
                x["deps"] = [[p, n] + (["any"] if a else []) for p, n, a in wf]     # 它写的依赖（看板画依赖连线、占位任务的时长依据）
                left = [d for d, k in zip(x["deps"], wf) if not self.dep_met(k)]
                if left:
                    x["wait"] = left        # 其中此刻还没满足的（写“等 X、Y 跑完”只用它；都满足了不带，#587）
            ln["jobs"].append(x)
        for k, why in stuck.items():
            ln = lanes.setdefault(k, dict(info[k], jobs=[], stuck=None, stuck_dep=None))
            ln["stuck"], ln["stuck_dep"] = why, (on_dep or {}).get(k)
        for k, h in (more or {}).items():
            lanes.setdefault(k, dict(info[k], jobs=[], stuck=None, stuck_dep=None))["more"] = h
        for k, rs in (reasons or {}).items():
            if rs:
                lanes.setdefault(k, dict(info[k], jobs=[], stuck=None, stuck_dep=None))["eta_reasons"] = rs
        for k, hi in (eta_hi or {}).items():
            if k in stuck or k not in lanes:
                continue
            ts = rel_ts.get(k) or ()
            if ts and all(_fin(x) for x in ts):
                eh = _P.clean_eta_hi(hi, max(ts))
                if eh is not None:
                    lanes[k]["eta_hi"] = eh
        return list(lanes.values())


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
            marks["horizon_covered_s"] = max(0, covered - now)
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
            covered = max(covered, fc.as_of)
            meta["horizon_covered_s"] = covered - fc.as_of
        meta.update(exact_until=meta["horizon_end"] if covered is None else covered,
                    precision=dict(near="exact", near_complete=covered is None or covered > fc.as_of), aggregate_complete=meta["complete"])
        revisions = {h: (fc.policy if h == fc.host else fc.hosts[h]).get("job_limit_revision") for h in inputs if h in fc.hosts}
        if any(revisions.values()):
            meta["job_limits"] = revisions
        meta["plan_version"] = _PV.digest([meta["plan_version"], revisions, meta["exact_until"]])
        return dict(plan_meta=meta, plan_index=index, plan_peers=peers,
                    plan_key=_FrozenDict(fc.key, plan_refs=tuple(refs)))
