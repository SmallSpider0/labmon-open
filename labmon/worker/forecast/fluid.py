"""推演：远景聚合与单机流体推进。"""
import bisect
from . import res_index as _R
from .. import common as _C, pure as _P, queue as _Q, sched as _S
from ..pure import _fin, _rel_t1
from .base import FLUID_ENABLED, _apply_sim_gates, _check_budget
from .rate import (
    _cr_sig, _future_row, _ps_base_dur, _ps_cr_of, _ps_dur_info, _ps_dur_parts, _ps_factor, _ps_job_meta,
    _ps_k_of, _scaled_cut,
)
from .windows import _SimState


def _fluid_job_ok(r, proj, dep_targets, live_ram=None, has_waiter=False):
    """单行是否满足远景流体推进全部安全护栏（非占位/非成组/无依赖/非依赖目标/有限正时长/无稳态回收，#920）。"""
    if has_waiter or r.get("joint_error") or r.get("timeout_min") or r.get("miss") or r.get("miss_hosts") or r.get("hold") or r.get("gang") or r.get("deps") or r.get("deps_any") or r.get("v_tail"):
        return False
    du = r.get("dur")
    if not (_fin(du) and float(du) > 0.0):
        return False
    nm = r.get("name")
    if nm and (proj, nm) in dep_targets:
        return False
    if live_ram and float(r.get("ram") or 0.0) > 0.0 and _S.is_hint_src(r.get("ram_src")):
        hk = _C.hist_key({"project": proj, "name": r.get("_bn") or nm, "tag": r.get("tag")},
                         "tag_name" if r.get("tag") else "name")
        if hk in live_ram:
            return False
    return True


def _fluid_dk_sig(r, models=(), cache=None, sig_memo=None):
    """按 O(1) 语义键 _fluid_ck 或并发倍率曲线计算 durk 闭包语义签名（真实 dur_k/_make_pk_durk 零次调用 duration/base_name，#920）。"""
    dk = r.get("durk")
    if dk is None:
        return None
    fck = getattr(dk, "_fluid_ck", None)
    if fck is not None:
        return fck
    has_m = bool(getattr(dk, "_has_model", False))
    ms = tuple(sorted(set(models))) if (has_m and models) else (None,)
    mk = (id(dk), ms)
    if sig_memo is not None and mk in sig_memo:
        return sig_memo[mk]
    dur1, cut1 = r.get("dur"), r.get("cut")
    cr_fb = r.get("c_ref", 1.0)
    rows = []
    for m in ms:
        d1, c1, _ = _ps_dur_info(dk, 1, m, dur1, cut1, cache, fallback_cr=cr_fb)
        km = _ps_k_of(dk, dur1, m, cache)
        crm = _ps_cr_of(dk, dur1, m, cache, fallback_cr=cr_fb)
        rows.append((m, None if d1 is None else round(float(d1), 4),
                     None if c1 is None else round(float(c1), 4),
                     _cr_sig(crm),
                     tuple(sorted(km.items())) if km else None))
    sig = (has_m, tuple(rows))
    if sig_memo is not None:
        sig_memo[mk] = sig
    return sig


def _fluid_spec_id(r, allowed=None, par_gate=False, models=(), cache=None, sig_memo=None):
    """流体同质规格键（资源/时长/语义 durk 曲线/c_ref/限卡/吃满门控口径，忽略 _orig_i/_bn 元字段，#920/#962）。"""
    al = None if allowed is None else tuple(allowed)
    cr_r = _cr_sig(r.get("c_ref"))
    return (
        int(r.get("ngpu") or 0), round(float(r.get("vram") or 0.0), 3), r.get("src"),
        round(float(r.get("ram") or 0.0), 3), r.get("ram_src"),
        round(float(r.get("cpus") or 0.0), 3), r.get("cpu_src"), r.get("scratch", 0.0), r.get("scratch_error"),
        r.get("excl"), bool(r.get("share_gpu")), r.get("tag"),
        r.get("admit_min"), round(float(r.get("dur") or 0.0), 4),
        None if r.get("cut") is None else round(float(r["cut"]), 4), r.get("cut_base"),
        None if r.get("util") is None else round(float(r["util"]), 2), cr_r,
        _fluid_dk_sig(r, models=models, cache=cache, sig_memo=sig_memo), al, bool(par_gate),
    )


