"""推演：单机事件推进。"""
from .. import common as _C, crash as _CR, pure as _P, sched as _S
from ..pure import _rel_t1
from .base import (
    RESERVE_REUSE, _apply_sim_gates, _cap_sub, _check_budget, _eff_card_cap, _near_place, _sticky_release, ext_paused,
)
from .fluid import _SimBulk
from .rate import (
    _cut_bar_retry, _prefer_cards, _ps_needs_clock,
    dur_on,
)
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

    def _eff_card_cap(self, S_probe, cur_t):
        return _eff_card_cap(S_probe["jobs"], self.card_cap, self.cap_until, self.cap_init_lanes, cur_t)

    def _check_dyn(self, cand, S_probe):
        if ext_paused(S_probe.get("_ext_reg"), self.t):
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
        if ext_paused(S.get("_ext_reg"), t):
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
            contended = self._is_contended_at(t, reqs) if self.cuse0 is not None else None
            rej = _S.admit(reqs, self.focus, self.pol, self._used(), t, self._place, self._shadow,
                           before=lambda r, rest: setattr(self, "rest", rest), holds=S["holds"], forecast=True,
                           cuse=self._cused(contended) if self.cuse0 is not None else None, contended=contended)
            self.last.update({r["lane"]: why for r, why, _ in rej})
            if rej and S["par_t"]:
                for lane in {r["lane"] for r, _, _ in rej if r["ngpu"]}:
                    if lane in S["par_t"]:
                        push(S["par_t"][lane] + _C.PAR_STEP_S)
            if self.reasons is not None and rej:
                cont_r = contended if self.cuse0 is not None else self._is_contended_at(t, reqs)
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
                tj = self._fluid_step(rej, push)
                return tj if tj is not None else True
            self._release_done(t)

    def run(self):
        hit_end = _P.event_clock(self.now, self._tick, self._initial_events(), self.now + self.horizon)
        return self._build_result(hit_end)


def simulate(*args, **kwargs):
    """单机离散事件推演：按 admit / place 规则从 now 推进至排完或 now+horizon（含 PS 拼卡动态加减速、UTIL_FULL 吃满门控、外部占用统计回归与稳态资源回收事件，详述见 docs/scheduler.md）。
    返回 (排上列表, 排不上原因字典)。"""
    return _SimRunner(*args, **kwargs).run()
