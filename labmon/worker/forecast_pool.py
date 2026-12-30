"""推演：共享积压、同伴私有行编解码、联合调度与分量选主。"""
from collections import Counter
import bisect
import heapq
import re
from . import common as _C
from . import forecast_frontier as _F
from . import forecast_wake as _W
from . import crash as _CR
from . import pure as _P
from . import plan_view as _PV
from .pure import _fin, _norm_cr_spec, _rel_t1
from . import queue as _Q
from . import deps as _DP
from . import sched as _S
from . import runtime as _RT
from .forecast_base import (
    FLUID_ENABLED, RESERVE_REUSE, STICKY_FAR_S, _apply_sim_gates, _add_cap, _check_budget, _dyn_wpar_allowed, _iint, _near_place,
    _forecast_work, _priv_lanes, _refresh_parallel, _soft_expired, _sticky_release,
)
from .forecast_rate import (
    _cr_wire, _fluid_agg_add, _fluid_agg_flush, _fluid_attach_ps, _fluid_dep_targets,
    _fluid_job_ok, _fluid_probe_host_domains, _fluid_spec_id, _make_pk_durk, _ps_apply_t1, _ps_cr_of, _ps_dur_parts,
    _future_row, _bind_limits, _run_clock, _run_fields, _ps_factor, _ps_init_job, _ps_init_live, _ps_job_meta, _ps_k_of, _ps_launch_hook, _ps_needs_clock, _ps_recalc,
)
from .forecast_room import _RoomHost, _priv_ri, _single_gpu_indexable
from .forecast_engine import _DepWindows, _resume_at, _sim_dead_deps, _stuck_reason


_PRIV_NOFOLD = frozenset(("d", "da", "nm", "rs", "g"))


def _pack_priv(qs, run_by_lane=None, model=None, ref_names=None, dkc=None, dead_deps=None, live_ram=None):
    """压缩本机私有队列为 shared_room['priv']（#920）。"""
    if ref_names is None:
        ref_names = _fluid_dep_targets(qs)
    out, dkc, refs = [], ({} if dkc is None else dkc), set(ref_names or ()) | set(dead_deps or ())
    for q in _priv_lanes(qs):
        js = q["jobs"]
        p, rsm, rows, s0, is_par = q.get("project"), q.get("row_since") or {}, [], float(q.get("since") or 0), (q.get("par") or 1) > 1
        for x in js:
            hd, opt = bool(x.get("hold")), {}
            if x.get("scratch"):
                opt["sc"] = x["scratch"]
            if x.get("joint_error"):
                opt["je"] = x["joint_error"]
            if x.get("scratch_error"):
                opt["se"] = x["scratch_error"]
            if x.get("known_short"):
                opt["ks"] = True
            if x.get("timeout_min"):
                opt["tm"] = x["timeout_min"]
            if x.get("admit_min") is not None:
                opt["am"] = x["admit_min"]
            fl = (("h" if hd else "") + ("m" if x.get("miss") else "") + ("s" if x.get("share_gpu") else "") + ("V" if _S.is_hint_src(x.get("src")) else "")
                  + ("G" if _S.is_ram_hint_guard(x.get("ram_src")) else "R" if _S.is_hint_src(x.get("ram_src")) else "")
                  + ("C" if _S.is_hint_src(x.get("cpu_src")) else ""))
            du_s, cu_s, base = x.get("dur"), x.get("cut"), x.get("cut_base")
            if not hd:
                for ok, xk, rd in (("u", "util", 0), ("vt", "v_tail", 1)):
                    if _fin(x.get(xk)) and float(x[xk]) > 0:
                        opt[ok] = round(float(x[xk]), rd) if rd else round(float(x[xk]))
                cr_s = _norm_cr_spec(x.get("c_ref"))
                if (x.get("ngpu") or 0) > 0 and x.get("durk") is not None:
                    d1, c1, _, base = _ps_dur_parts(x["durk"], 1, model, du_s, cu_s, dkc, fallback_cr=cr_s)
                    if _fin(d1) and d1 > 0:
                        du_s = float(d1)
                        if _fin(c1) and c1 > 0:
                            cu_s = float(c1)
                    km = _ps_k_of(x["durk"], du_s, model, dkc)
                    if km:
                        opt["pk"] = km
                    cr_s = _ps_cr_of(x["durk"], du_s, model, dkc, fallback_cr=cr_s)
                if (x.get("ngpu") or 0) > 0:
                    if base is not None:
                        opt["cb"] = base
                    cr_w = _cr_wire(cr_s)
                    if cr_w is not None:
                        opt["cr"] = cr_w
            if x.get("gang"):
                opt["g"] = str(x["gang"])
            ds = _DP.dep_keys(x, p)
            if ds:
                for dk_k, a_f in (("d", False), ("da", True)):
                    dv = [[dp, dn] for dp, dn, a in ds if a == a_f]
                    if dv:
                        opt[dk_k] = dv
            nm = x.get("name")
            if nm and ((p, nm) in refs or (is_par and (ds or x.get("canary_pool")))):
                opt["nm"] = nm
            elif not hd and nm and float(x.get("ram") or 0.0) > 0.0 and _S.is_hint_src(x.get("ram_src")):
                if live_ram is None or _C.hist_key({"project": p, "name": nm, "tag": x.get("tag")}, "tag_name" if x.get("tag") else "name") in live_ram:
                    bn = _C.base_name(nm)
                    if bn:
                        opt["bn"] = bn
            if nm and nm in rsm and _fin(rsm[nm]):
                opt["rs"] = float(rsm[nm])
            core = [int(x.get("ngpu") or 0), round(float(x.get("vram") or 0.0), 2), round(float(x.get("ram") or 0.0), 2),
                    round(float(x.get("cpus") or 0.0), 2), x.get("excl"), x.get("tag"),
                    None if du_s is None else round(float(du_s), 1),
                    None if cu_s is None else round(float(cu_s), 1), fl]
            po = rows[-1][10] if rows and len(rows[-1]) > 10 else {}
            if rows and not ((opt.keys() | po.keys()) & _PRIV_NOFOLD) and rows[-1][1:10] == core and po == opt:
                rows[-1][0] += 1
            else:
                rows.append([1] + core + ([opt] if opt else []))
        item = {"p": p, "s": s0, "j": rows}
        for fk, qk in (("par", "par"), ("ph", "per_host"), ("wp", "wpar"), ("gp", "gpar"), ("pl", "par_lvl")):
            v_i = q.get(qk)
            if _iint(v_i) and v_i > (1 if fk == "par" else 0):
                item[fk] = v_i
        if _fin(q.get("gpar_until")):
            item["gu"] = float(q["gpar_until"])
        for fk, qk in (("ge", "gpar_empty"), ("cn", "cap_new")):
            if q.get(qk):
                item[fk] = 1
        if q.get("allowed") is not None:
            item["al"] = list(q["allowed"])
        ri = (run_by_lane or {}).get(q.get("key"))
        if ri:
            item["ri"] = list(ri)
        out.append(item)
    return out