def _fluid_probe_host(S_base, persist_jobs, sample_x, t, max_par, *, model=None, card_cap=None,
                      cap_until=None, cap_init_lanes=None, ps_cache=None, hw_vram=None):
    """复用唯一 place / _apply_sim_gates / _ps_factor 探针测算单机稳态物理槽位与 PS 耗时（#920/#922）。"""
    # 稳态只量长期容量，不能把单次启动的观察窗外推到整个远景。
    S_p = dict(S_base, jobs=list(persist_jobs), par_t={}, holds={}, gholds={}, gpu_cpu_dyn=0.0)
    ng = int(sample_x.get("ngpu") or 0)
    if ng > 0:
        lim = min(max(1, int(max_par)), max(1, len(S_p.get("cards") or ()) * _C.CONC_MAX))
    else:
        cr = S_p.get("cpu_room")
        lim = min(max(1, int(max_par)), max(1, int(cr) if (_fin(cr) and float(cr) > 0) else 16))
    hw_v = hw_vram
    if hw_v is None and S_p.get("cards"):
        hw_v = min((c.get("hw_total") or c.get("total") or 0.0) for c in S_p["cards"]) / 1024.0
    cards_job = 0.0 if sample_x.get("hold") else _S.card_share(ng, sample_x.get("vram") or 0.0, sample_x.get("excl"), hw_v, _S.snap_ngpus(S_p), sample_x.get("util"))
    placed = []
    for _ in range(lim):
        xr, _, _ = _apply_sim_gates(sample_x, S_p, t, card_cap=card_cap, cap_until=cap_until, cap_init_lanes=cap_init_lanes)
        if xr is None:
            break
        cs, _, _ = _S.place(xr, S_p, t)
        if cs is None:
            break
        yj = dict(_S.acct_job(dict(xr, cards=cards_job), cs, t, t + float(xr["dur"]) * 60.0, S_p["cpu_cap"], _S.snap_ngpus(S_p)),
                  **({"cap_new": True} if xr.get("cap_new") else {}),
                  **_ps_job_meta(xr))
        S_p["jobs"].append(yj)
        placed.append((yj, cs))
    if not placed:
        return None
    if sample_x.get("durk") and not sample_x.get("hold"):
        d1, c1, _, base = _ps_dur_parts(sample_x["durk"], 1, model, sample_x.get("dur"), sample_x.get("cut"), ps_cache,
                                       fallback_cr=sample_x.get("c_ref", 1.0))
    else:
        d1, c1, base = sample_x.get("dur"), _S.cut_min(sample_x), sample_x.get("cut_base")
    d_base_s = float(d1) * 60.0 if (_fin(d1) and float(d1) > 0.0) else float(sample_x["dur"]) * 60.0
    c1 = c1 if c1 is not None and _fin(c1) and c1 > 0 else d_base_s * _C.DUR_MARGIN / 60
    slots, inv_sum, max_cut_s = [], 0.0, 0.0
    for yj, cs in placed:
        f_ps = _ps_factor(yj, S_p["jobs"], model=model, cache=ps_cache)
        dur_s = d_base_s * float(f_ps)
        cut_s = _scaled_cut(c1, base, f_ps) * 60
        slots.append((cs, dur_s, d_base_s, float(f_ps)))
        inv_sum += 1.0 / dur_s
        if cut_s > max_cut_s:
            max_cut_s = cut_s
    return {"slots": slots, "n": len(slots), "dur_eff": float(len(slots)) / inv_sum,
            "cut_s": max_cut_s, "cards": float(cards_job), "placed": [yj for yj, _ in placed]}


