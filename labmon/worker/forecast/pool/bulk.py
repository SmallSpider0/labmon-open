"""推演：联合远景批量推进。"""
import bisect
from ... import common as _C, pure as _P, queue as _Q, sched as _S
from ...pure import _fin, _rel_t1
from ..base import FLUID_ENABLED, _check_budget
from ..fluid import (
    _fluid_agg_add, _fluid_agg_flush, _fluid_attach_ps, _fluid_job_ok, _fluid_probe_host_domains, _fluid_spec_id,
)
from ..rate import _future_row, _ps_job_meta
from .placement import _Placement


class _Bulk(_Placement):
    def _bl_peek_hom(self, s, rem_i=None):
        L = s["L"]
        if rem_i is None:
            rem_i = s["left"]
        ch = s.get("chunks")
        seg = s.get("_fl_seg")
        n_jobs = len(L["jobs"])
        if rem_i:
            i0 = rem_i[0]
            if seg is not None and seg[0] == 0 and seg[6] == n_jobs and seg[5] <= i0 and (seg[3] is None or i0 < seg[3]):
                cnt = len(rem_i) if seg[3] is None else bisect.bisect_left(rem_i, seg[3])
                if seg[3] is None and ch and seg[4] > s["cpos"]:
                    cnt += sum(b[0] for b in ch[s["cpos"]:seg[4]])
                return cnt, seg[1], L["jobs"][i0]
            if seg is not None and seg[0] == -1 and seg[5] == i0:
                return 0, None, None
            par_l = L.get("par") or 1
            al, pg = L.get("allowed"), (par_l > 1) or bool(L.get("cap_new"))
            ms = tuple(sorted({self.H[h].model for h in s["hosts"] if self.H[h].model}))
            r0 = L["jobs"][i0]
            if not _fluid_job_ok(r0, L["project"], self.dep_targets, self.live_ram, has_waiter=any(self.H[h].skip(r0) for h in s["hosts"])):
                s["_fl_seg"] = (-1, None, None, None, 0, i0, n_jobs)
                return 0, None, None
            sp = _fluid_spec_id(r0, al, pg, models=ms, cache=self.ps_cache, sig_memo=self.fl_sig_memo)
            cnt, stop_i = 1, None
            while cnt < len(rem_i):
                _check_budget()
                rx = L["jobs"][rem_i[cnt]]
                if (not _fluid_job_ok(rx, L["project"], self.dep_targets, self.live_ram, has_waiter=any(self.H[h].skip(rx) for h in s["hosts"]))
                        or _fluid_spec_id(rx, al, pg, models=ms, cache=self.ps_cache, sig_memo=self.fl_sig_memo) != sp):
                    stop_i = rem_i[cnt]
                    break
                cnt += 1
            stop_cpos = s["cpos"] if ch else 0
            if stop_i is None and ch:
                cpos = s["cpos"]
                while cpos < len(ch):
                    rem_b, base_b, _oi, nm_o, rs_o, zsp = ch[cpos]
                    if (zsp != 1 or nm_o is not None or rs_o is not None
                            or not _fluid_job_ok(base_b, L["project"], self.dep_targets, self.live_ram, has_waiter=any(self.H[h].skip(base_b) for h in s["hosts"]))
                            or _fluid_spec_id(base_b, al, pg, models=ms, cache=self.ps_cache, sig_memo=self.fl_sig_memo) != sp):
                        break
                    cnt += rem_b
                    cpos += 1
                stop_cpos = cpos
            s["_fl_seg"] = (0, sp, r0, stop_i, stop_cpos, i0, n_jobs)
            return cnt, sp, r0
        if ch and s["cpos"] < len(ch):
            c0 = s["cpos"]
            if seg is not None and seg[0] == 1 and seg[5] <= c0 < seg[4]:
                return sum(b[0] for b in ch[c0:seg[4]]), seg[1], ch[c0][1]
            if seg is not None and seg[0] == -2 and seg[5] == c0:
                return 0, None, None
            par_l = L.get("par") or 1
            al, pg = L.get("allowed"), (par_l > 1) or bool(L.get("cap_new"))
            ms = tuple(sorted({self.H[h].model for h in s["hosts"] if self.H[h].model}))
            rem_b, base_b, _oi, nm_o, rs_o, zsp = ch[c0]
            if (zsp != 1 or nm_o is not None or rs_o is not None
                    or not _fluid_job_ok(base_b, L["project"], self.dep_targets, self.live_ram, has_waiter=any(self.H[h].skip(base_b) for h in s["hosts"]))):
                s["_fl_seg"] = (-2, None, None, None, 0, c0, n_jobs)
                return 0, None, None
            sp = _fluid_spec_id(base_b, al, pg, models=ms, cache=self.ps_cache, sig_memo=self.fl_sig_memo)
            cnt, cpos = rem_b, c0 + 1
            while cpos < len(ch):
                rem_b2, base_b2, _oi2, nm_o2, rs_o2, zsp2 = ch[cpos]
                if (zsp2 != 1 or nm_o2 is not None or rs_o2 is not None
                        or not _fluid_job_ok(base_b2, L["project"], self.dep_targets, self.live_ram, has_waiter=any(self.H[h].skip(base_b2) for h in s["hosts"]))
                        or _fluid_spec_id(base_b2, al, pg, models=ms, cache=self.ps_cache, sig_memo=self.fl_sig_memo) != sp):
                    break
                cnt += rem_b2
                cpos += 1
            s["_fl_seg"] = (1, sp, base_b, None, cpos, c0, n_jobs)
            return cnt, sp, base_b
        return 0, None, None

    @staticmethod
    def _bl_pop_done(s):
        """弹出 1 条已完结流体行，返回 (name, orig_i, job_dict_or_base)；不触发整块展开。"""
        L = s["L"]
        if s["left"]:
            idx = s["left"].pop(0)
            s["window"].version += 1
            r = L["jobs"][idx]
            return r["name"], r.get("_orig_i", idx), r
        ch = s.get("chunks")
        if ch and s["cpos"] < len(ch):
            blk = ch[s["cpos"]]
            oi = blk[2]
            nm = blk[3] if blk[3] else ("_p%d_%d" % (L["_priv_pi"], oi + 1))
            base = blk[1]
            if blk[0] <= 1:
                s["cpos"] += 1
                if s["cpos"] >= len(ch):
                    s["chunks"] = None
            else:
                blk[0] -= 1
                blk[2] = oi + 1
            return nm, oi, base
        return None, None, None

    @staticmethod
    def _bl_skip_n(s, n_skip):
        """O(1) 跳过远端私有块中已完结的 n_skip 条同质行。"""
        left_n = int(n_skip)
        if left_n <= 0:
            return
        take = min(len(s["left"]), left_n)
        del s["left"][:take]
        s["window"].version += 1
        left_n -= take
        ch = s.get("chunks")
        while left_n > 0 and ch and s["cpos"] < len(ch):
            blk = ch[s["cpos"]]
            take = min(blk[0], left_n)
            blk[0] -= take
            blk[2] += take
            left_n -= take
            if blk[0] <= 0:
                s["cpos"] += 1
        if ch and s["cpos"] >= len(ch):
            s["chunks"] = None

    def _fluid_collect_bl(self, t, barriers, cands):
        if not FLUID_ENABLED or t - self.now < _C.FLUID_NEAR_S or self.launched_n < _C.FLUID_NEAR_EV:
            return None
        t_mile = self.deps.fluid_limit(float(self.now + self.horizon))
        if t_mile <= t:
            return None
        for _, times in self.resume:
            for at in times.values():
                if at > t:
                    t_mile = min(t_mile, at)
        for V in self.H.values():
            if V.renew_resume:
                t_mile = min(t_mile, V.renew_resume)
            if any(_rel_t1(y) is None or y.get("hold") or y.get("_uf_init") or "_cc_init" in y for y in V.jobs):
                return None
            if any(y.get("_uf_init") or "_cc_init" in y for y in V.own if (y["t0"] is None or y["t0"] <= t) and (_rel_t1(y) is None or _rel_t1(y) > t)):
                return None
            if V.ext_t is not None and V.ext_t > t:
                t_mile = min(t_mile, float(V.ext_t))
            for cu_v in V.cap_until.values():
                if _fin(cu_v) and cu_v > t:
                    t_mile = min(t_mile, float(cu_v))
            for y in V.own:
                if y.get("t0") is not None and y["t0"] > t:
                    t_mile = min(t_mile, float(y["t0"]))
                rt1 = _rel_t1(y)
                if rt1 is not None and rt1 > t:
                    t_mile = min(t_mile, float(rt1))
                for ev in y.get("reclaim") or ():
                    if ev[0] > t:
                        t_mile = min(t_mile, float(ev[0]))
            for y in V.jobs:
                for ev in y.get("reclaim") or ():
                    if ev[0] > t:
                        t_mile = min(t_mile, float(ev[0]))
        for row in self.local.active_peer:
            for ts_p in (row[2], row[3]):
                if ts_p is not None and ts_p > t:
                    t_mile = min(t_mile, float(ts_p))
        if t_mile <= t + 60.0:
            return None
        cand_lkeys = {c["lkey"] for c in cands}
        fl_info, tot_avail = {}, 0
        for s in self.st:
            L = s["L"]
            lk = L["key"]
            if not self._hl(s) or not s["hosts"] or s["blocked"] is not None or s["gang"] is not None or s["never"] is not None:
                continue
            gu, ew, eg, ege = self._pgate(L, t)
            if gu is not None and t < gu and (ew or eg or ege):
                t_mile = min(t_mile, float(gu))
            if ege:
                return None
            par_l = L.get("par") or 1
            eff_par = min(par_l, ew or par_l, eg or par_l) - sum(1 for x in s["run"] if x[2] is None)
            if eff_par <= 0:
                continue
            rem_i = s["left"]
            if rem_i and s["dk"][rem_i[0]]:
                d0 = self.deps.ready_at(s["window"], rem_i[0], s["row_since"].get(rem_i[0], s["since"]))
                if d0 is not None and d0 > t:
                    t_mile = min(t_mile, d0)
                continue
            keep_min = max(2, min(_C.FLUID_TAIL_ROWS, eff_par))
            ch_s = s.get("chunks")
            tot_rem = len(rem_i) + (sum(b[0] for b in ch_s[s["cpos"]:]) if ch_s else 0)
            if tot_rem <= keep_min:
                if lk in cand_lkeys:
                    return None
                continue
            cnt, sp, r0 = self._bl_peek_hom(s, rem_i)
            keep_n = min(cnt, keep_min)
            if cnt <= keep_n:
                if lk in cand_lkeys:
                    return None
                continue
            fl_info[lk] = (s, sp, r0, eff_par, cnt - keep_n, rem_i[0] if rem_i else None)
            tot_avail += cnt - keep_n
        if not fl_info or tot_avail < _C.FLUID_MIN_ROWS:
            return None
        if any(v.reserved for v in self.H.values()):
            return None
        if barriers:
            for bh, binfo in barriers.items():
                blane, bexcl, bng = binfo[2], binfo[3], binfo[4]
                if blane not in fl_info or bexcl in ("gpu", "host") or bng > 1:
                    return None
                if len({v[1] for v in fl_info.values() if bh in v[0]["hosts"]}) > 1:
                    return None
        for V in self.H.values():
            for y in V.jobs:
                lk_y, rt1 = y.get("lane") or y["key"], _rel_t1(y)
                if lk_y not in fl_info and rt1 is not None and rt1 > t:
                    t_mile = min(t_mile, float(rt1))
        if t_mile <= t + 60.0:
            return None
        return t_mile, fl_info

    def _fluid_probe_bl(self, t, t_mile, fl_info):
        fl_par_map, by_host_specs = {}, {}
        for lk, (s, sp, r0, eff_par, _av, _hi) in fl_info.items():
            fl_par_l = eff_par - sum(1 for x in s["run"] if x[2] is not None and x[2] > t_mile)
            if fl_par_l <= 0:
                continue
            fl_par_map[lk] = fl_par_l
            for h in s["hosts"]:
                V = self.H[h]
                if V.ext_reg and V.ext_reg[4] and t < V.ext_t:
                    continue
                if V.card_cap and not V._cc_ready:
                    V.init_cc(t)
                hm = by_host_specs.setdefault(h, {})
                if sp not in hm:
                    xh = V.spec_for(r0, cache=self.ps_cache)
                    hm[sp] = [self._cand_job(s, xh, t), xh, fl_par_l]
                else:
                    hm[sp][2] += fl_par_l
        host_doms = {}
        for h, sreqs in by_host_specs.items():
            V = self.H[h]
            own_act = [y for y in V.own if (y["t0"] is None or y["t0"] <= t) and (_rel_t1(y) is None or _rel_t1(y) > t)]
            persist_h = [_S.reclaimed_job(y, t) for y in own_act] + [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t_mile]
            retiring_h = [y for y in V.jobs if _rel_t1(y) is not None and t < _rel_t1(y) <= t_mile]
            res_d = _fluid_probe_host_domains(h, V._base_snap(t), persist_h, retiring_h, {sp: tuple(v) for sp, v in sreqs.items()}, t,
                                              model=V.model, card_cap=V.card_cap, cap_until=V.cap_until,
                                              cap_init_lanes=V.cap_init_lanes, ps_cache=self.ps_cache, hw_vram=V.hw_vram)
            if res_d is None:
                return None
            host_doms[h] = res_d
        own_projs = set(self.local.pol.get("owner_projects") or ())
        fl_lanes, host_t0, dom_slots, dom_meta, dom_cut_s, ret_by_lane, host_max_cut = [], {}, {}, {}, {}, {}, {}
        for lk, fl_par_l in fl_par_map.items():
            s, sp, r0, _ep, avail_n, head_i = fl_info[lk]
            L = s["L"]
            hmap, dom_l = {}, None
            for h in s["hosts"]:
                ent = (host_doms.get(h) or {}).get(sp)
                if ent is None:
                    continue
                vh, dom, pr, sl_r, ht0 = ent
                dom_l = dom
                hmap[vh] = (pr["n"], pr["dur_eff"], pr["cards"])
                host_t0[vh] = ht0
                if pr["cut_s"] > host_max_cut.get(h, 0.0):
                    host_max_cut[h] = pr["cut_s"]
                dom_slots.setdefault(vh, {})[sp] = sl_r
                dom_meta.setdefault(vh, {})[lk] = (sp, pr["dur_eff"])
                dom_cut_s.setdefault(vh, {})[lk] = pr["cut_s"]
            if not hmap:
                continue
            ret_by_lane[lk] = [((x[3], dom_l) if x[3] is not None else None, float(x[2]))
                               for x in s["run"] if x[2] is not None and t < x[2] <= t_mile]
            rs_head = s["row_since"].get(head_i, s["since"]) if head_i is not None else s["since"]
            fl_lanes.append({"id": lk, "project": L["project"], "owner_prio": bool(L["project"] in own_projs),
                             "focus": bool(L["project"] in self.focus), "par": fl_par_l, "avail": avail_n,
                             "domain": dom_l, "hosts": hmap, "since": rs_head})
        if not fl_lanes:
            return None
        for h, mc in host_max_cut.items():
            cut_u = self.H[h].S.get("cut")
            if cut_u and cut_u[0] is not None and cut_u[0] > t:
                t_cm = float(cut_u[0]) - 2.0 * mc
                t_mile = min(t_mile, t_cm if t_cm > t + 60.0 else float(cut_u[0]))
        return t_mile, fl_lanes, fl_par_map, host_t0, host_doms, dom_slots, dom_meta, dom_cut_s, ret_by_lane

    def _fluid_commit_bl(self, t, t_jump, fl_cont, fl_info, st_by_k, host_doms, per_dom_res, tot_emitted, push):
        self.local.advance(t, t_jump, fl_cont)
        for s_all in self.st:
            s_all["run"][:] = [x for x in s_all["run"] if x[2] is None or x[2] > t_jump]
        for V in self.H.values():
            V.jobs = [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t_jump]
        proj_agg, touched_h = {}, set()
        for vh, (di, bi, sk_st, _em) in per_dom_res.items():
            h_id = vh[0]
            touched_h.add(h_id)
            V = self.H[h_id]
            S_h = V._base_snap(t)
            for lid, (n_sk, tot_ds, ta, tb) in sk_st.items():
                s_l = st_by_k[lid]
                self._bl_skip_n(s_l, n_sk)
                c_on = host_doms[h_id][fl_info[lid][1]][2]["cards"]
                if s_l["L"]["project"] and c_on > 0 and tb > ta:
                    _fluid_agg_add(proj_agg, (s_l["L"]["project"], h_id), c_on * tot_ds, ta, tb)
            for lid, t0_j, t1_j, cs in di:
                s_l = st_by_k[lid]
                L_l = s_l["L"]
                nm, oi, r_j = self._bl_pop_done(s_l)
                if nm is None or r_j is None:
                    continue
                c_on = host_doms[h_id][fl_info[lid][1]][2]["cards"]
                if not L_l.get("_priv"):
                    self.out.append(_future_row(r_j, t0_j, t1_j, cs, L_l["project"], indexed=True,
                                                key=_Q.run_key(L_l, nm), lane=lid, name=nm, host=h_id, gpu_n=r_j["ngpu"]))
                elif h_id in self.private:
                    self.private[h_id][(L_l["_priv_pi"], oi)] = _future_row(r_j, t0_j, t1_j, cs, L_l["project"], indexed=True, name=nm)
                self.ends[(L_l["project"], nm)] = t1_j
                if L_l["project"] and c_on > 0 and t1_j > t0_j:
                    _fluid_agg_add(proj_agg, (L_l["project"], h_id), c_on * (t1_j - t0_j), t0_j, t1_j)
                if self.reasons is not None and t0_j > s_l["since"]:
                    s_l["r_wait"] = True
            for lid, t0_j, t1_j, cs in bi:
                s_l = st_by_k[lid]
                L_l = s_l["L"]
                nm, oi, r_j = self._bl_pop_done(s_l)
                if nm is None or r_j is None:
                    continue
                c_on = host_doms[h_id][fl_info[lid][1]][2]["cards"]
                xh = V.spec_for(dict(r_j, name=nm), cache=self.ps_cache)
                x_b = self._cand_job(s_l, xh, t_jump)
                yj: dict = dict(_S.acct_job(dict(x_b, cards=c_on), cs, t0_j, t1_j, S_h["cpu_cap"], _S.snap_ngpus(S_h)),
                          **({"cap_new": True} if x_b.get("cap_new") else {}),
                          **_ps_job_meta(r_j, c_ref=xh.get("c_ref")))
                yj["_ea_i"] = len(V.ends_at)
                _fluid_attach_ps(yj, xh, t0_j, t1_j, t_jump, model=V.model, cache=self.ps_cache)
                V.jobs.append(yj)
                V.ends_at.append(t1_j)
                push(t1_j)
                if not L_l.get("_priv"):
                    eo = _future_row(r_j, t0_j, t1_j, cs, L_l["project"], indexed=True,
                                     key=x_b["key"], lane=lid, name=nm, host=h_id, gpu_n=r_j["ngpu"])
                    yj["_out"] = eo
                    self.out.append(eo)
                elif h_id in self.private:
                    pe = _future_row(r_j, t0_j, t1_j, cs, L_l["project"], indexed=True, name=nm)
                    yj["_out"] = pe
                    self.private[h_id][(L_l["_priv_pi"], oi)] = pe
                self.ends[(L_l["project"], nm)] = t1_j
                rref = [L_l["project"], nm, t1_j, h_id, False]
                s_l["run"].append(rref)
                yj["_run_ref"] = s_l["run"][-1]
                if L_l["project"] and c_on > 0:
                    self.local.add_sim(yj, L_l["project"], c_on, t0_j, t1_j)
                    if self.local.sim_cacc is not None and fl_cont and t_jump > max(t, t0_j):
                        self.local.sim_cacc.add(L_l["project"], c_on, max(t, t0_j), t_jump, t_jump)
                if self.reasons is not None and t0_j > s_l["since"]:
                    s_l["r_wait"] = True
        for h_id in touched_h:
            V = self.H[h_id]
            V.reset_index()
            V.ver += 1
            V.memo.clear()
            self.rmemo.pop(h_id, None)
        _fluid_agg_flush(proj_agg, self.local.sim_uacc, self.local.sim_cacc if self.local.cuse0 is not None else None, t, t_jump, fl_cont)
        if self.reasons is not None and fl_cont and len(fl_info) > 1:
            for lid in fl_info:
                st_by_k[lid]["r_fair"] += 1
        self.launched_n += tot_emitted
        self.fluid_from = t
        self.prev_t = t_jump
        if self.local.cuse0 is not None:
            self.local.prev_contended = fl_cont
        return t_jump

    def _try_fluid_bl(self, t, barriers, cands, cur_u, cur_cu, push):
        if any(v.S["pol"].get("max_job_min") or v.S["pol"].get("claim") for v in self.H.values()):
            return None
        if self.has_moves or self.has_repairs or (self.has_limits and any(
                s["left"] and any(_P.job_block(self.H[h].S["pol"], s["L"]["jobs"][s["left"][0]],
                                               s["L"]["project"], s["L"]) for h in s["hosts"]) for s in self.st)):
            return None
        if any(s["L"].get("per_host") for s in self.st):
            return None
        got = self._fluid_collect_bl(t, barriers, cands)
        if got is None:
            return None
        t_mile, fl_info = got
        fail_key = (tuple(sorted((lk, v[1], v[3]) for lk, v in fl_info.items())),
                    tuple(sorted((h, bool(V.ext_reg and V.ext_reg[4] and t < V.ext_t), V.ext_t,
                                  tuple(sorted(V.cap_until.items())),
                                  sum(1 for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t_mile))
                                 for h, V in self.H.items())))
        if self.fl_fail is not None and self.fl_fail[0] == fail_key and t < self.fl_fail[1]:
            return None
        probed = self._fluid_probe_bl(t, t_mile, fl_info)
        if probed is None:
            self.fl_fail = (fail_key, t_mile)
            return None
        self.fl_fail = None
        t_mile, fl_lanes, fl_par_map, host_t0, host_doms, dom_slots, dom_meta, dom_cut_s, ret_by_lane = probed
        fl_cont = _S.contended_from(self.local.pol, self.local._cur_active_runs(t) + [(L["project"], 1.0) for L in fl_lanes if L["project"]], (), now=t)
        plan = _P.fluid_plan(fl_lanes, host_t0, t, t_mile, self.local.pol, cur_u, cur_cu if self.local.cuse0 is not None else None)
        if not plan:
            return None
        t_jump = plan["t_jump"]
        init_pq_by_vh = {}
        for lid, pm_l in plan["permits"].items():
            for vh_a, rts_a in _P.fluid_assign_init_pq(pm_l, fl_par_map[lid], ret_by_lane.get(lid) or ()).items():
                init_pq_by_vh.setdefault(vh_a, {})[lid] = rts_a
        st_by_k = {s["L"]["key"]: s for s in self.st}
        remote_priv = {lk for lk in fl_info if st_by_k[lk]["L"].get("_priv") and st_by_k[lk]["L"]["hosts"][0] not in self.private}
        per_dom_res, tot_emitted = {}, 0
        for vh in sorted(host_t0):
            cnt_h = {lid: ch[vh] for lid, ch in plan["counts"].items() if vh in ch and ch[vh] > 0}
            if not cnt_h:
                continue
            pm_h = {lid: pm[vh] for lid, pm in plan["permits"].items() if vh in pm}
            V = self.H[vh[0]]
            cut_u = V.S.get("cut")
            cut_h = float(cut_u[0]) if (cut_u and cut_u[0] is not None) else None
            fut_own = [float(y["t0"]) for y in V.own if y.get("t0") is not None and y["t0"] > t]
            di, bi, sk_st, em = _P.fluid_emit_host(t_jump, dom_slots[vh], dom_meta[vh], cnt_h, pm_h,
                                                   cut_h=cut_h, cut_s_map=dom_cut_s[vh],
                                                   no_cross_t=min(fut_own) if fut_own else None,
                                                   skip_done_lanes=remote_priv, init_pq=init_pq_by_vh.get(vh), check_budget=_check_budget)
            if em:
                per_dom_res[vh] = (di, bi, sk_st, em)
                tot_emitted += sum(em.values())
        if tot_emitted < 1:
            return None
        return self._fluid_commit_bl(t, t_jump, fl_cont, fl_info, st_by_k, host_doms, per_dom_res, tot_emitted, push)
