"""推演：单机事件推进。"""
from .. import common as _C, crash as _CR, deps as _DP, pure as _P, queue as _Q, runtime as _RT, sched as _S
from ..pure import _rel_t1
from .base import (
    RESERVE_REUSE, _apply_sim_gates, _cap_sub, _check_budget, _eff_card_cap, _near_place, _refresh_parallel,
    _sticky_release,
)
from .fluid import _SimBulk
from .rate import (
    _bind_limits, _cut_bar_retry, _future_row, _prefer_cards, _ps_job_meta, _ps_launch_hook, _ps_needs_clock,
    _ps_recalc, _run_clock, dur_on,
)
from .snapshot import _apply_ext_reg
from .windows import _stuck_reason
from .base import FLUID_ENABLED  # noqa: F401
from .windows import _DepWindows, _LaneWindow  # noqa: F401


class _SimRunner(_SimBulk):
    """单机混合推演状态机（近景精确 DES + 远景流体批聚合，#920）。"""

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

    def _launch(self, r, cs):
        S, t, book = self.S, self.t, self.book
        window = self.deps.lanes[r["lane"]]
        dk = window.dk[r["_i"]]
        d = dur_on(r, S, cs, cache=self.ps_cache)
        end = _DP.dep_end(dk, t, self.ends, self.dead) if r["hold"] and dk else t + d * 60 if d is not None else None
        e = _future_row(r, t, end, cs, r["project"], key=r["key"], lane=r["lane"], _i=r["_i"],
                        after=self.freed if t > r["since"] else (), **({"gang": r["gang"]} if r.get("gang") else {}))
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
        _ps_launch_hook(yj, r, cs, S["jobs"], t, e["t1"], None, self.ps_cache, self._sync_ps_sim, self.card_runs)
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
        dyn = _S.gpu_dyn_reserve(S, self.rest, t, check=self._check_dyn) if _S.needs_cpu_yield(r) else 0.0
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
            _ps_recalc(S["jobs"], cur_t, d_now, cache=self.ps_cache, on_update=self._sync_ps_sim, index=self.card_runs)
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