def _unpack_priv(h_id, priv, V, now):
    """解析 shared_room['priv'] 为惰性私有车道（#920）。"""
    out, ng_h = [], _S.snap_ngpus(V.S)
    pi_ok = lambda v, lo=0: int(v) if _iint(v) and v > lo else None
    for k, h in V.repairs.items():
        if "priv_i" in h:
            V.repairs[k] = dict(h, lane="_priv:%s:%d" % (h_id, h["priv_i"]))
    for pi, pl in enumerate(priv or ()):
        if not isinstance(pl, dict) or not isinstance(pl.get("j"), list):
            continue
        proj, par = pl.get("p"), min(pi_ok(pl.get("par"), 1) or 1, _C.PAR_MAX)
        since = float(pl["s"]) if _fin(pl.get("s")) else float(now)
        al = [int(c) for c in pl["al"] if _iint(c)] if isinstance(pl.get("al"), list) else None
        chunks, p_nms, p_deps, oi0 = [], [], [], 0
        for r in pl["j"]:
            if not isinstance(r, (list, tuple)) or len(r) < 10 or not _fin(r[0]):
                continue
            cnt = max(0, int(r[0]))
            if not cnt:
                continue
            ng, vr, rm, cp, ex, tg, du, cu, fl = int(r[1] or 0), float(r[2] or 0.0), float(r[3] or 0.0), float(r[4] or 0.0), r[5], r[6], r[7], r[8], str(r[9] or "")
            opt = r[10] if len(r) > 10 and isinstance(r[10], dict) else {}
            hd = "h" in fl
            du_f = float(du) if _fin(du) else None
            cu_f = float(cu) if _fin(cu) else (du_f * _C.DUR_MARGIN if du_f is not None else None)
            fd = lambda ds: [("%s/%s" % (x[0], x[1]) if x[0] != proj else str(x[1])) for x in (ds or ()) if isinstance(x, (list, tuple)) and len(x) >= 2]
            cr_f = _norm_cr_spec(opt.get("cr")) if (not hd and ng > 0) else None
            base = {**({"joint_error": opt["je"]} if "je" in opt else {}), "scratch": opt.get("sc", 0.0), **({"scratch_error": opt["se"]} if "se" in opt else {}),
                    **({"miss": "缺依赖文件"} if "m" in fl else {}),
                    "known_short": bool(opt.get("ks")), "admit_min": opt.get("am"), "timeout_min": opt.get("tm"), "ngpu": 0 if hd else ng, "vram": vr, "src": "提示值" if "V" in fl else "历史",
                    "ram": rm, "ram_src": "提示值（保守）" if "G" in fl else ("提示值" if "R" in fl else "历史"),
                    "excl": None if hd else ex, "share_gpu": "s" in fl, "cpus": 0.0 if hd else cp,
                    "cpu_src": "提示值" if "C" in fl else "历史", "tag": tg, "dur": du_f,
                    "durk": _make_pk_durk(du_f, cu_f, opt["pk"], c_ref=cr_f, base=opt.get("cb")) if (not hd and du_f is not None and isinstance(opt.get("pk"), dict)) else None,
                    **({"cut_base": opt["cb"]} if _fin(opt.get("cb")) else {}),
                    "cut": cu_f, "hold": hd, "deps": fd(opt.get("d")), "deps_any": fd(opt.get("da")), "gang": opt.get("g"),
                    "cards": 0.0 if hd else _S.card_share(ng, vr, ex, V.hw_vram, ng_h, opt.get("u")),
                    **({"util": float(opt["u"])} if _fin(opt.get("u")) and float(opt["u"]) > 0 else {}),
                    **({"c_ref": cr_f} if cr_f is not None else {}),
                    **({"v_tail": float(opt["vt"])} if _fin(opt.get("vt")) and float(opt["vt"]) > 0 else {}),
                    **({"_bn": str(opt["bn"])} if opt.get("bn") else {})}
            nm_o = str(opt["nm"]) if (cnt == 1 and opt.get("nm")) else None
            rs_o = float(opt["rs"]) if (cnt == 1 and _fin(opt.get("rs"))) else None
            if nm_o:
                p_nms.append(nm_o)
            if base["deps"] or base["deps_any"]:
                p_deps.append(dict(base, name=nm_o or "_p%d_%d" % (pi, oi0 + 1)))
            z_span = cnt if (cnt > 1 and du_f is not None and du_f <= 0.0) else 1
            chunks.append([1 if z_span > 1 else cnt, base, oi0, nm_o, rs_o, z_span])
            oi0 += cnt
        if not chunks:
            continue
        run, rip = [], []
        for raw_i in _priv_ri(pl.get("ri"), V.own_index):
            jidx = V.own_index[raw_i]
            if V.nrun is not None and jidx >= V.nrun:
                continue
            y = V.own[jidx]
            rip.append((jidx, len(run)))
            run.append((proj, y["name"], _rel_t1(y), y["cards"], bool(y.get("est_end")), h_id))
        out.append({"key": "_priv:%s:%d" % (h_id, pi), "project": proj, "par": par, "since": since, "hosts": [h_id],
                    "allowed": al, "per_host": pi_ok(pl.get("ph")), "wpar": pi_ok(pl.get("wp")), "gpar": pi_ok(pl.get("gp")), "par_lvl": pi_ok(pl.get("pl")) or 0,
                    "gpar_until": float(pl["gu"]) if _fin(pl.get("gu")) else None, "gpar_empty": bool(pl.get("ge")), "cap_new": bool(pl.get("cn")),
                    "jobs": [], "_chunks": chunks, "_priv_nms": p_nms, "_priv_dep_rows": p_deps,
                    "run": run, "run_hosts": [h_id] * len(run), "_priv": True, "_priv_pi": pi, "_priv_ri": rip})
    return out


_PRIV_SYN_RE = re.compile(r"(?<![A-Za-z0-9_])_p(\d+)_(\d+)(?![A-Za-z0-9_])")


def _apply_priv_out(out, stuck, pne, po, i_to_u):
    """将统一堆本机私有排期写回 out 与 stuck（#920）。"""
    if po is None:
        return out
    pl = _priv_lanes(pne)
    lpi = {qp["key"]: (pi, qp) for pi, qp in enumerate(pl)}
    if not lpi:
        return out
    rnm = lambda s: _PRIV_SYN_RE.sub(lambda m: pl[int(m.group(1))]["jobs"][int(m.group(2)) - 1]["name"]
                                     if int(m.group(1)) < len(pl) and 1 <= int(m.group(2)) <= len(pl[int(m.group(1))]["jobs"]) else m.group(0), s)
    zsp = [(k[1], k[2], k[3], v) for k, v in po.items() if isinstance(k, tuple) and len(k) == 4 and k[0] == "z"]
    gpe = lambda pi, oi: po.get((pi, oi)) or next((v for p0, o0, sp, v in zsp if p0 == pi and o0 <= oi < o0 + sp), None)
    kept, seen = [], set()
    gu = lambda pe: [i_to_u[gi] for gi in pe["gpus"] if gi in i_to_u]
    faf = lambda af: [[p, rnm(n) if isinstance(n, str) else n] for p, n in af]
    for e in out:
        lk = e.get("lane") or e["key"]
        if lk not in lpi:
            kept.append(e)
            continue
        pi, qp = lpi[lk]
        oi = e.get("_i")
        if oi is None:
            oi = next((k for k, r in enumerate(qp["jobs"]) if r["name"] == e["name"] and (pi, k) not in seen), None)
        pe = None if oi is None else gpe(pi, oi)
        if pe is None:
            continue
        seen.add((pi, oi))
        ne = dict(e, t0=pe["t0"], t1=pe["t1"], gpus=gu(pe))
        for field in _P.RUN_FIELDS:
            ne.pop(field, None)
        ne.update(_run_fields(pe))
        ne.update(excl=pe.get("excl"), share_gpu=pe.get("share_gpu", False))
        if pe.get("after"):
            ne["after"] = faf(pe["after"])
        elif pe["t0"] > e["t0"]:
            ne.pop("after", None)
        kept.append(ne)
    for lk, (pi, qp) in lpi.items():
        for oi, r in enumerate(qp["jobs"]):
            if (pi, oi) not in seen:
                pe = gpe(pi, oi)
                if pe is not None:
                    kept.append({**_run_fields(pe), "key": _Q.run_key(qp, r["name"]), "lane": lk, "name": r["name"], "project": qp["project"],
                                 "t0": pe["t0"], "t1": pe["t1"], "gpus": gu(pe), "excl": pe.get("excl"), "share_gpu": pe.get("share_gpu", False), **({"after": faf(pe["after"])} if pe.get("after") else {})})
        if ("stuck", pi) in po:
            stuck[lk] = rnm(po[("stuck", pi)])
        else:
            stuck.pop(lk, None)
    return kept


SPEC_ID = ("name", "deps", "deps_any", "durk")   # job_spec 里不进 spec_key 的：身份、依赖（积压推演另判）与开跑后才用的时长函数（dur_on）


def spec_key(r):
    """积压推演里“同一类行”的键（job_spec 的一行）：除 SPEC_ID 外 job_spec 的全部字段，job_spec 加了字段自动跟上，不手列 place 看哪些。
    backlog_sched 的放不下缓存（同一类的在一台放不下，到那台下一次变之前不再问 place）与 backlog_next 的去重都按它。"""
    return tuple((f, tuple(sorted(v.items())) if isinstance(v, dict) else tuple(v) if isinstance(v, list) else v)
                 for f, v in sorted(r.items()) if f not in SPEC_ID)


