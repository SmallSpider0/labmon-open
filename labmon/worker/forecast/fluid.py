"""推演：单机状态与两种推演共用的流体聚合。"""
import bisect
from . import frontier as _F, res_index as _R
from .. import common as _C, crash as _CR, deps as _DP, runtime as _RT, pure as _P, queue as _Q, sched as _S
from ..pure import _fin, _rel_t1
from .pool.bulk import _fluid_job_ok
from .pool.placement import _Placement
from .base import (
    FLUID_ENABLED, _apply_sim_gates, _check_budget, ext_paused,
    _lane_ends, _reasons, _limits, _refresh_parallel, _SIM_EPHEMERAL_KEYS, _init_card_cap, _init_ufull,
)
from .rate import (
    dur_on, _future_row, _ps_base_dur, _ps_dur_parts, _ps_factor, _ps_job_meta, _scaled_cut,
    _fluid_spec_id, _bind_limits, _ps_launch_hook, _ps_recalc, _run_clock, _ps_apply_t1, _ps_init_live,
)
from .snapshot import _apply_ext_reg, _norm_ext_reg, sim_snapshot
from .windows import _stuck_reason, _DepWindows, _resume_at, _fluid_dep_targets, _sim_dead_deps


def _fluid_probe_host(S_base, persist_jobs, sample_x, t, max_par, *, model=None, card_cap=None,
                      cap_until=None, cap_init_lanes=None, ps_cache=None, hw_vram=None, indexed=False):
    """复用唯一 place / _apply_sim_gates / _ps_factor 探针测算单机稳态物理槽位与 PS 耗时（#920/#922）。"""
    # 稳态只量长期容量，不能把单次启动的观察窗外推到整个远景。
    S_p: dict = dict(S_base, jobs=list(persist_jobs), par_t={}, holds={}, gholds={}, gpu_cpu_dyn=0.0)
    ng = int(sample_x.get("ngpu") or 0)
    if ng > 0:
        lim = min(max(1, int(max_par)), max(1, len(S_p.get("cards") or ()) * _C.CONC_MAX))
    else:
        cr = S_p.get("cpu_room") or 0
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
        # 只有联合房间提供完整的卡级索引字段。每次补位后换一份快照。
        if indexed:
            S_p["jobs"] = _S._CardJobs(S_p["jobs"])
        cs, _, _ = _S.place(xr, S_p, t)
        if cs is None:
            break
        yj = dict(_S.acct_job(dict(xr, cards=cards_job), cs, t, t + float(xr["dur"]) * 60.0, S_p["cpu_cap"], _S.snap_ngpus(S_p)),
                  **({"cap_new": True} if xr.get("cap_new") else {}),
                  **_ps_job_meta(xr))
        S_p["jobs"] = S_p["jobs"] + [yj]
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
    kw: dict = {"model": model, "card_cap": card_cap, "cap_until": cap_until,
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


class _SimState:
    def __init__(self, now, snap, queues, focus, cut=None, horizon=None, pol=None, use=None, ends=None, dead=(),
                 on_dep=None, gangs=None, first=None, card_cap=None, owner_extra=None, book=None, cuse=None,
                 peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None,
                 card_cap_until=None, reasons=None, live_out=None, _ext_adj=None, ext_reg=None, keep_owner=False, prev_place=None, syncing=()):
        self.now, self.snap, self.queues, self.focus, self.cut = now, snap, queues, focus, cut
        self.prev_place = prev_place or {}
        self.syncing = syncing
        self.resume = {q["key"]: _resume_at(snap, q, now) for q in queues} if snap.get("target_pause") else {}
        self.horizon = _C.FORECAST_S if horizon is None else horizon
        self.pol = pol or _C.POLICY
        self.use0, self.ends, self.dead = use or {}, dict(ends or {}), dead
        self.on_dep, self.gangs, self.first = on_dep, gangs or {}, first
        self.card_cap, self.owner_extra, self.keep_owner, self.book = card_cap, owner_extra, keep_owner, book
        self.cuse0 = None if cuse is None else dict(cuse)
        self.pruns, self.pwait = [r for raw in peer_runs or () if (r := _S.fair_run(raw, self.pol)) is not None], set(peer_wait or ())
        self.reasons, self.live_out, self._ext_adj = reasons, live_out, _ext_adj
        S = self.S = sim_snapshot(snap, cut, self.gangs, first, owner_extra=owner_extra, keep_owner=keep_owner)
        S["pol"] = self.pol
        if ext_reg is not None:
            nr = _norm_ext_reg(ext_reg)
            if nr:
                S["_ext_reg"] = nr
            else:
                S.pop("_ext_reg", None)
        S["sim_util_gate"] = True
        if not isinstance(S.get("ufull_init"), dict):
            _init_ufull(S, S["jobs"], S.get("ufull") or S.get("ufull_init"))
        if S.get("clock_full"):
            measured = {}
            _init_ufull(measured, S["jobs"], set(S["clock_full"]) - set(card_cap_until or ()))
            S["clock_init"] = measured["ufull_init"]
        self.cap_init_lanes, self.cap_until = _init_card_cap(S["jobs"], card_cap, card_cap_until, now)
        self.sim_live_ram = (dict(live_ram) if live_ram is not None
                             else _S.live_ram_peaks(S["jobs"], now=now,
                                                    mem={"oom_kill": S.get("oom_kill")} if S.get("oom_kill") is not None else None,
                                                    skip_local=bool(S.get("ram_oom_cool")) or _S.ram_in_oom_cool(S, now)))
        self.dset = _sim_dead_deps(queues, self.ends, dead, dead_deps)
        self.out, self.freed, self.last, self.blocked = [], [], {}, {}
        self.gstuck, self.stuck_res = {}, {}
        self.row_since = {q["key"]: {} for q in queues}
        self.base_rs_map = {q["key"]: dict(q["row_since"]) if isinstance(q.get("row_since"), dict) else None for q in queues}
        self.init_done = False
        self.init_unk_n = sum(1 for y in S["jobs"] if not y.get("hold") and y.get("est_end"))
        self.init_ext_n = max(int(S.get("ext_n") or 0), 1 if (S.get("_ext_reg") and S["_ext_reg"][4]) else 0)
        self.r_wait, self.r_caps, self.r_fair, self.r_cut = set(), {}, {}, set()
        self.ps_cache, self.ends_at, self.smemo = {}, [], {}
        self.sim_uacc = _S.DecayAcc(self.pol["hl"], now)
        self.sim_cacc = _S.DecayAcc(self.pol["hl"], now) if self.cuse0 is not None else None
        self.dep_targets = _fluid_dep_targets(_F.dependency_lanes(queues))
        self.fl_sig_memo, self.fl_seg, self.fl_fail = {}, {}, None
        self.t, self.prev_t, self.prev_contended = now, now, False
        self.push_fn, self.rest, self.first_tick = None, (), True
        self.card_runs = _R.runs()
        self._init_live_jobs()
        self.deps = _DepWindows(queues, now, self.ends, dead, self.dset)
        _run_clock(S["jobs"], S, now, self._sync_ps_sim)

    def _init_live_jobs(self):
        S, now, live_out, _ext_adj = self.S, self.now, self.live_out, self._ext_adj
        for y in S["jobs"]:
            if y.get("project") and y.get("name"):
                self.ends.setdefault((y["project"], y["name"]), y.get("t1"))
            y["_fair_key"] = _P.fair_project(self.pol, y.get("project"), y.get("fair_owner"))
            if not _S.same_source(y, self.pol) or not _P.fair_chargeable(self.pol, y.get("project"), y, legacy=True):
                # 仅清推演副本的份额，绑卡与资源占用保留到任务结束。
                y["cards"] = 0.0
            elif not y["hold"] and y.get("project") and "gpu_s" in (y.get("use") or {}) and now > y["t0"]:
                # 已跑段只结一次，后续推演按当前份额从 now 起算，不改用于估时的原开跑时刻。
                past = next(_S.run_parts(_S.run_row(y, y["cards"], now, now)))
                self.sim_uacc.add(y["_fair_key"], *past[1:], now)
                y["_charge_t"] = now
            if "reclaim" not in y:
                rc = _S.job_reclaim_events(y, now, S, vrel_ok=bool(y.get("vrel_ok")), tail_min=y.get("v_tail"), end_t=_rel_t1(y))
                if rc:
                    y["reclaim"] = rc
        if live_out is not None:
            for src, y in zip(self.snap["jobs"], S["jobs"]):
                ly = {k: v for k, v in src.items() if k not in _SIM_EPHEMERAL_KEYS}
                if y.get("reclaim"):
                    ly["reclaim"] = [list(ev) for ev in y["reclaim"]]
                if y.get("_vtail_s"):
                    ly["_vtail_s"] = y["_vtail_s"]
                y["_live_i"] = len(live_out)
                live_out.append(ly)
        _ps_init_live(S["jobs"], now, cache=self.ps_cache)
        if live_out is not None:
            for y in S["jobs"]:
                if y.get("_ps") and y.get("_live_i") is not None:
                    d0_eff = y["_ps"][1] * y["_ps"][2]
                    if _fin(d0_eff) and d0_eff > 0:
                        live_out[y["_live_i"]]["_ps_d0"] = float(d0_eff)
        if _ext_adj:
            for y in S["jobs"]:
                adj = _ext_adj.get((y["key"], y["name"]))
                if not adj or adj[0] is None or adj[0] <= now:
                    continue
                if y.get("t1") is not None:
                    y["t1"] = adj[0]
                elif y.get("est_t1") is not None:
                    y["est_t1"] = adj[0]
                if y.get("t1") is not None and y.get("project") and not y.get("hold"):
                    self.ends[(y["project"], y["name"])] = adj[0]
                if adj[1] is not None and y.get("reclaim"):
                    for ev in y["reclaim"]:
                        if ev[1] == "vram":
                            ev[0] = adj[1]
                            break
                y.pop("_ps", None)
                if len(adj) > 2:
                    y["_ext_clock"] = adj[2]

    def _cur_active_runs(self):
        return [_S.run_row(y, y["cards"], _rel_t1(y), self.t) for y in self.S["jobs"]
                if not y["hold"] and y["project"] and y["cards"] > 0] + self.pruns

    def _is_contended_at(self, cur_t, cur_reqs):
        wp = _S.wait_gpu_projs(cur_reqs)
        if cur_t <= self.now + 1e-6 and self.pwait:
            wp |= self.pwait
        return _S.contended_from(self.pol, self._cur_active_runs(), wp, now=cur_t)

    def _used(self):
        t, pol = self.t, self.pol
        d = 0.5 ** ((t - self.now) / pol["hl"])
        u = {p: v * d for p, v in self.use0.items()}
        for p, v in self.sim_uacc.value(t).items():
            u[p] = u.get(p, 0.0) + v
        live_rows: list = [[y.get("_fair_key", y["project"]), y["cards"], y.get("_charge_t", y["t0"]), _rel_t1(y)]
                     for y in self.S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0]
        if pol.get("fair_scope"):
            live_rows.extend(self.pruns)
        if live_rows:
            for p, v in _S.usage(live_rows, t, pol["hl"], default_min=_C.DEFAULT_CHARGE_MIN).items():
                u[p] = u.get(p, 0.0) + v
        return u

    def _cused(self, cur_contended):
        assert self.cuse0 is not None and self.sim_cacc is not None
        t, pol = self.t, self.pol
        d = 0.5 ** ((t - self.now) / pol["hl"])
        cu = {p: v * d for p, v in self.cuse0.items()}
        for p, v in self.sim_cacc.value(t).items():
            cu[p] = cu.get(p, 0.0) + v
        fut = self._future_charges(t, cur_contended)
        if fut:
            cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
        return cu

    def _future_charges(self, t, cur_contended):
        fut = [(y.get("_fair_key", y["project"]), y["cards"], max(y["t0"], t), _rel_t1(y), [])
               for y in self.S["jobs"] if cur_contended and not y["hold"] and y["project"] and y["cards"] > 0
               and (_rel_t1(y) is None or _rel_t1(y) > t)]
        fut += [(row[0], row[1], max(row[2], t), row[3], [])
                for row in self.pruns if _S.run_contended(row, cur_contended) and len(row) >= 4
                and row[0] and row[1] > 0 and (row[3] is None or row[3] > t)]
        return fut

    def _sync_ps_sim(self, y, new_t1, new_vrel_t):
        _ps_apply_t1(y, new_t1, new_vrel_t, self.deps.set_end, ends_at=self.ends_at, live_out=self.live_out)
        self.smemo.clear()
        if self.push_fn is not None:
            for ts_p in (new_t1, new_vrel_t):
                if ts_p is not None and ts_p > self.t:
                    self.push_fn(ts_p)


class _SimBulk(_SimState):
    deferred: bool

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
        if ext_paused(rp, t):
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
        if self.sim_cacc is not None and fl_cont:
            self._charge_jobs(self.sim_cacc, t, t_jump)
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
                    ext_paused(rp_f, t),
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

    def _charge_jobs(self, acc, start, stop):
        for y in self.S["jobs"]:
            if y["hold"] or not y["project"] or y["cards"] <= 0:
                continue
            at = _rel_t1(y)
            end = stop if at is None else min(stop, at)
            if end > start:
                acc.add(y.get("_fair_key", y["project"]), y["cards"], start, end, stop)

    def _advance_clock(self, cur_t):
        self.t = cur_t
        if self.first_tick:
            self.first_tick = False
        else:
            if self.sim_cacc is not None and cur_t > self.prev_t:
                pt = self.prev_t
                if self.prev_contended:
                    self._charge_jobs(self.sim_cacc, pt, cur_t)
                rows = (row for row in self.pruns if _S.run_contended(row, self.prev_contended))
                _fluid_cacc_rows(self.sim_cacc, rows, pt, cur_t)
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

    def _fluid_step(self, rej, push):
        limit = _limits.get()
        if self.deferred or (limit and limit.cancelled and self.t - self.now <= limit.near_s):
            return None
        return self._try_fluid_sim(rej, push)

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
            end_by = _lane_ends(self.out)
            for q in self.queues:
                k = q["key"]
                waited = k in self.r_wait or k in stuck
                estimated = waited or self.init_unk_n and any((y.get("lane") or y["key"]) == k and y.get("est_end") for y in self.snap.get("jobs") or ())
                cut = self.cut and not self.S.get("renew_resume") and self.cut[0]
                cuts = [cut] if cut and (k in self.r_cut or end_by.get(k, 0) > cut) else []
                _reasons(self.reasons, k, waited, self.init_ext_n, self.init_unk_n if estimated else 0,
                         cuts, self.r_fair.get(k), self.r_caps.get(k))
        return self.out, stuck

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

    def _fluid_requests(self, t, t_mile, fl_info):
        fl_par_map, by_host_specs = {}, {}
        for lk, (s, sp, r0, eff_par, _av, _hi) in fl_info.items():
            fl_par_l = eff_par - sum(1 for x in s["run"] if x[2] is not None and x[2] > t_mile)
            if fl_par_l <= 0:
                continue
            fl_par_map[lk] = fl_par_l
            for h in s["hosts"]:
                V = self.H[h]
                if V.ext_paused(t):
                    continue
                if V.card_cap and not V._cc_ready:
                    V.init_cc(t)
                hm = by_host_specs.setdefault(h, {})
                if sp not in hm:
                    xh = V.spec_for(r0, cache=self.ps_cache)
                    hm[sp] = [self._cand_job(s, xh, t), xh, fl_par_l]
                else:
                    hm[sp][2] += fl_par_l
        return fl_par_map, by_host_specs

    def _fluid_probe_bl(self, t, t_mile, fl_info):
        fl_par_map, by_host_specs = self._fluid_requests(t, t_mile, fl_info)
        host_doms = {}
        for h, sreqs in by_host_specs.items():
            V = self.H[h]
            persist_h = V.active_at(t) + [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t_mile]
            retiring_h = [y for y in V.jobs if _rel_t1(y) is not None and t < _rel_t1(y) <= t_mile]
            res_d = _fluid_probe_host_domains(h, V._base_snap(t), persist_h, retiring_h, {sp: tuple(v) for sp, v in sreqs.items()}, t,
                                              model=V.model, card_cap=V.card_cap, cap_until=V.cap_until,
                                              cap_init_lanes=V.cap_init_lanes, ps_cache=self.ps_cache, hw_vram=V.hw_vram)
            if res_d is None:
                return None
            host_doms[h] = res_d
        return self._fluid_domains(t, t_mile, fl_info, fl_par_map, host_doms)

    def _fluid_domains(self, t, t_mile, fl_info, fl_par_map, host_doms):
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
            ret_by_lane[lk] = self._retiring(s, dom_l, t, t_mile)
            rs_head = s["row_since"].get(head_i, s["since"]) if head_i is not None else s["since"]
            fl_lanes.append({"id": lk, "project": L["project"], "owner_prio": bool(L["project"] in own_projs),
                             "focus": bool(L["project"] in self.focus), "par": fl_par_l, "avail": avail_n,
                             "domain": dom_l, "hosts": hmap, "since": rs_head})
        if not fl_lanes:
            return None
        t_mile = self._cut_mile(t, t_mile, host_max_cut)
        return t_mile, fl_lanes, fl_par_map, host_t0, host_doms, dom_slots, dom_meta, dom_cut_s, ret_by_lane

    @staticmethod
    def _retiring(s, domain, t, stop):
        return [((x[3], domain) if x[3] is not None else None, float(x[2]))
                for x in s["run"] if x[2] is not None and t < x[2] <= stop]

    def _cut_mile(self, t, t_mile, host_max_cut):
        for h, mc in host_max_cut.items():
            cut_u = self.H[h].S.get("cut")
            if cut_u and cut_u[0] is not None and cut_u[0] > t:
                t_cm = float(cut_u[0]) - 2.0 * mc
                t_mile = min(t_mile, t_cm if t_cm > t + 60.0 else float(cut_u[0]))
        return t_mile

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

    def _bulk_blocked(self):
        if self.has_moves or self.has_repairs or any(s["L"].get("per_host") for s in self.st):
            return True
        if any(v.S["pol"].get("max_job_min") or v.S["pol"].get("claim") for v in self.H.values()):
            return True
        return self.has_limits and any(
            _P.job_block(self.H[h].S["pol"], s["L"]["jobs"][s["left"][0]], s["L"]["project"], s["L"])
            for s in self.st if s["left"] for h in s["hosts"])

    def _try_fluid_bl(self, t, barriers, cands, cur_u, cur_cu, push):
        if self._bulk_blocked():
            return None
        got = self._fluid_collect_bl(t, barriers, cands)
        if got is None:
            return None
        return self._bulk_plan(t, cur_u, cur_cu, push, *got)

    def _bulk_plan(self, t, cur_u, cur_cu, push, t_mile, fl_info):
        fail_key = (tuple(sorted((lk, v[1], v[3]) for lk, v in fl_info.items())),
                    tuple(sorted((h, V.ext_paused(t), V.ext_t,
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
        return self._bulk_emit(t, cur_u, cur_cu, push, fl_info, probed)

    def _bulk_emit(self, t, cur_u, cur_cu, push, fl_info, probed):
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
        remote_priv = self._remote_private(fl_info, st_by_k)
        per_dom_res, tot_emitted = {}, 0
        for vh in sorted(host_t0):
            items = self._emit_domain(t, vh, plan, dom_slots, dom_meta, dom_cut_s, remote_priv, init_pq_by_vh)
            if items and items[-1]:
                per_dom_res[vh] = items
                tot_emitted += sum(items[-1].values())
        if tot_emitted < 1:
            return None
        return self._fluid_commit_bl(t, t_jump, fl_cont, fl_info, st_by_k, host_doms, per_dom_res, tot_emitted, push)

    def _remote_private(self, fl_info, st_by_k):
        return {lk for lk in fl_info if st_by_k[lk]["L"].get("_priv") and st_by_k[lk]["L"]["hosts"][0] not in self.private}

    def _emit_domain(self, t, vh, plan, dom_slots, dom_meta, dom_cut_s, remote_priv, init_pq_by_vh):
        cnt_h = {lid: ch[vh] for lid, ch in plan["counts"].items() if vh in ch and ch[vh] > 0}
        if not cnt_h:
            return
        pm_h = {lid: pm[vh] for lid, pm in plan["permits"].items() if vh in pm}
        V = self.H[vh[0]]
        cut_u = V.S.get("cut")
        cut_h = float(cut_u[0]) if (cut_u and cut_u[0] is not None) else None
        fut_own = V.future(t)
        return _P.fluid_emit_host(plan["t_jump"], dom_slots[vh], dom_meta[vh], cnt_h, pm_h,
                                  cut_h=cut_h, cut_s_map=dom_cut_s[vh],
                                  no_cross_t=fut_own[0] if fut_own else None,
                                  skip_done_lanes=remote_priv, init_pq=init_pq_by_vh.get(vh), check_budget=_check_budget)
