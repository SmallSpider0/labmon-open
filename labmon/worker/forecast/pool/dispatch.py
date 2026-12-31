"""推演：候选窗口、资源推进与发车。"""
import heapq
from itertools import groupby
from .. import frontier as _F, wake as _W
from ... import common as _C, crash as _CR, pure as _P, queue as _Q, sched as _S
from ...pure import _fin, _rel_t1
from ..base import _check_budget, _refresh_parallel, spec_key
from ..rate import (
    _bind_limits, _future_row, _natural_end, _ps_factor, _ps_init_job, _ps_job_meta, _ps_launch_hook, _ps_needs_clock,
    _ps_recalc, _run_clock,
)
from .placement import _Placement


def _split_done(jobs, t):
    active, done = [], []
    for y in jobs:
        end = _rel_t1(y)
        (done if end is not None and end <= t else active).append(y)
    return active, done


class _Dispatch(_Placement):
    prune: bool

    def _index_heads(self, cands):
        """同项目、同等待归属只取最早行，平手按清单键。"""
        for c in cands:
            s, p = c["s"], c["project"]
            L = s["L"]
            wait = L.get("wait_pools", {}).get(c["name"]) if L.get("joint") else False
            key = p, wait
            c["bucket"] = key
            c["fair"] = self.fair.setdefault(p, 0)
            heapq.heappush(self.windows.setdefault(key, []), (c["since"], s["order"], c))

    def _heads(self, t, push):
        self._index_heads(self._collect_cands(t, push, self.wake.pop(t, ())))
        return [c for _, c in sorted(heap[0][1:] for heap in self.windows.values() if heap)]

    def _pop_head(self, best, end):
        heapq.heappop(self.windows[best["bucket"]])
        s = best["s"]
        s["r_fair"] += self.fair[best["project"]] - best["fair"]
        if s["left"]:
            self.wake.setdefault(end, []).append(s)

    def _refill_priv(self, s, need, *, extend=False):
        ch = s.get("chunks")
        if not ch:
            return
        L, cpos, par_l = s["L"], s["cpos"], s["L"].get("par") or 1
        # 私有车道只有一台执行机，整块限时不合格时直接跳过，不按折叠计数展开。
        rule = self.H[L["hosts"][0]].S["pol"] if self.has_limits and par_l > 1 else None
        if not extend:
            need = min(need, _C.PAR_MAX)
        while len(s["left"]) < need and cpos < len(ch):
            _check_budget()
            blk = ch[cpos]
            rem, base, oi, nm_o, rs_o, zsp = blk
            nm = nm_o if nm_o else "_p%d_%d" % (L["_priv_pi"], oi + 1)
            r = dict(base, name=nm, _orig_i=oi, **({"_zsp": zsp} if zsp > 1 else {}))
            if rule and _P.job_block(rule, r, L["project"], L):
                s["limited"] = True
                cpos += 1
                continue
            L["jobs"].append(r)
            self.deps.add(L, r)
            if not s["window"].frontier:
                s["sk"].append(spec_key(r))
            if rs_o is not None:
                if s["base_rs"] is None:
                    s["base_rs"] = {}
                s["base_rs"][nm] = rs_o
            if rem <= 1:
                cpos += 1
            else:
                blk[0], blk[2] = rem - 1, oi + 1
        s["cpos"] = cpos
        if cpos >= len(ch):
            s["chunks"] = None

    def _keep_going(self, cur_t):
        if any(self._hl(s) for s in self.st if not s["L"].get("_priv")):
            return True
        if any(self._hl(s) for s in self.st if s["L"].get("_priv") and s["L"]["hosts"][0] in self.private):
            return True
        if any((x[2] is None or x[2] > cur_t) for s in self.st if not s["L"].get("_priv") for x in s["run"]) and any(self._hl(s) for s in self.st if s["L"].get("_priv")):
            return True
        return any(_ps_needs_clock(V.jobs, cur_t, V.own) or _ps_needs_clock(V.own, cur_t, V.jobs) for V in self.H.values())

    def _windows(self, s, par, cap, t):
        """每种执行策略独立取窗，最终仍共用清单并发。"""
        window, run = s["window"], s["run"]
        front, lane = window.frontier, s["L"]
        if not self.has_limits:
            if front:
                return front.pick(window, par, cap, None, None, ()), None
            return _Q.pick_window_indices(s["left"], lane["jobs"], lane["project"], par, cap)[0], None
        groups = _F.policy_groups(self, s)
        if front:
            active_rows = run.at(t)
            front.running_generation = running = run.generation
        else:
            running = active_rows = tuple((x[1], x[3]) for x in run if x[2] is None or x[2] > t)
        stamp = (window.version, par, cap, running, groups)
        if s.get("window_stamp") != stamp:
            s["window_result"] = _F.pool_choices(self, window, par, cap, groups, active_rows)
            s["window_stamp"] = stamp
        return s["window_result"]

    def _filled_window(self, s, par, cap, t):
        win, choices = self._windows(s, par, cap, t)
        # 被试跑挡住的行保留原位。按倍数补窗，长前缀只需线性总扫描量。
        while self.has_limits and s.get("chunks") and par > 1 and len(win) < cap:
            self._refill_priv(s, max(par, 2 * len(s["left"])), extend=True)
            win, choices = self._windows(s, par, cap, t)
        return win, choices

    def _collect_cands(self, t, push, lanes=None):
        self.deps.advance(t)
        cands = []
        for s in self.st if lanes is None else lanes:
            L = s["L"]
            par_l = L.get("par") or 1
            if s.get("chunks"):
                self._refill_priv(s, par_l)
            if not s["left"] or not s["hosts"]:
                continue
            gu, ew, eg, ege = self._pgate(L, t)
            if gu is not None and t < gu and (ew or eg or ege) and self._hl(s):
                push(gu)
            win_par = par_l if (ege and ew is not None) else (ew or par_l)
            nrun = len(s["run"].at(t)) if s["window"].frontier else sum(1 for x in s["run"] if x[2] is None or x[2] > t)
            win, choices = self._filled_window(s, par_l, win_par - nrun, t)
            if win and L.get("per_host"):
                hosts = self._quota_hosts(s, t, s["hosts"])
                choices = {i: [h for h in hosts if choices is None or h in choices[i]] for i in win}
                win = [i for i in win if choices[i]]
            if win:
                s["blocked"] = s["late_blocked"] = s["gang"] = None
            self._window_candidates(cands, s, win, choices, t, push)
        self.deps.schedule(push)
        self.init_done = True
        if self.marks is not None:
            self.marks["max_candidates"] = max(self.marks["max_candidates"], len(cands))
        return cands

    def _candidate_time(self, s, i, r, dk, t, push):
        base_rs = s["base_rs"]
        rs = s["row_since"].get(i)
        if rs is None:
            if base_rs is not None:
                rs = base_rs.pop(r["name"], t)
            else:
                rs = s["since"] if not self.init_done else t
            s["row_since"][i] = rs
        d = self.deps.ready_at(s["window"], i, rs)
        if dk and d is None:
            s["blocked"] = i if s["blocked"] is None else s["blocked"]
            return
        if r.get("gang"):
            s["gang"] = i if s["gang"] is None else s["gang"]
            return
        if d is not None and d > t:
            if d > self.now + self.horizon:
                s["late_blocked"] = i if s["late_blocked"] is None else s["late_blocked"]
            push(d)
            return
        eff_since = max(rs, d) if d is not None else rs
        s["row_since"][i] = eff_since
        return d, eff_since

    @staticmethod
    def _reusable(s, front):
        return front and not s["L"].get("_priv") and s["window"].par > 1

    def _window_candidates(self, cands, s, win, choices, t, push):
        front = s["window"].frontier
        if front and front.selected is win and len(front.candidates) == len(win):
            cands.extend(front.candidates.values())
            return
        self._append_window(cands, s, win, choices, t, push)
        if front:
            front.selected = win

    def _append_window(self, cands, s, win, choices, t, push):
        L, front = s["L"], s["window"].frontier
        reuse = self._reusable(s, front)
        old = front.candidates if reuse else {}
        current = {}
        for i in win:
            eligible = choices[i] if choices is not None else None
            if i in old and old[i]["eligible"] == eligible:
                current[i] = old[i]
                cands.append(old[i])
                continue
            r, dk = L["jobs"][i], s["dk"][i]
            if r.get("miss_hosts"):
                eligible = [h for h in eligible or s["hosts"] if h not in r["miss_hosts"]]
            if eligible == []:
                continue
            ready = self._candidate_time(s, i, r, dk, t, push)
            if ready is None:
                continue
            d, eff_since = ready
            c = {"s": s, "eligible": eligible, "i": i, "r": r, "d": d, "dk": dk, "project": L["project"],
                 "name": r["name"], "hold": r["hold"], "no_hold": r.get("no_hold"), "ngpu": r["ngpu"],
                 "excl": r["excl"], "share_gpu": r.get("share_gpu"), "since": eff_since, "lkey": L["key"],
                 "_priv": L.get("_priv")}
            c["_identity"] = _S.forecast_identity(c)
            if reuse and not r.get("miss_hosts"):
                c["_job"] = self._cand_job(s, r, t)
                c["_job"]["_limits"] = {}
                _W.prepare(c, self.H)
                current[i] = c
            cands.append(c)
        if front:
            front.candidates = current

    def _advance_lanes(self, t):
        if self.first_tick:
            self.first_tick = False
            return None
        # 跳步已结账到 prev_t，主机事件仍从跳步起点算。
        pt_ev = self.prev_t if self.fluid_from is None else self.fluid_from
        self.fluid_from = None
        for book in self.books.values():
            book.advance(self.prev_t, t, book.prev_contended)
        if t > pt_ev:
            for s in self.wake.get(t, ()) if self.indexed else self.st:
                s["run"][:] = [x for x in s["run"] if x[2] is None or x[2] >= t]
        return pt_ev

    @staticmethod
    def _release_host(V, pt_ev, t):
        V.jobs, done_v = _split_done(V.jobs, t)
        dirty = {u for y in done_v if not y.get("hold") for u in (y.get("gpus") or ())}
        ch_j, vr_j = _S.apply_reclaims(V.jobs, t)
        own_act = []
        for y in V.own if t < V.expired else ():
            rt1, t0_y = _rel_t1(y), y.get("t0")
            if (t0_y is None or t0_y <= t) and (rt1 is None or rt1 > t):
                own_act.append(y)
            if rt1 == t and y.get("lane"):
                done_v.append(y)
            ended = rt1 is not None and pt_ev < rt1 <= t
            started = t0_y is not None and pt_ev < t0_y <= t and (rt1 is None or rt1 > t)
            if not y.get("hold") and (ended or started):
                dirty.update(y.get("gpus") or ())
        if not own_act and t < V.expired and all(y["t1"] is not None and y["t1"] <= t for y in V.own):
            V.expired = t
        ch_o, vr_o = _S.apply_reclaims(own_act, t)
        dirty |= vr_j | vr_o
        act_all = own_act + V.jobs
        if done_v and (V.S["par_hi"] or V.own):
            _refresh_parallel(V.S, act_all + done_v, t)
        V.released(dirty, done_v, ch_j, ch_o)
        return own_act, act_all, dirty, ch_j or ch_o

    def _init_own_ps(self, V, own_act, act_all, pt_ev, t, update):
        for y in own_act:
            t0_y, rt1 = y.get("t0"), _natural_end(y)
            if t0_y is None or not (pt_ev < t0_y <= t) or y.get("_ps") or y.get("hold") or y.get("vrel") or not y.get("gpus") or rt1 is None:
                continue
            if y.get("durk") is None and not y.get("_ps_k") and y.get("util") is None:
                continue
            f_own = _ps_factor(y, own_act, V.model, self.ps_cache)
            d0 = float(y["_ps_d0"]) if (_fin(y.get("_ps_d0")) and float(y["_ps_d0"]) > 0) else (rt1 - t0_y) / max(1.0, f_own)
            f_now = _ps_factor(y, act_all, V.model, self.ps_cache)
            _ps_init_job(y, t0_y, d0, f_now)
            if t > t0_y:
                y["_ps"][0], y["_ps"][1] = float(t), max(0.0, 1.0 - (t - t0_y) / (d0 * f_now))
            new_t1 = float(t0_y) + d0 * f_now
            if "natural_t1" in y:
                y["natural_t1"] = new_t1
            if abs(new_t1 - rt1) > 1e-6:
                self.prev_t = t
                new_vt = None
                if y.get("_vtail_s") and y.get("reclaim"):
                    ev = next((ev for ev in y["reclaim"] if ev[1] == "vram"), None)
                    if ev is not None:
                        ev[0] = new_vt = max(float(t) + 1e-3, new_t1 - y["_vtail_s"])
                update(y, new_t1, new_vt)

    def _refresh_ps(self, V, t, dirty, update):
        jobs = V.active_at(t) + V.jobs
        version = V.ver
        _ps_recalc(jobs, t, dirty, model=V.model, cache=self.ps_cache, on_update=update, index=V.index)
        _run_clock(jobs if version == V.ver else V.active_at(t) + V.jobs, V.S, t, update)

    def _advance_hosts(self, pt_ev, t, push):
        for h_id, V in self.H.items() if pt_ev is not None and t > pt_ev else ():
            if V.versions and not V.versions.advance(t) and not (self.wake_book and self.wake_book.audit):
                continue
            own_act, act_all, dirty, own_ch = self._release_host(V, pt_ev, t)
            update = self._make_ps_updater(h_id, V, push)
            self._init_own_ps(V, own_act, act_all, pt_ev, t, update)
            if own_ch:
                V.ver += 1
                self.rmemo.pop(h_id, None)
            while dirty:
                _check_budget()
                self.prev_t = t
                d_now, dirty = dirty, set()
                self._refresh_ps(V, t, d_now, update)
                live, done_e = _split_done(V.jobs, t)
                if done_e:
                    _refresh_parallel(V.S, V.jobs, t)
                    V.jobs = live
                    dirty |= {u for y in done_e if not y.get("hold") for u in (y.get("gpus") or ())}
                own_act, ended = _split_done(own_act, t)
                dirty.update(u for y in ended if not y.get("hold") for u in y.get("gpus") or ())
        if pt_ev is not None:
            self.prev_t = t
        # 所有主机完成调速后再恢复容量，首轮也要处理。
        self._restore_capacity(t)

    def _restore_capacity(self, t):
        for h_id, V in self.H.items():
            changed = V.ext_t is not None and t >= V.ext_t and V.apply_ext_reg(t)
            if V.renew_resume and t >= V.renew_resume:
                V.S["cut"] = None
                V.renew_resume = V._S_reg = None
                V.ver += 1
                V.memo.clear()
                changed = True
            if changed:
                if V.versions:
                    V.versions.change(_W.EXTERNAL | _W.RESUME)
                self.rmemo.pop(h_id, None)

    def _tick_advance(self, t, push):
        pt_ev = self._advance_lanes(t)
        self._advance_hosts(pt_ev, t, push)
        for s, times in self.resume:
            s["hosts"] = [h for h, at in times.items() if at <= t]
        if self.has_repairs:
            for v in self.H.values():
                v.repairs = _CR.active(v.repairs, t)
            self.has_repairs = any(v.repairs for v in self.H.values())

    def _commit_launch(self, t, push, best, x, got, u, cu, cur_contended):
        s, i, r = best["s"], best["i"], best["r"]
        L = s["L"]
        h_id, V, S, cs, t1 = got
        if self.has_repairs:
            for hid in s["hosts"]:
                holds = self.H[hid].repairs
                if _CR.take(holds, x, t):
                    self.H[hid].memo.clear()
        self.prev_hold.pop((best["lkey"], i), None)
        cards_on = 0.0 if r["hold"] else _S.card_share(r["ngpu"], r["vram"], r["excl"], V.hw_vram, _S.snap_ngpus(S), r.get("util"))
        yj = _S.apply_charge(x, u, cu if cur_contended else None, pol=self.by_host[h_id].pol, S=S, cs=cs, t=t, end=t1, cards=cards_on)
        yj.update(_ps_job_meta(r, c_ref=x.get("c_ref") if x.get("c_ref") is not None else r.get("c_ref")))
        _bind_limits(yj, x, V.S["pol"])
        yj_rc = dict(yj, name=r["_bn"]) if r.get("_bn") else yj
        rc = _S.job_reclaim_events(yj_rc, t, S, live_ram=self.live_ram, tail_min=r.get("v_tail"), end_t=t1, is_new=True)
        if yj_rc is not yj and yj_rc.get("_vtail_s"):
            yj["_vtail_s"] = yj_rc["_vtail_s"]
        if rc:
            yj["reclaim"] = rc
        yj["_ea_i"] = len(V.ends_at)
        V.jobs.append(yj)
        V.ends_at.append(t1)
        if V.versions:
            V.versions.track(yj)
        V.ver += 1
        for ts_p in [t1] + [ev[0] for ev in rc]:
            push(ts_p)
        if not L.get("_priv"):
            gone = [[rx[0], rx[1]] for rx in s["run"] if rx[2] == t] if t > L["since"] else []
            eo = _future_row(r, t, t1, cs, L["project"], indexed=True, host=h_id, key=x["key"], lane=L["key"],
                             after=gone, gpu_n=0 if r["hold"] else r["ngpu"])
            yj["_out"] = eo
            self.out.append(eo)
        elif h_id in self.private:
            gone = [[y["project"], y["name"]] for y in V.jobs + V.own if y.get("project") and not y.get("hold") and _rel_t1(y) == t] if t > best["since"] else []
            pe = _future_row(r, t, t1, cs, L["project"], indexed=True, after=gone)
            yj["_out"] = pe
            oi_p = r.get("_orig_i", i)
            self.private[h_id][("z", L["_priv_pi"], oi_p, r["_zsp"]) if r.get("_zsp", 1) > 1 else (L["_priv_pi"], oi_p)] = pe
        self.deps.set_end((L["project"], r["name"]), t1)
        if t1 is None and s["never"] is None:
            s["never"] = r
        rref = [L["project"], r["name"], t1, h_id, False]
        s["run"].append(rref)
        yj["_run_ref"] = s["run"][-1]
        s["left"].remove(i)
        s["window"].version += 1
        if cards_on > 0 and L["project"] and (t1 is None or t1 > t):
            self.by_host[h_id].add_sim(yj, L["project"], cards_on, t, t1)
        self._launch_ps(h_id, V, t, push, yj, r, cs, t1)
        self.launched_n += 1
        return yj["t1"]

    def _launch_ps(self, h_id, V, t, push, yj, r, cs, t1):
        update = self._make_ps_updater(h_id, V, push)
        if V.index:
            V.index.changed(yj["gpus"])
        if not r["hold"] and cs:
            _ps_launch_hook(yj, r, cs, V.active_at(t) + V.jobs, t, t1, V.model, self.ps_cache, update, V.index)
        _run_clock(V.active_at(t) + V.jobs, V.S, t, update)

    def _schedule_ramp(self, t, cands, push):
        """只为观察窗到期即可上卡的候选加事件。同一主机、车道和规格只探一次。"""
        seen, scheduled = set(), set()
        for c in cands:
            if not c["ngpu"] or (c["s"]["L"].get("par") or 1) <= 1:
                continue
            s = c["s"]
            for h in s["hosts"]:
                v = self.H[h]
                last = v.S["par_t"].get(c["lkey"])
                if last is None or last in scheduled or not t < last + _C.PAR_STEP_S <= self.now + self.horizon:
                    continue
                key = h, c["lkey"], s["sk"][c["i"]], v.skip(c), id(c["r"].get("durk"))
                if key in seen:
                    continue
                seen.add(key)
                at = last + _C.PAR_STEP_S
                x = self._cand_job(s, c["r"], at)
                if v.probe(x, at, cache=self.ps_cache) is not None:
                    push(at)
                    scheduled.add(last)

    def _partition(self, cands):
        if len(self.books) == 1:
            return {self.local: cands}
        groups = {b: [] for b in self.books.values()}
        for c in cands:
            scopes = c["s"]["scopes"]
            if c.get("eligible"):
                if "_books" not in c or self.resume:
                    c["_books"] = tuple(b for b in scopes if any(self.by_host[h] is b for h in c["eligible"]))
                scopes = c["_books"]
            for book in scopes:
                groups[book].append(c)
        return groups

    def _sticky_order(self, ranked):
        # 只调整公平档、入窗时间、私有优先位都相同的旧行。新行保留原顺序。
        people = _S._fair_bands(k[1] for _, k in ranked)
        projects = _S._fair_bands(k[3] for _, k in ranked)

        def tie(pair):
            c, (owner, mine, normal, ratio, since) = pair
            return owner, people[mine], normal, projects[ratio], since, c["_priv"]

        for _, group in groupby(ranked, tie):
            rows = list(group)
            old = [self.prev_place.get((c["project"], c["name"])) for c, _ in rows]
            if len(rows) > 1 and all(old) and not rows[0][0]["_priv"]:
                rows.sort(key=lambda pair: self.prev_place[pair[0]["project"], pair[0]["name"]][2])
            yield from rows

    def _rank(self, t, book, avail, share):
        def repair(c):
            x = self._cand_job(c["s"], c["r"], t)
            return any(_CR.match(self.H[h].repairs, x, t) for h in c["s"]["scopes"][book])
        u, cu, _ = share
        if not self.has_repairs and self.prev_place and len(avail) > 1:
            yield from self._sticky_order(_S.candidate_order(avail, self.focus, book.pol, u, cu, forecast=True, people=book.people))
            return
        if self.exact and not self.has_repairs and len(avail) > 16:
            # 项目内沿用完整排序的入窗时间和平局规则，首选放不下才展开其余行。
            first = {}
            for c in avail:
                p = c["project"]
                order = c["since"], c["_identity"]
                if p not in first or order < first[p][0]:
                    first[p] = (order, c)
            head = _S.candidate_order([c for _, c in first.values()], self.focus, book.pol, u, cu, forecast=True, people=book.people)[0]
            yield head
            avail = [c for c in avail if c is not head[0]]
        yield from _S.candidate_order(avail, self.focus, book.pol, u, cu, repair if self.has_repairs else None, forecast=True, people=book.people)

    def _ordered(self, t, book, avail, share):
        if len(avail) == 1:
            return iter(avail)
        if not self.has_repairs and not self.prev_place and all(c["project"] == avail[0]["project"] for c in avail):
            return iter(sorted(avail, key=lambda c: (c["since"], c["_identity"])))
        return (c for c, _ in self._rank(t, book, avail, share))

    def _orders(self, t, groups, shares, tried):
        """各池只提议本池首选。多池同时选同一行时，合并候选，再按池偏好和卡数试放。"""
        heads, orders = {}, {}
        books = self.by_pool
        turn = self.launched_n % len(books)
        for book in books[turn:] + books[:turn]:
            if self.prune and not self.open_hosts[book]:
                continue
            avail = groups[book] if not tried else [c for c in groups[book] if (book, c["lkey"], c["i"]) not in tried]
            if not avail:
                continue
            order = self._ordered(t, book, avail, shares[book])
            orders[book] = order
            heads[book] = next(order)
        while heads:
            first = next(iter(heads))
            best = heads[first]
            group = [first] if len(heads) == 1 else [b for b, c in heads.items() if c is best]
            yield best, group
            for b in group:
                del heads[b]
                following = next(orders[b], None)
                if following:
                    heads[b] = following

    def _may_wait(self, target, scope, barriers, x):
        if barriers or (scope is not None and target not in scope):
            return False
        return len(self.st) == 1 and not self.has_limits and not x.get("per_host") and not x.get("gpar")

    def _refresh_cands(self, t, push, s, cands, t1):
        if self.exact and (t1 is None or t1 > t):
            cands = [c for c in cands if c["s"] is not s] + self._collect_cands(t, push, (s,))
            if self.marks is not None:
                self.marks["max_candidates"] = max(self.marks["max_candidates"], len(cands))
        else:
            cands = self._collect_cands(t, push)
        return cands, self._partition(cands)

    def _scope(self, best, group):
        scope = None
        if self.prune:
            scope = [h for b in group for h in self.open_hosts[b]]
        elif len(self.books) > 1:
            scopes = best["s"]["scopes"]
            scope = scopes[group[0]] if len(group) == 1 else [h for b in group for h in scopes[b]]
        if best.get("eligible"):
            scope = [h for h in best["eligible"] if scope is None or h in scope]
        return scope

    def _tick_dispatch(self, t, cands, groups, shares, push):
        reasons = self.reasons
        tried, cpu_yielded, barriers, bar_fair, placed_owners = set(), set(), {}, set(), {}
        self.failed.clear()
        self.ready.clear()
        reserved = set()
        free = sum(len(v.S["cards"]) for v in self.H.values())
        for v in self.H.values():
            v.reserved.clear()
        if self.prune:
            # 每次释放后按当前实际占用重建。轮内只有放行会改变容量。
            self.open_hosts = {b: [] for b in groups}
            for h in sorted(self.H):
                v = self.H[h]
                if len(v.jobs) < len(v.S["cards"]):
                    self.open_hosts[self.by_host[h]].append(h)
        ranked = self._orders(t, groups, shares, tried)
        while True:
            _check_budget()
            chosen = next(ranked, None)
            if chosen is None:
                break
            best, group = chosen
            book = group[0]
            pol, avail = book.pol, groups[book]
            cur_contended = shares[book][2]
            scope = self._scope(best, group)
            s, i, r = best["s"], best["i"], best["r"]
            L = s["L"]
            x = best.get("_job") or self._cand_job(s, r, t)
            res_hs = {} if _S.needs_reservation(best, t, pol) and (best["lkey"], i) not in reserved else None
            own_c = _S.reason_owner(pol, L["project"]) if reasons is not None and barriers else None
            bhits = set() if (reasons is not None and barriers and cur_contended and own_c is not None and (book, L["key"]) not in bar_fair) else None
            dyn_cs = ([c for c in avail if not c["hold"] and c["ngpu"] > 0 and (book, c["lkey"], c["i"]) not in tried]
                      if not x["ngpu"] and _S.needs_cpu_yield(x) else None)
            y_box = [False] if dyn_cs else None
            pref = self._preference(s, x, t) if self.prev_place else None
            got = None
            if not (self.wake_book and self.wake_book.early(best, scope, t, barriers, res_hs, pref, dyn_cs, self, bhits, own_c)):
                got = self._try_fit(best, x, t, barriers, res_hs, pref, scope,
                                    bar_hits=bhits, bar_own=own_c, dyn_cands=dyn_cs, yielded=y_box)
            if got is None:
                if reasons is not None:
                    s["r_wait"] = True
                    if bhits and own_c is not None and any(_S.reason_owner(pol, bp) != own_c for bp in bhits if bp):
                        bar_fair.add((book, L["key"]))
                if res_hs:
                    reserved.add((best["lkey"], i))
                    self._pick_barrier(x, t, s["sk"][i], res_hs, (best["lkey"], i), barriers, best)
                tried.update((b, best["lkey"], i) for b in group)
                if y_box and y_box[0]:
                    cpu_yielded.update((b, best["lkey"], i) for b in group)
                continue
            if pref and self._may_wait(pref[0], scope, barriers, x):
                can_wait = not tried and len(self.st) == 1 and all(s["sk"][c["i"]] == s["sk"][i] for c in avail)
                got = self._prefer_place(x, t, got, pref, can_wait, joint=s["host_pref"] and not r["hold"])
                if got is None:
                    self.deferred = True
                    break
            book = self.by_host[got[0]]
            pol = book.pol
            u, cu, cur_contended = shares[book]
            if cpu_yielded:
                tried -= cpu_yielded
                cpu_yielded.clear()
            if reasons is not None:
                if t > best["since"]:
                    s["r_wait"] = True
                if cur_contended and L["project"]:
                    own_p = _S.reason_owner(pol, L["project"])
                    if own_p is not None:
                        placed_owners.setdefault(book, set()).add(own_p)
            if (best["lkey"], i) in reserved:
                h = self.prev_hold.get((best["lkey"], i))
                if h:
                    self.H[h[0]].reserved.pop(x["key"], None)
                    if h[0] in barriers and barriers[h[0]][2] == L["key"]:
                        del barriers[h[0]]
                        tried.clear()
            t1 = self._commit_launch(t, push, best, x, got, u, cu, cur_contended)
            self.failed.clear()
            self.ready.clear()
            if t1 is not None and t1 <= t:
                tried.clear()
                barriers.clear()
                reserved.clear()
            if self.prune:
                self._pop_head(best, t1)
                if len(got[1].jobs) == len(got[1].S["cards"]):
                    self.open_hosts[book].remove(got[0])
                cands = self._heads(t, push)
                groups = self._partition(cands)
                if not any(self.open_hosts.values()):
                    # 此轮开始时已有占用，原搜索会试遍所有剩余行，再按执行池归因。
                    if placed_owners:
                        for p in self.fair:
                            if any(owners - {_S.reason_owner(b.pol, p)} for b, owners in placed_owners.items()):
                                self.fair[p] += 1
                    break
            elif self.exact and not self.has_limits and (t1 is None or t1 > t):
                # 非瞬时任务正好占回一个窗口位置，其余候选保持原序。
                cands.remove(best)
                for b in best.get("_books", s["scopes"]):
                    if groups[b] is not cands:
                        groups[b].remove(best)
                if x.get("excl") == "gpu" and not x.get("hold"):
                    free -= len(got[3])
                    if free == 0 and all(c["ngpu"] and not c["hold"] for c in cands):
                        break
            else:
                cands, groups = self._refresh_cands(t, push, s, cands, t1)
            for b, rows in groups.items():
                u, cu, cont = shares[b]
                if not cont and rows and (b is book or not self.exact) and b._is_contended_at(t, rows):
                    if cu is not None:
                        cu.update(b._charge_contended(t, cu))
                    shares[b] = (u, cu, True)
            ranked = self._orders(t, groups, shares, tried)
        self._schedule_ramp(t, cands, push)
        if reasons is not None and (placed_owners or bar_fair) and tried:
            bumped = set()
            for b, rows in groups.items():
                for c in rows:
                    lk = c["lkey"]
                    if (b, lk, c["i"]) not in tried or lk in bumped or not c["project"]:
                        continue
                    owner = _S.reason_owner(b.pol, c["project"])
                    if (b, lk) in bar_fair or (owner is not None and placed_owners.get(b, set()) - {owner}):
                        c["s"]["r_fair"] += 1
                        bumped.add(lk)
        return cands, groups, barriers

    def _shares(self, t, groups):
        """同组比较共用一对临时映射。轮内放行只向落机池追加运行，映射原地预记一次。"""
        shares = {b: b._compute_share(t, rows) for b, rows in groups.items()}
        for books in self.fair_groups.values():
            u, cu = {}, {}
            for book in books:
                for dst, src in zip((u, cu), shares[book][:2]):
                    for p, value in (src or {}).items():
                        dst[p] = dst.get(p, 0.0) + value
            for book in books:
                shares[book] = (u, cu if book.cuse0 is not None else None, shares[book][2])
        return shares