class _PoolLedger:
    """一个执行池的历史、在跑与模拟增量。竞争按本池判断，比较时合并同组来源。"""

    def __init__(self, now, pol, use, cuse, peer_runs, peer_wait):
        self.now = now
        self.pol: dict = pol
        if pol.get("owner_projects"):
            self.pol = dict(pol, owner_projects=frozenset(pol["owner_projects"]))
        self.use0, self.cuse0 = use or {}, cuse
        self.sim_uacc = _S.DecayAcc(pol["hl"], now)
        self.sim_cacc = _S.DecayAcc(pol["hl"], now) if cuse is not None else None
        self.pwait = set(peer_wait or ())
        self.prev_contended = False
        self.active_peer, self.active_sim = [], []
        for row in peer_runs or ():
            self.add_run(row)

    def add_run(self, row, *, future=False):
        if not (isinstance(row, (list, tuple)) and len(row) >= 4 and row[0]):
            return
        if future:
            if not _P.fair_chargeable(self.pol, row[0]):
                return
        else:
            row = _S.fair_run(row, self.pol)
        if not row:
            return
        for part in _S.run_parts(row):
            if part[1] <= 0:
                continue
            if part[3] is not None and part[3] <= self.now:
                self.sim_uacc.add(*part, self.now)
            else:
                self.active_peer.append(part)

    def add_sim(self, job, project, cards, start, end):
        if not _P.fair_chargeable(self.pol, project, job):
            return
        # PS 调速时通过任务引用原地修正结束时间。
        job["_asim"] = [project, cards, start, end]
        self.active_sim.append(job["_asim"])

    def advance(self, pt, t, contended):
        for rows in (self.active_sim, self.active_peer):
            keep = []
            for row in rows:
                p, n, a, b = row[:4]
                end = min(t, b) if b is not None else t
                if contended and self.sim_cacc is not None and end > max(pt, a):
                    self.sim_cacc.add(p, n, max(pt, a), end, t)
                if b is not None and b <= t:
                    self.sim_uacc.add(p, n, a, b, t)
                else:
                    keep.append(row)
            rows[:] = keep

    def _cur_active_runs(self, cur_t):
        return ([(p, n) for p, n, a, b in self.active_sim if a <= cur_t and (b is None or b > cur_t)]
                + [(row[0], row[1]) for row in self.active_peer if row[2] <= cur_t and (row[3] is None or row[3] > cur_t)])

    def _is_contended_at(self, cur_t, cur_cands):
        if "external_contended" in self.pol:
            return self.pol["external_contended"]
        pool = self.pol.get("pool")
        wp = _S.wait_gpu_projs(c for c in cur_cands if not c["s"]["L"].get("joint")
                              or (pool and c["s"]["L"].get("wait_pools", {}).get(c["name"]) == pool))
        if cur_t <= self.now + 1e-6 and self.pwait:
            wp |= self.pwait
        return _S.contended_from(self.pol, self._cur_active_runs(cur_t), wp, now=cur_t, charged_runs=True)

    def _charge_contended(self, t, cu):
        fut = [(p, n, t, end, []) for p, n, start, end in self.active_sim if start <= t and (end is None or end > t)]
        fut += [(r[0], r[1], t, r[3], []) for r in self.active_peer if r[2] <= t and (r[3] is None or r[3] > t)]
        return _S.usage_cuse(fut, t, self.pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN) if fut else cu

    def _compute_share(self, t, cands):
        pol = self.pol
        d_fac = 0.5 ** ((t - self.now) / pol["hl"])
        u = {p: v * d_fac for p, v in self.use0.items()}
        for p, v in self.sim_uacc.value(t).items():
            u[p] = u.get(p, 0.0) + v
        started = [row for row in self.active_sim if row[2] <= t] + [row for row in self.active_peer if row[2] <= t]
        if started:
            u = _S.usage(started, t, pol["hl"], base=u, default_min=_C.DEFAULT_CHARGE_MIN)
        cur_contended = self._is_contended_at(t, cands)
        if self.cuse0 is not None and self.sim_cacc is not None:
            cu = {p: v * d_fac for p, v in self.cuse0.items()}
            for p, v in self.sim_cacc.value(t).items():
                cu[p] = cu.get(p, 0.0) + v
            if cur_contended:
                cu = self._charge_contended(t, cu)
        else:
            cu = None
        return u, cu, cur_contended