def _fluid_slot_ready(probe, retiring_jobs, t, sample_x):
    """计算主机稳态物理槽位零重叠起跑时刻：同规格满卡一一配对零空隙，其余按退休尾时刻 t_clear 兜底（#920）。"""
    slots = probe["slots"]
    t_clear = max([float(t)] + [float(_rel_t1(y)) for y in retiring_jobs if _rel_t1(y) is not None])
    can_match = (int(sample_x.get("ngpu") or 0) == 1 and not sample_x.get("excl") and not sample_x.get("tag")
                 and len(retiring_jobs) == len(slots) and len(slots) > 0)
    if can_match:
        by_c_ret, by_c_sl = {}, {}
        for y in retiring_jobs:
            gs = y.get("gpus") or ()
            if (y.get("hold") or y.get("excl") or len(gs) != 1 or _rel_t1(y) is None
                    or float((y.get("vram") or {}).get(gs[0], 0.0)) > float(sample_x.get("vram") or 0.0) * 1024.0 + 1e-3
                    or y.get("scratch", 0.0) > sample_x.get("scratch", 0.0)
                    or float(y.get("ram") or 0.0) > float(sample_x.get("ram") or 0.0) + 1e-3
                    or float(y.get("cpu") or 0.0) > float(sample_x.get("cpus") or 0.0) + 1e-3):
                can_match = False
                break
            by_c_ret.setdefault(gs[0], []).append(float(_rel_t1(y)))
        if can_match:
            for cs, _ds, _db, _fp in slots:
                by_c_sl[cs[0]["uuid"]] = by_c_sl.get(cs[0]["uuid"], 0) + 1
            if set(by_c_ret) == set(by_c_sl) and all(len(by_c_ret[u]) == by_c_sl[u] for u in by_c_sl):
                for u in by_c_ret:
                    by_c_ret[u].sort()
                pos = {u: 0 for u in by_c_ret}
                out = []
                for cs, ds, _db, _fp in slots:
                    u = cs[0]["uuid"]
                    rt = max(float(t), by_c_ret[u][pos[u]])
                    pos[u] += 1
                    out.append((rt, ds, cs))
                return out, sum(x[0] for x in out) / float(len(out))
    return [(t_clear, ds, cs) for cs, ds, _db, _fp in slots], t_clear