class _BacklogRunner:
    """分量共用一个事件堆、物理机容量与清单窗口。公平份额按执行池分别推进。"""

    def __init__(self, now, lists, views, ends=None, dead=(), horizon=None, on_dep=None, pol=None, focus=None,
                 use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None,
                 reasons=None, init_holds=None, live_out=None, use_priv=True, priv_out=None, priv_host=None, prev_place=None, peer_out=None, host_pool=None, pools=None, syncing=(), marks=None):
        self.now, self.lists, self.views, self.dead = now, lists, views, dead
        self.marks = marks
        self.work = marks if marks is not None else _forecast_work.get()
        self.partial = False
        self.failures = {}
        self.prev_place = prev_place or {}
        self.syncing = syncing
        self.horizon = _C.FORECAST_S if horizon is None else horizon
        self.on_dep, self.focus = on_dep, set(focus or ())
        self.local = _PoolLedger(now, pol or _C.POLICY, use, cuse, peer_runs, peer_wait)
        self.books = {self.local.pol.get("pool"): self.local}
        for pid, b in (pools or {}).items():
            self.books[pid] = _PoolLedger(now, b["pol"], b["use"], b["cuse"], b["peer_runs"], b["peer_wait"])
        self.by_host = {h: self.books[host_pool[h]] if host_pool else self.local for h in views}
        self.exact = len(self.books) > 1 or any(L.get("joint") or L.get("per_host") for L in lists)
        self.fair_groups = {}
        for book in self.books.values():
            scope = book.pol.get("fair_scope")
            if scope:
                self.fair_groups.setdefault((tuple(scope["pools"]), scope["revision"]), []).append(book)
        self.live_ram, self.reasons, self.live_out = live_ram, reasons, live_out
        self.use_priv, self.priv_host = use_priv, priv_host
        self.private = {priv_host: priv_out} if priv_out is not None and priv_host else {}
        if peer_out is not None:
            for h, view in views.items():
                if h != priv_host and view and view.get("priv_key"):
                    self.private[h] = peer_out.setdefault(h, {})
        self.ends, self.out = dict(ends or {}), []
        self.first_tick, self.init_done = True, False
        self.prev_t = now
        self.launched_n, self.fluid_from = 0, None
        self.prev_hold, self.rmemo, self.ps_cache = {}, {}, {}
        self.host_order = {}
        self.fl_sig_memo, self.fl_fail = {}, None
        self.ev = []
        all_lists = self._init_peers_and_priv()
        if marks is not None and marks["passes"] == 1:
            for q in all_lists:
                if q.get("_priv") and q["hosts"][0] != priv_host:
                    marks["input_lanes"] += 1
                    marks["input_jobs"] += sum(chunk[0] * chunk[5] for chunk in q["_chunks"])
                    marks["dep_edges"] += sum(len(_DP.dep_keys(x, q["project"])) for x in q["_priv_dep_rows"])
        self.dep_targets = _fluid_dep_targets(_F.dependency_lanes(all_lists))
        self.dset = _sim_dead_deps([dict(L, jobs=L["_priv_dep_rows"]) if L.get("_priv_dep_rows") else L for L in all_lists], self.ends, dead, dead_deps)
        self.has_repairs = any(v.repairs for v in self.H.values())
        self.has_moves = any(lane.get("moves") for lane in self.lists)
        self.has_limits = self.has_limits or self.has_moves
        self._init_lanes(all_lists, init_holds)
        self.wake_book = _W.WakeBook(self) if _W.FORECAST_WAKE_INDEX and self.exact else None
        self.deps.timeline.work = self.work
        self._bind_own_runs()
        # 先绑定在跑任务，再按车道逐机恢复候选资格，单机暂停不能拖慢同池其他主机。
        self.resume = []
        if any(v and v.get("target_pause") for v in views.values()):
            for s in self.st:
                times = {h: _resume_at(views[h], s["L"], now, self.by_host[h].pol.get("pool")) for h in s["hosts"]}
                if any(at > now for at in times.values()):
                    self.resume.append((s, times))
                    self.ev.extend(times.values())

        self.failed, self.ready = {}, {}
        self.indexed = (not self.has_limits and self.exact and not self.resume and not self.has_repairs
                        and not self.live_ram and not self.dset and _single_gpu_indexable(self.st, self.H, self.horizon))
        if self.indexed:
            self.windows, self.wake, self.fair = {}, {now: self.st}, {}
            for n, s in enumerate(sorted(self.st, key=lambda lane: str(lane["L"]["key"]))):
                s["order"] = n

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

    @staticmethod
    def _pgate(L, cur_t):
        if not L.get("_priv"):
            return None, None, None, False
        gu = L.get("gpar_until")
        if gu is not None and cur_t >= gu:
            return gu, None, None, False
        return gu, L.get("wpar"), L.get("gpar"), bool(L.get("gpar_empty"))

    def _init_peers_and_priv(self):
        now, views = self.now, self.views
        has_priv = {h for h, v in views.items() if self.use_priv and isinstance(v, dict) and isinstance(v.get("priv"), list)}
        for h, v in views.items():
            book = self.by_host[h]
            members = book.pol.get("pool_hosts")
            if not v or h in has_priv or (members is not None and h not in members):
                continue
            for row in v.get("plan_runs") or ():
                if isinstance(row, (list, tuple)) and len(row) >= 4 and row[0] and row[1] and row[1] > 0:
                    book.add_run(row, future=True)
        self.H = {h: _RoomHost(v, drop_book=h in has_priv, work=self.work) for h, v in views.items() if v}
        need_cache = {}
        for h, room in self.H.items():
            for card in room.S["cards"]:
                card["_need_cache"] = need_cache
            if not room.S["pol"]:
                room.S["pol"] = _P.limit_view(self.by_host[h].pol)
        self.has_limits = any(v.S["pol"].keys() - {"job_limit_revision"} for v in self.H.values())
        all_lists, priv_lists = list(self.lists), []
        for h in sorted(has_priv):
            if h not in self.H:
                continue
            Vh = self.H[h]
            priv_lists.extend(_unpack_priv(h, views[h]["priv"], Vh, now))
            book = self.by_host[h]
            members = book.pol.get("pool_hosts")
            if Vh.nrun is not None and len(Vh.own) > Vh.nrun and (members is None or h in members):
                for y in Vh.own[Vh.nrun:]:
                    t1_y = _rel_t1(y)
                    if y.get("hold") or not y.get("project") or not _S._is_gpu_req(y) or (t1_y is not None and t1_y <= now):
                        continue
                    rc = y["cards"]
                    if rc > 0 and _P.fair_chargeable(book.pol, y["project"], y):
                        book.active_peer.append((y["project"], rc, now if y.get("t0") is None else y["t0"], t1_y, []))
        self.exact = self.exact or any(q.get("per_host") for q in priv_lists)
        for lane in priv_lists + all_lists:
            for p, n, end, *rest in lane.get("run") or ():
                # 统计寿命只释放资源，不据此判定显式依赖已完成。
                self.ends[p, n] = None if len(rest) > 1 and rest[1] else end
        return priv_lists + all_lists     # 登记顺序与真实请求一致，私有清单在共享清单之前

    def _init_lanes(self, all_lists, init_holds):
        now, horizon, H = self.now, self.horizon, self.H
        ev = self.ev
        ev += [u for x in H.values() for u in x.times()]
        ev += [y["t0"] for x in H.values() for y in x.own if y.get("t0") is not None and now < y["t0"] < now + horizon]
        ev += [at for book in self.books.values() for row in book.active_peer
               for at in row[2:4] if at is not None and now < at < now + horizon]
        self.deps = _DepWindows(all_lists, now, self.ends, self.dead, self.dset)
        self.st = []
        specs = _F.SpecInterner(spec_key) if _F.FORECAST_FRONTIER else None
        for L in all_lists:
            run, r_hosts = [], L.get("run_hosts") or ()
            for ri, x in enumerate(L.get("run") or ()):
                est_f = bool(len(x) >= 5 and x[4])
                hr0 = r_hosts[ri] if ri < len(r_hosts) else (x[5] if len(x) >= 6 else None)
                h_r = hr0 if isinstance(hr0, str) and hr0 else None
                run.append([x[0], x[1], x[2], h_r, est_f])
            ev += [x[2] for x in run]
            gu0, ew0, eg0, ege0 = self._pgate(L, now)
            if gu0 is not None and now < gu0 < now + horizon and (ew0 or eg0 or ege0):
                ev.append(gu0)
            window = self.deps.lanes[L["key"]]
            hosts = [h for h in sorted(L.get("hosts") or ()) if h in H]
            pref = bool(L.get("joint") and L.get("host_pref", True)
                        and all(_P.host_pref_ready(self.by_host[h].pol, _C.CAPS) for h in hosts))
            if window.frontier:
                run = _F.RunningRows(run)
            self.st.append({"L": L, "hosts": hosts, "host_pref": pref, "run": run, "left": window.ready, "window": window,
                            "chunks": L.get("_chunks"), "cpos": 0,
                            "since": L["since"], "row_since": {},
                            "base_rs": dict(L["row_since"]) if isinstance(L.get("row_since"), dict) else None,
                            "blocked": None, "late_blocked": None, "gang": None, "never": None, "why": None,
                            "r_wait": False, "r_caps": {}, "r_cut": set(), "r_fair": 0, "r_est": sum(1 for x in run if x[4]),
                            "dk": window.dk, "sk": specs.lane(L["jobs"]) if specs else [spec_key(x) for x in L["jobs"]]})
        if init_holds:
            for s in self.st:
                pk = s["L"].get("pk")
                if not pk:
                    continue
                for idx_j, rj in enumerate(s["L"]["jobs"]):
                    hs0 = init_holds.get((pk, rj["name"]))
                    if hs0:
                        self.prev_hold[(s["L"]["key"], idx_j)] = list(hs0)

    def _bind_own_runs(self):
        H, now, horizon = self.H, self.now, self.horizon
        run_host_id, run_host_nm, run_any_id, run_any_nm, ends_by_name = {}, {}, {}, {}, {}

        def _put_u(mp, k, val):
            mp[k] = val if k not in mp else (val if mp[k] and mp[k][0] == val[0] and mp[k][1] is val[1] else None)

        for s in self.st:
            if s["L"].get("_priv_ri") and s["hosts"]:
                V_p, lk_p = H[s["hosts"][0]], s["L"]["key"]
                for jidx, ri_p in s["L"]["_priv_ri"]:
                    if 0 <= jidx < len(V_p.own) and 0 <= ri_p < len(s["run"]):
                        V_p.own[jidx]["lane"], V_p.own[jidx]["_run_ref"] = lk_p, s["run"][ri_p]
                continue
            lk_s, pr_s = s["L"]["key"], s["L"]["project"]
            for rn in s["run"]:
                nm, ent, h_r = rn[1], (lk_s, rn), rn[3]
                if h_r:
                    _put_u(run_host_id, (h_r, pr_s, nm), ent)
                    _put_u(run_host_nm, (h_r, nm), ent)
                else:
                    _put_u(run_any_id, (pr_s, nm), ent)
                    _put_u(run_any_nm, nm, ent)
        for pk_e, nm_e in self.ends:
            if pk_e and nm_e:
                ends_by_name[nm_e] = pk_e if nm_e not in ends_by_name else (pk_e if ends_by_name[nm_e] == pk_e else None)
        all_nm_cnt, host_nm_cnt = {}, {}
        for h_id, V in H.items():
            hc = host_nm_cnt[h_id] = {}
            for y in (V.own if V.nrun is None else V.own[:V.nrun]):
                nm = y.get("name")
                if nm:
                    hc[nm] = hc.get(nm, 0) + 1
                    all_nm_cnt[nm] = all_nm_cnt.get(nm, 0) + 1
        for h_id, V in H.items():
            hc = host_nm_cnt[h_id]
            for raw_i, jidx in V.own_index.items():
                y = V.own[jidx]
                y["_own_i"] = (h_id, raw_i)
                if V.versions:
                    V.versions.track(y, now)
                if y.get("_run_ref") is not None or (V.nrun is not None and jidx >= V.nrun):
                    continue
                pr_y, nm = y.get("project"), y.get("name")
                if pr_y is not None:
                    ent = run_host_id.get((h_id, pr_y, nm)) or run_any_id.get((pr_y, nm))
                else:
                    ent = ((run_host_nm.get((h_id, nm)) if hc.get(nm) == 1 else None)
                           or (run_any_nm.get(nm) if all_nm_cnt.get(nm) == 1 else None))
                if ent:
                    # 同伴房间可能还是旧尝试。拼卡改期只能更新其资源占用，不能补写未知的认领结束。
                    if ent[1][2] is None and _rel_t1(y) is not None:
                        y["est_t1"], y["t1"] = _rel_t1(y), None
                        continue
                    y["lane"], y["_run_ref"] = ent
                    if pr_y is None:
                        y["project"] = ent[1][0]
                elif pr_y is None and all_nm_cnt.get(nm) == 1:
                    ep = ends_by_name.get(nm)
                    if ep:
                        y["project"] = ep
            for raw_i, last in V.steps.items():
                if str(raw_i).isdigit() and int(raw_i) in V.own_index and _fin(last) and last + _C.PAR_STEP_S > now:
                    lane = V.own[V.own_index[int(raw_i)]].get("lane")
                    if lane:
                        V.S["par_t"][lane] = last
                        self.ev.append(last + _C.PAR_STEP_S)
            if V.card_cap:
                V.init_cc(now)
                self.ev += [u for u in V.cap_until.values() if _fin(u) and now < u < now + horizon]
            _S.apply_reclaims([y for y in V.own if (y["t0"] is None or y["t0"] <= now) and (_rel_t1(y) is None or _rel_t1(y) > now)], now)
            _ps_init_live(V.own, now, model=V.model, cache=self.ps_cache, active=V.active_at(now))
            _run_clock(V.active_at(now), V.S, now, self._make_ps_updater(h_id, V, self.ev.append))

    def _make_ps_updater(self, h_id, V, push):
        cleared = False
        def _upd(y, new_t1, new_vrel_t):
            nonlocal cleared
            _ps_apply_t1(y, new_t1, new_vrel_t, self.deps.set_end, ends_at=V.ends_at)
            if V.versions:
                V.versions.retime(y, new_t1, new_vrel_t)
            if self.live_out is not None and y.get("_own_i") is not None:
                lk_o = y["_own_i"]
                prev_l = self.live_out.get(lk_o)
                adj = (new_t1, new_vrel_t if new_vrel_t is not None else (prev_l[1] if prev_l else None))
                self.live_out[lk_o] = adj + (_run_fields(y),) if "natural_t1" in y else adj
            V.ver += 1
            if not cleared:
                self.rmemo.pop(h_id, None)
                cleared = True
            for ts_p in (new_t1, new_vrel_t):
                if ts_p is not None and ts_p > self.prev_t:
                    push(ts_p)
        return _upd

    def _cand_job(self, s_c, r_c, cur_t):
        L_c = s_c["L"]
        _, ew_c, eg_c, ege_c = self._pgate(L_c, cur_t)
        return dict(r_c, shared=L_c.get("shared"), key=_Q.run_key(L_c, r_c["name"]), lane=L_c["key"], project=L_c["project"],
                    allowed=L_c.get("allowed"), per_host=L_c.get("per_host"), par=L_c.get("par") or 1, par_lvl=L_c.get("par_lvl") or 0,
                    **({"cap_new": True} if L_c.get("cap_new") else {}),
                    **({"gpar": eg_c} if eg_c else {}),
                    **({"wpar_lim": ew_c, "gpar_empty": True} if (ege_c and ew_c is not None) else {}))

    def _preference(self, s, x, t):
        L = s["L"]
        if L.get("_priv"):
            if L["hosts"] != [self.priv_host]:
                return None
            key = (L["_priv_pi"], x["_orig_i"])
        else:
            key = (x["project"], x["name"])
        pref = _near_place(self.prev_place.get(key), x, self.now, t, exact=self.exact)
        if pref:
            h = self.priv_host if L.get("_priv") else pref[0]
            if h in s["hosts"]:
                return h, pref[1], pref[2]
        return None

    def _host_policy(self, h):
        return self.by_host[h].pol

    def _prefer_place(self, x, t, got, pref, can_wait, *, joint=False):
        """以本轮首次可行为基准，原机不能降低装箱优先级或增加拼卡耗时。只在无竞争时短等。"""
        h, V, _, cs, end = got
        target, indices, limit = pref
        dest = self.H[target]

        def rank(host):
            return _P.host_fit_rank(len(self.H[host].S["cards"]), x["ngpu"], pol=self._host_policy(host),
                                    project=x["project"], joint=joint)
        if (self.has_repairs or x.get("wpar_lim") is not None
                or rank(target) != rank(h)
                or (h == target and tuple(c["i"] for c in cs) == indices)):
            return got
        # 同档按主机 ID 递增试放，更靠前的原机已被 _fit 排除。
        if target > h:
            probe = dest.place(x, t, cache=self.ps_cache, indices=indices)
            # 原机的其他卡可用时，仍需检查原卡是否即将释放。
            if probe and tuple(c["i"] for c in probe[1]) == indices:
                return (target, dest) + probe if probe[2] == end else got
        if not can_wait or end is None:
            return got
        at = _sticky_release(dest.at(t, None, x), indices, t, min(limit, self.now + self.horizon))
        if at is None or at >= end:
            return got
        probe = dest.place(x, at, cache=self.ps_cache, indices=indices)
        if (probe and tuple(c["i"] for c in probe[1]) == indices
                and probe[2] is not None and probe[2] <= end + (at - t)):
            return None
        return got

    @staticmethod
    def _quota_hosts(s, t, hosts):
        """同一时刻放行多行，逐次按实际落点重算，未知归属暂不补位。"""
        limit = s["L"].get("per_host")
        if not limit:
            return hosts
        used = Counter(row[3] for row in s["run"] if row[2] is None or row[2] > t)
        if used[None]:
            s["why"] = "无法确认在跑行归属"
            return []
        available = [h for h in hosts if not _P.per_host_full(limit, used[h])]
        if hosts and not available:
            s["why"] = _P.per_host_wait(limit, min(used[h] for h in hosts))
        return available

    _try_fit = _W.try_fit

    def _fit(self, s, x, t, k, end=None, barriers=None, res_hosts=None, bar_hits=None, bar_own=None, dyn_cands=None, yielded=None, pref=None, scope=None, proof=None):
        """x 此刻在哪台、哪几张卡放得下（经 _RoomHost.place 问准入核心 place，带单点屏障回填与纯 CPU 动态让核校验，#921）。"""
        if self.work is not None:
            self.work["fit_calls"] += 1
        H, reasons, ps_cache = self.H, self.reasons, self.ps_cache
        ng_need = int(x.get("ngpu") or 0)
        # 同轮池成员与物理卡数不变。恢复消费会改变候选集合，修复窗还须逐行匹配。
        need = 0 if x.get("hold") else ng_need
        scope = self._quota_hosts(s, t, s["hosts"] if scope is None else scope)
        if not scope:
            return None
        if self.has_limits:
            scope = [h for h in scope if not _P.job_block(H[h].S["pol"], x)]
            if not scope:
                return None
        joint = s["host_pref"] and not x.get("hold")
        host_key = (tuple(scope), need, x["project"] if joint else None, joint)
        hosts = None if self.has_repairs else self.host_order.get(host_key)
        if hosts is None:
            repair = (lambda h: _CR.match(H[h].repairs, x, t)) if self.has_repairs else None
            hosts = _S.eligible_hosts(scope, need, lambda h: len(H[h].S["cards"]), repair=repair,
                                      policy=self._host_policy, project=x["project"], joint=joint)
            if not hosts:
                hosts = scope[:1]  # 全部卡数不足时仍让 place 给出 nofit 原因。
            if not repair and not self.indexed:
                self.host_order[host_key] = hosts
        # 只合并原本就会逐机命中 memo 的失败。留卡、让核、并发门槛和依赖跳过仍逐行试放。
        al_k = None if x.get("allowed") is None else tuple(x["allowed"])
        cache_key = None
        if (self.exact and not self.has_repairs and not dyn_cands and (x.get("par") or 1) == 1 and not x.get("cap_new")
                and not x.get("gpar") and x.get("wpar_lim") is None
                and not x.get("durk") and not x.get("hold") and not pref):
            cache_key = (host_key, k, al_k, x.get("per_host"), x["lane"] if x.get("per_host") else None)
            cached = self.failed.get(cache_key)
            if cached is not None:
                if res_hosts is not None:
                    res_hosts.update(cached)
                return None
        try_cut, try_caps = set(), {}
        has_md = bool(x.get("durk") and getattr(x["durk"], "_has_model", False))
        ug_k = x.get("lane") if (x.get("par") or 1) > 1 or x.get("cap_new") or x.get("per_host") else None
        nrun_l = sum(1 for rx in s["run"] if rx[2] is None or rx[2] > t) if (x.get("gpar") or x.get("wpar_lim") is not None) else 0
        if x.get("gpar") and ng_need > 0 and nrun_l >= x["gpar"]:
            s["why"] = "并行清单的门槛此刻不给加要卡的行（卡吃满）"
            if reasons is not None:
                s["r_caps"]["card_cap"] = s["r_caps"].get("card_cap", 0) + 1
            return None

        def probe(h):
            V = H[h]
            xh, al_h = (V.spec_for(x, cache=ps_cache) if (V.model and has_md) else x), al_k
            if x.get("wpar_lim") is not None:
                w_al, w_ok = _dyn_wpar_allowed(xh, V.at(t, None, xh), nrun_l)
                if not w_ok:
                    s["why"] = "容器在限流：先减线程，不在这台多开车道"
                    if reasons is not None:
                        try_caps["cpu"] = try_caps.get("cpu", 0) + 1
                    return None
                if w_al != xh.get("allowed"):
                    xh, al_h = dict(xh, allowed=w_al), tuple(w_al) if w_al is not None else None
            dyn = 0.0
            if dyn_cands:
                h_reqs = [c_d for c_d in dyn_cands if h in (c_d.get("eligible") or c_d["s"]["hosts"])
                          and h in self._quota_hosts(c_d["s"], t, [h])]
                if h_reqs:
                    if V.card_cap and not V._cc_ready:
                        V.init_cc(t)
                    def _chk_dyn(c_d, S_p, _V=V):
                        if _V.ext_reg and _V.ext_reg[4] and t < _V.ext_t:
                            return None
                        cx = self._cand_job(c_d["s"], c_d["r"], t)
                        xr, _, _ = _apply_sim_gates(cx, S_p, t, card_cap=_V.card_cap,
                                                    cap_until=_V.cap_until, cap_init_lanes=_V.cap_init_lanes,
                                                    check_gpar=True, check_wpar=True)
                        return xr
                    dyn = _S.gpu_dyn_reserve(V.at(t, None, xh), h_reqs, t, check=_chk_dyn)
            b = barriers.get(h) if barriers and not x.get("hold") else None
            ug_h = ug_k or (x.get("lane") if x.get("lane") in V.cap_self_lanes else None)
            al_m = (al_h, round(dyn, 2)) if dyn > 0 else al_h
            mk = (k, V.skip(x), ug_h, al_m) if xh is x else (k, V.skip(x), ug_h, al_m, xh.get("dur"), xh.get("cut"))
            m = V.memo.get(mk) if not V.repairs and not V.reserved else None
            blocked = b is not None and _S.barrier_blocks(xh, t, b[0])
            hit = _W.memo_hit(V, m, t)
            audit = hit and _W.needs_audit(self.wake_book, b, res_hosts, dyn_cands, pref)
            if m and hit and not audit:
                if proof is not None:
                    proof.append((h, V, mk, m))
                if yielded is not None and dyn > 0 and not m[2] and m[3] in _C.CPU_CODES:
                    yielded[0] = True
                if res_hosts is not None and m[2]:
                    res_hosts[h] = None
                return None
            if blocked and b is not None:
                # 已占用的单点仍参加选举，避免同一批后续行把屏障扩散到别台。
                if res_hosts is not None:
                    res_hosts[h] = None
                if bar_hits is None or not b[1] or _S.reason_owner(self.by_host[h].pol, b[1]) == bar_own:
                    return None
            got = V.place(xh, t, end, _spec_done=True, cache=ps_cache, gpu_cpu_dyn=dyn,
                          bar_u=b[0] if b is not None and not blocked else None, indices=pref[1] if pref and h == pref[0] else None,
                          exact=self.exact)
            if got is not None and not blocked:
                return (h, V) + got
            if audit:  # 复核仍失败，原 memo 命中不重复计等待。
                return None
            if b is not None and (got is not None or V.code == "bar_ps"):
                if bar_hits is not None:
                    bar_hits.add(b[1])
                if res_hosts is not None:
                    res_hosts[h] = None
                return None
            # 留卡是本次试放的结果，不能从只记失败码的缓存还原。
            hold = V._base_snap(t)["holds"].get(x["key"]) if V.code in ("xgpu_wait", "xhost_wait") else None
            if V.firm and not hold and not V.reserved:
                V.memo[mk] = (V.ver, V.until(t), V.res, V.code)
            if proof is not None:
                proof.append((h, V, mk, _W.failure(V, xh, t, mk, hold)))
            if yielded is not None and dyn > 0 and not V.res and V.code in _C.CPU_CODES:
                yielded[0] = True
            if res_hosts is not None and V.res and not blocked:
                res_hosts[h] = hold
            s["why"] = V.why
            if reasons is not None:
                if V.code == "cut":
                    try_cut.add(h)
                else:
                    _add_cap(try_caps, V.code)
        got = _S.select_placement(hosts, probe)
        if got is not None:
            if self.exact and pref and not x.get("hold"):
                return self._prefer_exact(x, t, got, pref[0], hosts, probe, joint)
            return got
        if cache_key is not None and all(not H[h].waiters and not H[h].reserved and not H[h].cap_self_lanes for h in hosts):
            hits = {}
            for h in hosts:
                v = H[h]
                fail = v.memo.get((k, (), None, al_k))
                if not fail or fail[0] != v.ver or t >= fail[1]:
                    break
                if fail[2]:
                    hits[h] = None
            else:
                self.failed[cache_key] = hits
        if reasons is not None:
            s["r_cut"].update(try_cut)
            for sub, cnt in try_caps.items():
                s["r_caps"][sub] = s["r_caps"].get(sub, 0) + cnt
        return None

    def _prefer_exact(self, x, t, got, target, hosts, probe, joint):
        """只补试同优先级且尚未试过的原机。共用本轮准入与屏障，不等待。"""
        first = got[0]
        if target == first or target not in hosts or hosts.index(target) < hosts.index(first):
            return got

        def priority(h):
            pool, cards = _P.host_fit_rank(len(self.H[h].S["cards"]), x["ngpu"], pol=self._host_policy(h),
                                       project=x["project"], joint=joint)
            return (pool, self.has_repairs and bool(_CR.match(self.H[h].repairs, x, t))), cards

        rank, cards = priority(first)
        old_rank, old_cards = priority(target)
        if rank != old_rank:
            return got
        # 同装箱档跨池的先后来自账本轮转，旧落点不能抢回别池的轮次。
        if self.by_host[first] is not self.by_host[target] and (not joint or cards == old_cards):
            return got
        old = probe(target)
        if not old:
            return got
        end, old_end = got[-1], old[-1]
        if end is not None and (old_end is None or old_end > end + STICKY_FAR_S):
            return got
        return old

    def _reservation_times(self, x, t, sk_i, res_hosts):
        has_md = bool(x.get("durk") and getattr(x["durk"], "_has_model", False))
        dk_id = id(x["durk"]) if x.get("durk") else None
        ug_k = x.get("lane") if (x.get("par") or 1) > 1 or x.get("cap_new") else None
        al_k = None if x.get("allowed") is None else tuple(x["allowed"])
        # 同一轮同范围的同规格请求共用候选等待表，仍各自按上轮预约选举。
        key = None
        if RESERVE_REUSE and self.exact and not ug_k and not dk_id and all(
                not self.H[h].waiters and not self.H[h].cap_self_lanes for h in res_hosts):
            key = (tuple(res_hosts), sk_i, al_k, x.get("dur"), x.get("cut"))
            if key in self.ready:
                return self.ready[key]
        cands_h = {}
        for h in res_hosts:
            V = self.H[h]
            xh = V.spec_for(x, cache=self.ps_cache) if (V.model and has_md) else x
            ug_h = ug_k or (x.get("lane") if x.get("lane") in V.cap_self_lanes else None)
            bucket = self.rmemo.setdefault(h, {})
            rk = (sk_i, V.skip(x), xh.get("dur"), xh.get("cut"), dk_id, ug_h, al_k)
            c = bucket.get(rk) if RESERVE_REUSE else None
            hit, rt = False, None
            if c is not None:
                v0, ea0, abs_u, rt0, t_lim, t0_c = c
                if abs_u is not None:
                    if t < abs_u and (V.ver - v0 == len(V.ends_at) - ea0) and all(e is not None and e <= abs_u for e in V.ends_at[ea0:]):
                        rt, hit = (0, float(abs_u - t)), True
                elif rt0 is None:
                    if V.ver == v0 and t < t_lim:
                        rt, hit = None, True
                elif t == t0_c and V.ver == v0:
                    rt, hit = rt0, True
            if not hit:
                if self.work is not None:
                    self.work["ready_calls"] += 1
                rt = V.ready_at(xh, t, self.now + self.horizon, cache=self.ps_cache)
                abs_u = (t + rt[1]) if (rt is not None and rt[0] == 0) else None
                if RESERVE_REUSE:
                    bucket[rk] = (V.ver, len(V.ends_at), abs_u, rt, V.until(t), t)
            if rt is not None:
                cands_h[h] = rt
        if key:
            self.ready[key] = cands_h
        return cands_h

    def _pick_barrier(self, x, t, sk_i, res_hosts, bk, barriers, best):
        """每台主机至多承接最高优先级屏障。"""
        cands_h = self._reservation_times(x, t, sk_i, res_hosts)
        if best["s"]["host_pref"]:
            cands_h = _S.reservation_hosts(cands_h, x["project"], self._host_policy)
        elif not cands_h and not best["s"]["L"].get("joint"):
            # 非联合任务沿用未知时刻屏障。联合任务无候选时与真放行一样跳过预约。
            cands_h = dict.fromkeys(res_hosts, (1, 0))
        h, wait = _S.pool_reservation(cands_h, self.prev_hold.get(bk) or ())
        if h is None:
            return
        self.prev_hold[bk] = [h]
        if res_hosts[h]:
            self.H[h].reserved[x["key"]] = res_hosts[h]
            self.failed.clear()
            self.ready.clear()
        if _S.reserve_barrier(best, t, self.by_host[h].pol, h in res_hosts, barriers.get(h)):
            barriers[h] = (None if wait is None else t + wait, x["project"], x["lane"], x.get("excl"), x.get("ngpu") or 0)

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

    @staticmethod
    def _hl(s):
        return bool(s.get("chunks") or s["left"] or s["window"].pending)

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
            base_rs = s["base_rs"]
            for i in win:
                r, dk = L["jobs"][i], s["dk"][i]
                eligible = choices[i] if choices is not None else None
                if r.get("miss_hosts"):
                    eligible = [h for h in eligible or s["hosts"] if h not in r["miss_hosts"]]
                    if not eligible:
                        continue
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
                    continue
                if r.get("gang"):
                    s["gang"] = i if s["gang"] is None else s["gang"]
                    continue
                if d is not None and d > t:
                    if d > self.now + self.horizon:
                        s["late_blocked"] = i if s["late_blocked"] is None else s["late_blocked"]
                    push(d)
                    continue
                eff_since = max(rs, d) if d is not None else rs
                s["row_since"][i] = eff_since
                cands.append({"s": s, "eligible": eligible, "i": i, "r": r, "d": d, "dk": dk, "project": L["project"], "name": r["name"],
                              "hold": r["hold"], "no_hold": r.get("no_hold"), "ngpu": r["ngpu"], "excl": r["excl"], "share_gpu": r.get("share_gpu"),
                              "since": eff_since, "lkey": L["key"], "_priv": L.get("_priv")})
        self.deps.schedule(push)
        self.init_done = True
        if self.marks is not None:
            self.marks["max_candidates"] = max(self.marks["max_candidates"], len(cands))
        return cands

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
        done_v = [y for y in V.jobs if _rel_t1(y) is not None and _rel_t1(y) <= t]
        V.jobs = [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t]
        dirty = {u for y in done_v if not y.get("hold") for u in (y.get("gpus") or ())}
        ch_j, vr_j = _S.apply_reclaims(V.jobs, t)
        own_act = [y for y in V.own if (y["t0"] is None or y["t0"] <= t) and (_rel_t1(y) is None or _rel_t1(y) > t)]
        ch_o, vr_o = _S.apply_reclaims(own_act, t)
        dirty |= vr_j | vr_o
        for y in V.own:
            rt1, t0_y = _rel_t1(y), y.get("t0")
            if rt1 == t and y.get("lane"):
                done_v.append(y)
            ended = rt1 is not None and pt_ev < rt1 <= t
            started = t0_y is not None and pt_ev < t0_y <= t and (rt1 is None or rt1 > t)
            if not y.get("hold") and (ended or started):
                dirty.update(y.get("gpus") or ())
        act_all = own_act + V.jobs
        if done_v and (V.S["par_hi"] or V.own):
            _refresh_parallel(V.S, act_all + done_v, t)
        return own_act, act_all, dirty, ch_j or ch_o

    def _init_own_ps(self, h_id, V, own_act, act_all, pt_ev, t, push):
        for y in own_act:
            t0_y, rt1 = y.get("t0"), y.get("natural_t1", _rel_t1(y))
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
                self._make_ps_updater(h_id, V, push)(y, new_t1, new_vt)

    def _advance_hosts(self, pt_ev, t, push):
        for h_id, V in self.H.items() if pt_ev is not None and t > pt_ev else ():
            if V.versions and not V.versions.advance(t) and not (self.wake_book and self.wake_book.audit):
                continue
            own_act, act_all, dirty, own_ch = self._release_host(V, pt_ev, t)
            self._init_own_ps(h_id, V, own_act, act_all, pt_ev, t, push)
            if own_ch:
                V.ver += 1
                self.rmemo.pop(h_id, None)
            while dirty:
                _check_budget()
                self.prev_t = t
                d_now, dirty = dirty, set()
                _ps_recalc(V.active_at(t) + V.jobs, t, d_now, model=V.model, cache=self.ps_cache, on_update=self._make_ps_updater(h_id, V, push))
                _run_clock(V.active_at(t) + V.jobs, V.S, t, self._make_ps_updater(h_id, V, push))
                done_e = [y for y in V.jobs if _rel_t1(y) is not None and _rel_t1(y) <= t]
                if done_e:
                    _refresh_parallel(V.S, V.jobs, t)
                    V.jobs = [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t]
                    dirty |= {u for y in done_e if not y.get("hold") for u in (y.get("gpus") or ())}
                for y in own_act:
                    rt1 = _rel_t1(y)
                    if rt1 is not None and rt1 <= t and not y.get("hold"):
                        dirty.update(y.get("gpus") or ())
                own_act = [y for y in own_act if _rel_t1(y) is None or _rel_t1(y) > t]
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
        if not r["hold"] and cs:
            _ps_launch_hook(yj, r, cs, V.active_at(t) + V.jobs, t, t1, V.model, self.ps_cache, self._make_ps_updater(h_id, V, push))
        _run_clock(V.active_at(t) + V.jobs, V.S, t, self._make_ps_updater(h_id, V, push))
        self.launched_n += 1
        return yj["t1"]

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
                if v.place(x, at, cache=self.ps_cache) is not None:
                    push(at)
                    scheduled.add(last)

    def _partition(self, cands):
        if len(self.books) == 1:
            return {self.local: cands}
        groups = {b: [] for b in self.books.values()}
        for c in cands:
            s = c["s"]
            for book in s["scopes"]:
                if not c.get("eligible") or any(self.by_host[h] is book for h in c["eligible"]):
                    groups[book].append(c)
        return groups

    def _rank(self, t, book, avail, share):
        def repair(c):
            x = self._cand_job(c["s"], c["r"], t)
            return any(_CR.match(self.H[h].repairs, x, t) for h in c["s"]["scopes"][book])
        u, cu, _ = share
        if self.exact and not self.has_repairs and len(avail) > 16:
            # 项目内沿用完整排序的入窗时间和平局规则，首选放不下才展开其余行。
            first = {}
            for c in avail:
                p = c["project"]
                order = c["since"], _S.forecast_identity(c)
                if p not in first or order < first[p][0]:
                    first[p] = (order, c)
            head = _S.candidate_order([c for _, c in first.values()], self.focus, book.pol, u, cu, forecast=True)[0]
            yield head
            avail = [c for c in avail if c is not head[0]]
        yield from _S.candidate_order(avail, self.focus, book.pol, u, cu, repair if self.has_repairs else None, forecast=True)

    def _orders(self, t, groups, shares, tried):
        """各池只提议本池首选。多池同时选同一行时，合并候选，再按池偏好和卡数试放。"""
        heads, orders = {}, {}
        books = sorted(groups, key=lambda b: b.pol.get("pool") or "")
        turn = self.launched_n % len(books)
        for book in books[turn:] + books[:turn]:
            if self.prune and not self.open_hosts[book]:
                continue
            avail = groups[book] if not tried else [c for c in groups[book] if (book, c["lkey"], c["i"]) not in tried]
            if not avail:
                continue
            order = self._rank(t, book, avail, shares[book])
            orders[book] = order
            heads[book] = next(order)[0]
        while heads:
            best = next(iter(heads.values()))
            group = [b for b, c in heads.items() if c is best]
            yield best, group
            for b in group:
                del heads[b]
                following = next(orders[b], None)
                if following:
                    heads[b] = following[0]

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
            scope = None
            if self.prune:
                scope = [h for b in group for h in self.open_hosts[b]]
            elif len(self.books) > 1:
                scope = [h for b in group for h in best["s"]["scopes"][b]]
            if best.get("eligible"):
                scope = [h for h in best["eligible"] if scope is None or h in scope]
            s, i, r = best["s"], best["i"], best["r"]
            L = s["L"]
            x = self._cand_job(s, r, t)
            res_hs = {} if _S.needs_reservation(best, t, pol) and (best["lkey"], i) not in reserved else None
            own_c = _S.reason_owner(pol, L["project"]) if (reasons is not None and L["project"]) else None
            bhits = set() if (reasons is not None and barriers and cur_contended and own_c is not None and (book, L["key"]) not in bar_fair) else None
            dyn_cs = ([c for c in avail if not c["hold"] and c["ngpu"] > 0 and (book, c["lkey"], c["i"]) not in tried]
                      if _S.needs_cpu_yield(x) else None)
            y_box = [False] if dyn_cs else None
            pref = self._preference(s, x, t) if self.prev_place else None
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
            if pref and not self.exact and not barriers and (not best.get("eligible") or pref[0] in best["eligible"]):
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
                for b in s["scopes"]:
                    if groups[b] is not cands:
                        groups[b].remove(best)
                if x.get("excl") == "gpu" and not x.get("hold"):
                    free -= len(got[3])
                    if free == 0 and all(c["ngpu"] and not c["hold"] for c in cands):
                        break
            else:
                cands = self._collect_cands(t, push)
                groups = self._partition(cands)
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

    def _tick(self, t, push):
        _check_budget()
        self._tick_advance(t, push)
        for s in self.st if not self.init_done or self.resume else ():
            scopes = s["scopes"] = {}
            for h in s["hosts"]:
                scopes.setdefault(self.by_host[h], []).append(h)
        # 从全空到满载，原算法只给实际试过的行记公平等待。保留这轮的逐行搜索，随后重建窗口。
        self.prune = self.indexed and (self.reasons is None or any(v.jobs for v in self.H.values()))
        if self.indexed and not self.prune:
            for heap in self.windows.values():
                for _, _, c in heap:
                    c["s"]["r_fair"] += self.fair[c["project"]] - c["fair"]
        cands = self._heads(t, push) if self.prune else self._collect_cands(t, push)
        groups = self._partition(cands)
        self.deferred = False
        shares = self._shares(t, groups)
        barriers = {}
        dispatched = bool(cands)
        if dispatched:
            cands, groups, barriers = self._tick_dispatch(t, cands, groups, shares, push)
        for b, rows in groups.items():
            if b.cuse0 is not None:
                b.prev_contended = b._is_contended_at(t, rows)
        if self.indexed:
            if not self.prune:
                self.windows.clear()
                self.wake.clear()
                self._index_heads(cands)
                for s in self.st:
                    if s["left"] and s["run"] and s["run"][-1][2] > t:
                        self.wake.setdefault(s["run"][-1][2], []).append(s)
            return bool(cands or self.wake)
        if not self._keep_going(t):
            return False
        if self.exact or self.local.pol.get("fair_exempt_projects") or self.deferred or not dispatched:
            return True
        u, cu, _ = shares[self.local]
        tj = self._try_fluid_bl(t, barriers, cands, u, cu, push)
        return tj if tj is not None else True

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

    def _sync_only(self, s, waiting):
        """认领仍占全局和单机额度。只有全被同步中的行挡住时才暂缓归因。"""
        if not self.syncing or not s["hosts"] or s["never"] or s["gang"] is not None or s.get("limited"):
            return False
        lane = s["L"]
        live = [r for r in s["run"] if r[2] is None or r[2] > self.now + self.horizon]
        full = len(live) >= (lane.get("par") or 1)
        limit = lane.get("per_host")
        if not full and limit:
            used = Counter(r[3] for r in live)
            full = all(_P.per_host_full(limit, used[h]) for h in s["hosts"])
        if full and any((r[0], r[1]) not in self.syncing for r in live):
            return False
        return self.deps.sync_only(lane, waiting, self.now + self.horizon, full, s["hosts"])

    def _build_result(self):
        stuck = {}
        waiting = self.deps.sync_waits(self.syncing) if not self.partial else ()
        for s in self.st if not self.partial else ():
            is_p = bool(s["L"].get("_priv"))
            if is_p:
                if not (s["L"]["hosts"][0] in self.private and (self._hl(s) or s["window"].first_dead is not None or s.get("limited"))):
                    continue
                self._refill_priv(s, 1)
            elif not self._hl(s) and s["window"].first_dead is None:
                continue
            if self._sync_only(s, waiting):
                continue
            L, never, k = s["L"], s["never"], s["L"]["key"]
            bi = s["window"].blocked()
            if bi is None:
                bi = s["blocked"] if s["blocked"] is not None else s["late_blocked"]
            b = None if bi is None else L["jobs"][bi]
            g = None if s["gang"] is None else L["jobs"][s["gang"]]
            g_why = ("%s 是成组 %s 的：共享清单的积压不排成组的行（交给算力池的清单不收 gang=，成组的放到固定主机上跑）" % (g["name"], g["gang"])) if g else None
            fallback = ("任务不符合池单格限时" if s.get("limited") and not self._hl(s)
                        else "领这条共享清单的主机都没报能接多少（还是旧版 worker，或都被临时指令挡住）" if not s["hosts"]
                        else "推演到 %d 天后还没轮到%s" % (self.horizon / 86400, "（最后一次：%s）" % s["why"] if s["why"] else ""))
            sw = _stuck_reason(k, never, b, g, None if is_p else self.on_dep, L["project"], s["dk"][bi] if b else (),
                               ends=self.ends, dead=self.dead, dead_deps=self.dset, horizon_end=self.now + self.horizon,
                               ext_unk=(not is_p and any(x[2] is None for x in s["run"]) and len(s["left"]) == len(L["jobs"])),
                               gang_why=g_why, fallback=fallback)
            if is_p:
                self.private[L["hosts"][0]][("stuck", L["_priv_pi"])] = sw
            else:
                stuck[k] = sw
        if self.reasons is not None:
            end_by = {}
            for e in self.out:
                if e.get("t1") is not None:
                    lk = e["lane"]
                    if e["t1"] > end_by.get(lk, 0):
                        end_by[lk] = e["t1"]
            for s in self.st:
                if s["L"].get("_priv"):
                    continue
                k = s["L"]["key"]
                waited = s["r_wait"] or k in stuck
                ext_n = sum(self.H[h].ext_n for h in s["hosts"])
                unk_n = s["r_est"] + sum(self.H[h].unk_n for h in s["hosts"])
                lend = end_by.get(k, 0)
                cut_hs = [self.H[h].S["cut"][0] for h in s["hosts"]
                          if not self.H[h].renew_resume and self.H[h].S.get("cut") and self.H[h].S["cut"][0] and (h in s["r_cut"] or lend > self.H[h].S["cut"][0])]
                rs = []
                if ext_n > 0 and waited:
                    rs.append({"k": "ext_busy", "n": ext_n})
                if unk_n > 0 and (waited or s["r_est"] > 0):
                    rs.append({"k": "unknown_run", "n": unk_n})
                if cut_hs:
                    rs.append({"k": "host_cut", "n": len(cut_hs), "at": int(round(min(cut_hs)))})
                if s["r_fair"] > 0:
                    rs.append({"k": "fair_share", "n": s["r_fair"]})
                if s["r_caps"] and waited:
                    sub, cnt = max(s["r_caps"].items(), key=lambda kv: (kv[1], kv[0]))
                    rs.append({"k": "static_cap", "sub": sub, "n": cnt})
                cleaned = _P.clean_eta_reasons(rs)
                if cleaned:
                    self.reasons[k] = cleaned
        return self.out, stuck

    def _main_tick(self, t, push):
        # 时钟决定还有下一个事件才停。首个事件和流体跳步的落点都必须做完。
        marks = self.marks
        assert marks is not None
        _check_budget()
        # 准备和选主也计时。全忙时先推进到本遍首次共享放行或自然结束，硬截止仍逐事件检查。
        if self.out and t > self.now and self.fluid_from is None and _soft_expired():
            self.partial = marks["partial"] = True
            return False
        marks["ticks"] += 1
        before = self.launched_n
        try:
            more = self._tick(t, push)
        finally:
            marks["launched"] += self.launched_n - before
        marks["horizon_covered_s"] = t - self.now
        return more

    def run(self):
        tick = self._main_tick if self.marks is not None else self._tick
        if self.wake_book:
            tick = self.wake_book.clock(self, tick)
        _P.event_clock(self.now, tick, self.ev, self.now + self.horizon)
        return self._build_result()


def backlog_sched(now, lists, views, ends=None, dead=(), horizon=None, on_dep=None,
                  pol=None, focus=None, use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None, reasons=None, init_holds=None, live_out=None, use_priv=True, priv_out=None, priv_host=None, prev_place=None, peer_out=None, host_pool=None, pools=None, syncing=(), marks=None):
    """算力池共享清单与私有队列统一堆多机推演（详述见 docs/scheduler.md）。"""
    return _BacklogRunner(now, lists, views, ends=ends, dead=dead, horizon=horizon, on_dep=on_dep, pol=pol, focus=focus,
                          use=use, cuse=cuse, peer_runs=peer_runs, peer_wait=peer_wait, dead_deps=dead_deps,
                          live_ram=live_ram, reasons=reasons, init_holds=init_holds,
                          live_out=live_out, use_priv=use_priv, priv_out=priv_out, priv_host=priv_host, prev_place=prev_place, peer_out=peer_out, host_pool=host_pool, pools=pools, syncing=syncing, marks=marks).run()


def _next_specs(jobs, host, room, trials, moves=None, pool=None):
    """同一规格只试一次。首行可放时不展开后续行。"""
    seen = set()
    for r in jobs if moves or trials or room.waiters or room.repairs else _F.representatives(jobs):
        _check_budget()
        if moves and _RT.move_block(pool, moves.get(r["name"])):
            continue
        if r["hold"] or r.get("gang") or host in (r.get("miss_hosts") or ()):
            continue
        # 资源相同的行也可能在等不同试跑名额、依赖或修复预约。
        trial = _RT.canary_key(r, trials, r.get("known_short"))
        identity = r["name"] if room.waiters or room.repairs else trial
        key = spec_key(r), identity
        if key not in seen:
            seen.add(key)
            yield r