def _fluid_probe_host_domains(h_key, S_base, persist_h, retiring_h, spec_reqs, t, *, model=None, card_cap=None,
                              cap_until=None, cap_init_lanes=None, ps_cache=None, hw_vram=None):
    """单机流体多规格正交性探测与稳态槽位构建的唯一纯实现（simulate 与 backlog_sched 共用，#920）。

    - 单规格：直接单域探针，零额外开销；
    - 1 GPU + 1 纯 CPU：双向验证满载共存零 CPU/RAM/Tag 竞争后拆分为独立并行虚拟域 (h, 'gpu') / (h, 'cpu')；
    - 同域多规格、整机独占共存或资源耦合：返回 None 安全退回精确 DES，绝不串行拖慢另一资源域。"""
    kw = {"model": model, "card_cap": card_cap, "cap_until": cap_until,
          "cap_init_lanes": cap_init_lanes, "ps_cache": ps_cache, "hw_vram": hw_vram}
    if len(spec_reqs) == 1:
        sp, (sx, r0_r, mp) = next(iter(spec_reqs.items()))
        dom = "gpu" if (int(sx.get("ngpu") or 0) > 0 or sx.get("excl") == "host") else "cpu"
        pr = _fluid_probe_host(S_base, persist_h, sx, t, mp, **kw)
        if pr is None:
            return {}
        sl_r, ht0 = _fluid_slot_ready(pr, retiring_h, t, r0_r)
        return {sp: ((h_key, dom), dom, pr, sl_r, ht0)}

    whole, gpu_sp, cpu_sp = [], [], []
    for sp, item in spec_reqs.items():
        sx = item[0]
        if sx.get("excl") == "host":
            whole.append(sp)
        elif int(sx.get("ngpu") or 0) > 0:
            gpu_sp.append(sp)
        else:
            cpu_sp.append(sp)
    if whole or len(gpu_sp) != 1 or len(cpu_sp) != 1:
        return None
    sp_g, sp_c = gpu_sp[0], cpu_sp[0]
    sx_g, r0_g, mp_g = spec_reqs[sp_g]
    sx_c, r0_c, mp_c = spec_reqs[sp_c]
    if sx_g.get("tag") and sx_g.get("tag") == sx_c.get("tag"):
        return None
    pr_g = _fluid_probe_host(S_base, persist_h, sx_g, t, mp_g, **kw)
    pr_c_solo = _fluid_probe_host(S_base, persist_h, sx_c, t, mp_c, **kw)
    if pr_g is None and pr_c_solo is None:
        return {}
    if pr_g is None:
        sl_c, ht0_c = _fluid_slot_ready(pr_c_solo, retiring_h, t, r0_c)
        return {sp_c: ((h_key, "cpu"), "cpu", pr_c_solo, sl_c, ht0_c)}
    if pr_c_solo is None:
        sl_g, ht0_g = _fluid_slot_ready(pr_g, retiring_h, t, r0_g)
        return {sp_g: ((h_key, "gpu"), "gpu", pr_g, sl_g, ht0_g)}
    pr_c_co = _fluid_probe_host(S_base, list(persist_h) + pr_g["placed"], sx_c, t, mp_c, **kw)
    if pr_c_co is None or pr_c_co["n"] < min(mp_c, pr_c_solo["n"]):
        return None
    pr_g_co = _fluid_probe_host(S_base, list(persist_h) + pr_c_co["placed"], sx_g, t, mp_g, **kw)
    if pr_g_co is None or pr_g_co["n"] != pr_g["n"] or abs(pr_g_co["dur_eff"] - pr_g["dur_eff"]) > 1e-6:
        return None
    ret_g0 = [y for y in retiring_h if y.get("gpus") or y.get("excl") == "host"]
    ret_c0 = [y for y in retiring_h if (not y.get("gpus")) or y.get("excl") == "host"]
    ret_g, ret_c = ret_g0, ret_c0
    if ret_g0:
        pr_c_rg = _fluid_probe_host(S_base, list(persist_h) + ret_g0, sx_c, t, mp_c, **kw)
        if pr_c_rg is None or pr_c_rg["n"] < pr_c_co["n"]:
            ret_c = retiring_h
    if ret_c0:
        pr_g_rc = _fluid_probe_host(S_base, list(persist_h) + ret_c0, sx_g, t, mp_g, **kw)
        if pr_g_rc is None or pr_g_rc["n"] != pr_g["n"] or abs(pr_g_rc["dur_eff"] - pr_g["dur_eff"]) > 1e-6:
            ret_g = retiring_h
    sl_g, ht0_g = _fluid_slot_ready(pr_g, ret_g, t, r0_g)
    sl_c, ht0_c = _fluid_slot_ready(pr_c_co, ret_c, t, r0_c)
    return {sp_g: ((h_key, "gpu"), "gpu", pr_g, sl_g, ht0_g),
            sp_c: ((h_key, "cpu"), "cpu", pr_c_co, sl_c, ht0_c)}


def _fluid_agg_add(agg, key, cs_s, ta, tb):
    ag = agg.get(key)
    if ag is None:
        agg[key] = [cs_s, ta, tb]
    else:
        ag[0] += cs_s
        if ta < ag[1]:
            ag[1] = ta
        if tb > ag[2]:
            ag[2] = tb


def _fluid_agg_flush(agg, sim_uacc, sim_cacc, t, t_jump, fl_cont):
    for key, (tot_cs, ta, tb) in agg.items():
        if tb > ta:
            pj = key[0] if isinstance(key, tuple) else key
            avg_c = tot_cs / (tb - ta)
            sim_uacc.add(pj, avg_c, ta, tb, t_jump)
            if sim_cacc is not None and fl_cont:
                ca, cb = max(t, ta), min(t_jump, tb)
                if cb > ca:
                    sim_cacc.add(pj, avg_c, ca, cb, t_jump)


def _fluid_attach_ps(yj, r, t0_j, t1_j, t_jump, model=None, cache=None):
    if r.get("durk") is not None or yj.get("util") is not None:
        d_b = _ps_base_dur(r, model=model, cache=cache)
        if _fin(d_b) and float(d_b) > 0:
            f_b = (t1_j - t0_j) / (float(d_b) * 60.0)
            rem_w = max(0.0, (t1_j - t_jump) / (t1_j - t0_j)) if t1_j > t0_j else 0.0
            yj["_ps"] = [float(t_jump), rem_w, float(d_b) * 60.0, max(0.25, f_b)]