def backlog_next(now, q, view, running=(), *, host="_"):
    """选主只问任一规格最早何时可放。各规格互不占位，共用本机容量与释放事件。"""
    if not view or not q["jobs"]:
        return None
    limit = q.get("per_host")
    pool = (q.get("host_pools") or {}).get(host)
    frozen = q.get("run_pools") or {}
    run = [(y["project"], y["name"], _rel_t1(y)) for y in running]
    run_hosts = ["_"] * len(run)
    # 远端同池认领占试跑名额，不占本机配额。
    if frozen and pool:
        run.extend(x for x in q.get("ext") or () if _Q.in_claim_pool(pool, frozen.get(x[1]), False))
        run_hosts.extend(["peer"] * (len(run) - len(run_hosts)))
    lane = dict(key=q["key"], project=q["project"], shared=q.get("shared"), par=len(run) + 1, since=now,
                per_host=limit, run=run, run_hosts=run_hosts, hosts=["_"], jobs=[])
    runner = _BacklogRunner(now, [lane], {"_": view}, use_priv=False)
    state, = runner.st
    room = runner.H["_"]
    trials = bool(run and runner.has_limits)
    specs, best = [], None

    def tick(t, push):
        nonlocal best
        _check_budget()
        runner._tick_advance(t, push)
        runner.failed.clear()
        if not runner._quota_hosts(state, t, state["hosts"]):
            return True
        active = (x[1] for x in state["run"] if (x[2] is None or x[2] > t)
                  and _Q.in_claim_pool(pool, frozen.get(x[1]), True))
        blocked = _RT.forecast_block(room.S["pol"], lane, active, pool) if trials else None
        # 只试放，不提交、不选举预约，后续候选也不继承前一候选的试跑名额。
        for i, row in enumerate(specs or _next_specs(q["jobs"], host, room, trials, q.get("moves"), pool)):
            _check_budget()
            if i == len(specs):
                specs.append(row)
            if blocked and blocked(row, reserve=False):
                continue
            if runner._fit(state, runner._cand_job(state, row, t), t, i):
                best = round(t)
                return False
        return bool(specs)

    _P.event_clock(now, tick, runner.ev, now + runner.horizon)
    return best