def _fluid_cacc_rows(sim_cacc, rows, t, t_jump):
    for row in rows:
        p, n, a, b = row[:4]
        if p and n > 0:
            s0 = max(t, a)
            e_c = t_jump if b is None else min(t_jump, b)
            if e_c > s0:
                sim_cacc.add(p, n, s0, e_c, t_jump)


class _SimBulk(_SimState):
    def _fluid_collect_sim(self, rej_list):
        t, S, pol = self.t, self.S, self.pol
        if (not FLUID_ENABLED or t - self.now < _C.FLUID_NEAR_S or len(self.out) < _C.FLUID_NEAR_EV
                or self.gangs or S.get("holds") or S.get("gholds") or self._ext_adj):
            return None
        t_mile = self.deps.fluid_limit(min(float(self.now + self.horizon), S.get("renew_resume", float("inf"))))
        if t_mile <= t:
            return None
        if any(y.get("hold") or _rel_t1(y) is None or y.get("_uf_init") or "_cc_init" in y for y in S["jobs"]):
            return None
        rp = S.get("_ext_reg")
        if rp and rp[4] and t < rp[0]:
            return None
        if rp and rp[0] > t:
            t_mile = min(t_mile, float(rp[0]))
        for cu in (self.cap_until or {}).values():
            if _fin(cu) and cu > t:
                t_mile = min(t_mile, float(cu))
        for y in S["jobs"]:
            for ev in y.get("reclaim") or ():
                if ev[0] > t:
                    t_mile = min(t_mile, float(ev[0]))
        for row in self.pruns:
            if len(row) >= 4 and row[3] is not None and row[3] > t:
                t_mile = min(t_mile, float(row[3]))
        bar_reqs = [r for r, _, _ in rej_list if not r.get("hold") and self.stuck_res.get(r["lane"], False) and t - r["since"] >= pol["cap"]]
        fl_rem, fl_spec = {}, {}
        for q in self.queues:
            k = q["key"]
            rem = self.deps.lanes[k].ready
            if not rem or k in self.blocked or k in self.gstuck:
                continue
            if self.resume and t < self.resume[k]:
                t_mile = min(t_mile, self.resume[k])
                continue
            gu = q.get("gpar_until")
            gactive = gu is None or t < gu
            if gu is not None and t < gu and (q.get("wpar") or q.get("gpar") or q.get("gpar_empty")):
                t_mile = min(t_mile, float(gu))
            if gactive and q.get("gpar_empty"):
                return None
            par_q = q.get("par") or 1
            eff_par = min(par_q, (q.get("wpar") if gactive and q.get("wpar") else par_q),
                          (q.get("gpar") if gactive and q.get("gpar") else par_q))
            xb = 0
            for e_ext in q.get("ext") or ():
                if e_ext is None:
                    xb += 1
                elif e_ext > t:
                    xb += 1
                    t_mile = min(t_mile, float(e_ext))
            eff_par -= xb
            if eff_par <= 0:
                continue
            r0 = q["jobs"][rem[0]]
            if _P.job_block(pol, r0, q["project"], q):
                return None
            window = self.deps.lanes[k]
            if window.dk[rem[0]]:
                d0 = self.deps.ready_at(window, rem[0], self.row_since[k].get(rem[0], q["since"]))
                if d0 is not None and d0 > t:
                    t_mile = min(t_mile, d0)
                continue
            if not _fluid_job_ok(r0, q["project"], self.dep_targets, self.sim_live_ram):
                if self.stuck_res.get(k, True):
                    return None
                continue
            keep_min = max(2, min(_C.FLUID_TAIL_ROWS, eff_par))
            if len(rem) <= keep_min:
                if self.stuck_res.get(k, True):
                    return None
                continue
            seg = self.fl_seg.get(k)
            i0 = rem[0]
            if seg is not None and seg[3] <= i0 and (seg[2] is None or i0 < seg[2]):
                sp = seg[0]
                cnt = len(rem) if seg[2] is None else bisect.bisect_left(rem, seg[2])
            else:
                sp = _fluid_spec_id(r0, q.get("allowed"), (par_q > 1) or bool(q.get("cap_new")), cache=self.ps_cache, sig_memo=self.fl_sig_memo)
                cnt, stop_i = 1, None
                while cnt < len(rem):
                    _check_budget()
                    rx = q["jobs"][rem[cnt]]
                    if (not _fluid_job_ok(rx, q["project"], self.dep_targets, self.sim_live_ram)
                            or _fluid_spec_id(rx, q.get("allowed"), (par_q > 1) or bool(q.get("cap_new")), cache=self.ps_cache, sig_memo=self.fl_sig_memo) != sp):
                        stop_i = rem[cnt]
                        break
                    cnt += 1
                self.fl_seg[k] = (sp, r0, stop_i, i0)
            keep_n = min(cnt, max(2, min(_C.FLUID_TAIL_ROWS, eff_par)))
            if cnt <= keep_n:
                if self.stuck_res.get(k, True):
                    return None
                continue
            fl_rem[k] = rem[:cnt - keep_n]
            fl_spec[k] = (sp, r0, q, eff_par)
        if not fl_rem or sum(len(v) for v in fl_rem.values()) < _C.FLUID_MIN_ROWS:
            return None
        if bar_reqs:
            fl_sps = {v[0] for v in fl_spec.values()}
            if len(fl_sps) > 1 or any(r["lane"] not in fl_rem or r.get("excl") in ("gpu", "host") or (r.get("ngpu") or 0) > 1 for r in bar_reqs):
                return None
        for y in S["jobs"]:
            lk_y = y.get("lane") or y["key"]
            if lk_y not in fl_rem and _rel_t1(y) is not None and _rel_t1(y) > t:
                t_mile = min(t_mile, float(_rel_t1(y)))
        if t_mile <= t + 60.0:
            return None
        return t_mile, fl_rem, fl_spec

    def _fluid_commit_sim(self, t_jump, fl_cont, dom_res, fl_rem, fl_spec, q_by_k, dom_info, push):
        S, t, book = self.S, self.t, self.book
        if self.cuse0 is not None and fl_cont:
            for y in S["jobs"]:
                if not y["hold"] and y["project"] and y["cards"] > 0:
                    rt1 = _rel_t1(y)
                    e_c = t_jump if rt1 is None else min(t_jump, rt1)
                    if e_c > t:
                        self.sim_cacc.add(y.get("_fair_key", y["project"]), y["cards"], t, e_c, t_jump)
            _fluid_cacc_rows(self.sim_cacc, self.pruns, t, t_jump)
        keep_jobs = []
        for y in S["jobs"]:
            rt1 = _rel_t1(y)
            if rt1 is not None and rt1 <= t_jump:
                if not y["hold"] and y["project"] and y["cards"] > 0 and rt1 > y["t0"]:
                    self.sim_uacc.add(y.get("_fair_key", y["project"]), y["cards"], y.get("_charge_t", y["t0"]), rt1, t_jump)
            else:
                keep_jobs.append(y)
        self.card_runs = _R.runs()
        S["jobs"] = keep_jobs
        pos_l, proj_agg, emitted_all = {k: 0 for k in fl_rem}, {}, set()
        for done_it, bound_it, em in dom_res:
            emitted_all.update(em)
            for lid, t0_j, t1_j, cs in done_it:
                idx_j = fl_rem[lid][pos_l[lid]]
                pos_l[lid] += 1
                q = q_by_k[lid]
                r = q["jobs"][idx_j]
                rk = _Q.run_key(q, r["name"])
                e = _future_row(r, t0_j, t1_j, cs, q["project"], key=rk, lane=lid, _i=idx_j)
                self.out.append(e)
                self.ends[(q["project"], r["name"])] = t1_j
                self.deps.lanes[lid].ready.remove(idx_j)
                self.deps.lanes[lid].version += 1
                pr_l = dom_info[fl_spec[lid][0]][2]
                if book is not None:
                    book.append(dict(e, **_S.acct_job(dict(r, key=rk, lane=lid, project=q["project"], cards=pr_l["cards"]), cs, t0_j, t1_j, S["cpu_cap"], _S.snap_ngpus(S))))
                if q["project"] and pr_l["cards"] > 0 and t1_j > t0_j:
                    _fluid_agg_add(proj_agg, q["project"], pr_l["cards"] * (t1_j - t0_j), t0_j, t1_j)
                if self.reasons is not None and t0_j > q["since"]:
                    self.r_wait.add(lid)
            for lid, t0_j, t1_j, cs in bound_it:
                idx_j = fl_rem[lid][pos_l[lid]]
                pos_l[lid] += 1
                q = q_by_k[lid]
                r = q["jobs"][idx_j]
                rk = _Q.run_key(q, r["name"])
                pr_l = dom_info[fl_spec[lid][0]][2]
                e = _future_row(r, t0_j, t1_j, cs, q["project"], key=rk, lane=lid, _i=idx_j)
                yj: dict = dict(e, **_S.acct_job(dict(r, key=rk, lane=lid, project=q["project"], cards=pr_l["cards"]), cs, t0_j, t1_j, S["cpu_cap"], _S.snap_ngpus(S)),
                          **({"cap_new": True} if q.get("cap_new") else {}),
                          **_ps_job_meta(r))
                yj["_out"], yj["_ea_i"] = e, len(self.ends_at)
                _fluid_attach_ps(yj, r, t0_j, t1_j, t_jump, cache=self.ps_cache)
                if book is not None:
                    bk: dict = dict(yj, **({"vram": dict(yj["vram"])} if yj.get("vram") else {}))
                    if yj.get("_ps"):
                        bk["_ps_d0"] = float(yj["_ps"][2])
                    yj["_book"] = bk
                    book.append(bk)
                S["jobs"].append(yj)
                self.out.append(e)
                self.ends_at.append(t1_j)
                self.ends[(q["project"], r["name"])] = t1_j
                self.deps.lanes[lid].ready.remove(idx_j)
                self.deps.lanes[lid].version += 1
                push(t1_j)
                if self.cuse0 is not None and fl_cont and q["project"] and pr_l["cards"] > 0 and t_jump > max(t, t0_j):
                    self.sim_cacc.add(q["project"], pr_l["cards"], max(t, t0_j), t_jump, t_jump)
                if self.reasons is not None and t0_j > q["since"]:
                    self.r_wait.add(lid)
        _fluid_agg_flush(proj_agg, self.sim_uacc, self.sim_cacc if self.cuse0 is not None else None, t, t_jump, fl_cont)
        if self.reasons is not None and fl_cont and len(fl_spec) > 1:
            for lid in emitted_all:
                self.r_fair[lid] = self.r_fair.get(lid, 0) + 1
        self.smemo.clear()
        self.prev_t = t_jump
        if self.cuse0 is not None:
            self.prev_contended = fl_cont
        return t_jump

    def _try_fluid_sim(self, rej_list, push):
        if self.pol.get("max_job_min") or any(c.get("max_job_min") for c in self.pol.get("claim") or ()):
            return None
        if self.pol.get("fair_scope") or self.pol.get("fair_exempt_projects"):
            return None
        if any(q.get("per_host") for q in self.queues):
            return None
        got = self._fluid_collect_sim(rej_list)
        if got is None:
            return None
        t_mile, fl_rem, fl_spec = got
        t, S, pol = self.t, self.S, self.pol
        rp_f = S.get("_ext_reg")
        persist = [y for y in S["jobs"] if _rel_t1(y) is None or _rel_t1(y) > t_mile]
        fail_key = (tuple(sorted((k, v[0], v[3]) for k, v in fl_spec.items())),
                    bool(rp_f and rp_f[4] and t < rp_f[0]),
                    tuple(sorted((self.cap_until or {}).items())), len(persist))
        if self.fl_fail is not None and self.fl_fail[0] == fail_key and t < self.fl_fail[1]:
            return None
        retiring = [y for y in S["jobs"] if _rel_t1(y) is not None and t < _rel_t1(y) <= t_mile]
        spec_reqs, fl_par_map = {}, {}
        for k, (sp, r0, q, eff_par) in fl_spec.items():
            n_pers_k = sum(1 for y in persist if (y.get("lane") or y["key"]) == k)
            fl_par_k = eff_par - n_pers_k
            if fl_par_k <= 0:
                continue
            fl_par_map[k] = fl_par_k
            if sp not in spec_reqs:
                sx = dict(r0, key=_Q.run_key(q, r0["name"]), lane=k, project=q["project"],
                          allowed=q.get("allowed"), par=q.get("par") or 1, par_lvl=q.get("par_lvl") or 0,
                          **({"cap_new": True} if q.get("cap_new") else {}))
                spec_reqs[sp] = [sx, r0, fl_par_k]
            else:
                spec_reqs[sp][2] += fl_par_k
        if not spec_reqs:
            return None
        dom_info = _fluid_probe_host_domains("_", S, persist, retiring, {sp: tuple(v) for sp, v in spec_reqs.items()}, t,
                                             card_cap=self.card_cap, cap_until=self.cap_until,
                                             cap_init_lanes=self.cap_init_lanes, ps_cache=self.ps_cache)
        if dom_info is None:
            self.fl_fail = (fail_key, t_mile)
            return None
        if not dom_info:
            return None
        self.fl_fail = None
        own_projs = set(pol.get("owner_projects") or ())
        fl_lanes, host_t0, dom_slots, dom_meta, dom_cut_s, ret_by_lane = [], {}, {}, {}, {}, {}
        max_cut_s = 0.0
        for k, fl_par_k in fl_par_map.items():
            sp, r0, q, _ep = fl_spec[k]
            if sp not in dom_info:
                continue
            vh, dom, pr, sl_r, ht0 = dom_info[sp]
            host_t0[vh] = ht0
            dom_slots.setdefault(vh, {})[sp] = sl_r
            dom_meta.setdefault(vh, {})[k] = (sp, pr["dur_eff"])
            dom_cut_s.setdefault(vh, {})[k] = pr["cut_s"]
            ret_by_lane[k] = [(vh, float(_rel_t1(y))) for y in retiring if (y.get("lane") or y["key"]) == k]
            if pr["cut_s"] > max_cut_s:
                max_cut_s = pr["cut_s"]
            fl_lanes.append({"id": k, "project": q["project"], "owner_prio": bool(q["project"] in own_projs),
                             "focus": bool(q["project"] in self.focus), "par": fl_par_k, "avail": len(fl_rem[k]),
                             "domain": dom, "hosts": {vh: (pr["n"], pr["dur_eff"], pr["cards"])},
                             "since": self.row_since[k].get(fl_rem[k][0], q["since"])})
        if not fl_lanes:
            return None
        cut_u = S.get("cut")
        cut_h = float(cut_u[0]) if (cut_u and cut_u[0] is not None) else None
        if cut_h is not None and cut_h > t:
            t_cm = cut_h - 2.0 * max_cut_s
            t_mile = min(t_mile, t_cm if t_cm > t + 60.0 else cut_h)
        cur_u = self._used()
        fl_cont = _S.contended_from(pol, self._cur_active_runs() + [(L["project"], 1.0) for L in fl_lanes if L["project"]], (), now=t)
        cur_cu = self._cused(fl_cont) if self.cuse0 is not None else None
        plan = _P.fluid_plan(fl_lanes, host_t0, t, t_mile, pol, cur_u, cur_cu)
        if not plan:
            return None
        t_jump = plan["t_jump"]
        init_pq_by_vh = {}
        for lid, pm_l in plan["permits"].items():
            for vh_a, rts_a in _P.fluid_assign_init_pq(pm_l, fl_par_map[lid], ret_by_lane.get(lid) or ()).items():
                init_pq_by_vh.setdefault(vh_a, {})[lid] = rts_a
        dom_res, tot_em = [], 0
        for vh in sorted(host_t0):
            cnt_h = {lid: ch[vh] for lid, ch in plan["counts"].items() if vh in ch and ch[vh] > 0}
            if not cnt_h:
                continue
            pm_h = {lid: pm[vh] for lid, pm in plan["permits"].items() if vh in pm}
            di, bi, _sk, em = _P.fluid_emit_host(t_jump, dom_slots[vh], dom_meta[vh], cnt_h, pm_h,
                                                 cut_h=cut_h, cut_s_map=dom_cut_s[vh], init_pq=init_pq_by_vh.get(vh), check_budget=_check_budget)
            if em:
                dom_res.append((di, bi, em))
                tot_em += sum(em.values())
        if tot_em < 1:
            return None
        return self._fluid_commit_sim(t_jump, fl_cont, dom_res, fl_rem, fl_spec, {q["key"]: q for q in self.queues}, dom_info, push)