def lane_end(out, k, n):
    """推演结果 out（simulate 或 backlog_sched 排上的）里车道 k 还没开跑的 n 行最晚何时跑完（调 par 提示比调前调后，#671 PR3）：
    有排不上、不知道何时跑完的为 None。只看还没开跑的行（调 par 只改它们何时开跑；在跑的何时跑完两边一样）。"""
    ts = [e["t1"] for e in out if (e.get("lane") or e["key"]) == k]
    return None if len(ts) < n or None in ts else max(ts)


def pool_cands(sts, pid, project=None, rid=None):
    """来源 pid 的积压推演机候选 {主机: (最早 next 或 None, 是否报 fc)}（池优先 whole 成员，域按项目，#671）。"""
    joint = {"id": rid} if rid else None
    live = {h: st for h, st in sts.items() if _P.consumes(st, pid, project, joint=joint) and _C.SHARED_CAP in (st.get("caps") or ())}
    out = {}
    whole = {} if project is not None else {h: st for h, st in live.items() if _P.consumes(st, pid, whole=True)}
    for h, st in (whole or live).items():
        xs = [x for x in st.get("shared_lists") or () if x.get("pool") == pid and x.get("joint") == rid and not x.get("drain") and (project is None or x.get("project") == project)]
        ns = [x["next"] for x in xs if x.get("next") is not None]
        out[h] = (min(ns) if ns else None, any(x.get("fc") for x in xs))
    return out


def comp_fc(sts, grp=None, hyst=_C.SHQ_FC_HYST_S):
    """跨池/域连通分量选主（#920）。"""
    all_grp, edges = _PV.topology(sts, grp)
    comps, fchs = _P.shared_components(edges), {}
    for c_gs, _ in comps:
        if len(c_gs) == 1:
            fchs[c_gs[0]] = _P.backlog_host(pool_cands(sts, *all_grp[c_gs[0]]), hyst)
            continue
        gc = {g: pool_cands(sts, *all_grp[g]) for g in c_gs}
        ne = [set(v) for v in gc.values() if v]
        joint = [set(gc[g]) for g in c_gs if len(all_grp[g]) == 3 and gc[g]]
        candidates = set.intersection(*ne) if ne else set()
        if not candidates and joint:
            candidates = set.intersection(*joint)
        if not candidates and ne:
            candidates = set.union(*ne)
        cc = {h: (min((gc[g][h][0] for g in c_gs if h in gc[g] and gc[g][h][0] is not None), default=None),
                  any(gc[g][h][1] for g in c_gs if h in gc[g]))
              for h in candidates}
        fh = _P.backlog_host(cc, hyst)
        for g in c_gs:
            fchs[g] = fh
    return fchs, all_grp, comps
