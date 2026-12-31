"""推演：同伴私有行编解码与执行池账本。"""
import re
from .. import frontier as _F, wake as _W
from ... import common as _C, deps as _DP, pure as _P, queue as _Q, sched as _S
from ...pure import _fin, _norm_cr_spec, _rel_t1
from ..base import _forecast_work, _iint, _priv_lanes, spec_key
from ..rate import (
    _cr_wire, _make_pk_durk, _ps_apply_t1, _ps_cr_of, _ps_dur_parts, _ps_init_live, _ps_k_of, _run_clock,
    _run_fields,
)
from ..room import _RoomHost
from ..snapshot import _priv_ri, _single_gpu_indexable
from ..windows import _DepWindows, _fluid_dep_targets, _resume_at, _sim_dead_deps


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
        self.prev_contended = self.single = False
        self.running_contended = None
        self.people = {}
        self.used_at = None
        self.live_at = self.current = None
        self.active_peer, self.active_sim = [], []
        for row in peer_runs or ():
            self.add_run(row)

    def add_run(self, row, *, future=False):
        self.live_at = self.used_at = self.running_contended = None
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
        self.live_at = self.used_at = self.running_contended = None

    def advance(self, pt, t, contended):
        self.live_at = self.used_at = self.running_contended = None
        charge = self.sim_cacc if contended else None
        for rows in (self.active_sim, self.active_peer):
            if not rows:
                continue
            if charge is not None and t > pt:
                charge.interval(rows, pt, t)
            keep = []
            for row in rows:
                b = row[3]
                if b is not None and b <= t:
                    self.sim_uacc.add(row[0], row[1], row[2], b, t)
                else:
                    keep.append(row)
            rows[:] = keep

    def _live(self, t, active=True):
        if self.live_at != t:
            self.started = [r for rs in (self.active_sim, self.active_peer) for r in rs if r[2] <= t]
            self.live_at = t
            self.current = None
        if not active:
            return self.started
        if self.current is None:
            self.current = [r for r in self.started if r[3] is None or r[3] > t]
        return self.current

    def _cur_active_runs(self, cur_t):
        return [(r[0], r[1]) for r in self._live(cur_t)]

    def _is_contended_at(self, cur_t, cur_cands):
        if "external_contended" in self.pol:
            return self.pol["external_contended"]
        if self.single:
            return False
        if self.running_contended is None or self.running_contended[0] != cur_t:
            active = self._live(cur_t)
            busy = _S.contended_from(self.pol, active, charged_runs=True, people_cache=self.people)
            self.running_contended = cur_t, busy, active
        if self.running_contended[1]:
            return True
        pool = self.pol.get("pool")
        wp = _S.wait_gpu_projs(c for c in cur_cands if not c["s"]["L"].get("joint")
                              or (pool and c["s"]["L"].get("wait_pools", {}).get(c["name"]) == pool))
        if cur_t <= self.now + 1e-6 and self.pwait:
            wp |= self.pwait
        return bool(wp) and _S.contended_from(self.pol, self.running_contended[2], wp, charged_runs=True, people_cache=self.people)

    def _charge_contended(self, t, cu):
        out = dict(cu)
        for r in self._live(t):
            if r[0] and r[1]:
                out[r[0]] = out.get(r[0], 0.0) + r[1] * (_C.DEFAULT_CHARGE_MIN * 60.0 if r[3] is None else r[3] - t) / 3600.0
        return out

    def _compute_share(self, t, cands):
        pol = self.pol
        d_fac = 0.5 ** ((t - self.now) / pol["hl"])
        u = self._usage(t, pol, d_fac)
        return self._competition(t, cands, pol, d_fac, u)

    def _usage(self, t, pol, d_fac):
        if self.used_at == t:
            return self.used.copy()
        u = {p: v * d_fac for p, v in self.use0.items()}
        for p, v in self.sim_uacc.value(t).items():
            u[p] = u.get(p, 0.0) + v
        started = self._live(t, False)
        if started:
            u = _S.usage(started, t, pol["hl"], base=u, default_min=_C.DEFAULT_CHARGE_MIN)
        self.used_at, self.used = t, u.copy()
        return u

    def _competition(self, t, cands, pol, d_fac, u):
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


class _PoolState:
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
        self._check_owners()
        self.by_pool = sorted(self.books.values(), key=lambda b: b.pol.get("pool") or "")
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

    def _check_owners(self):
        for book in self.books.values():
            projects = book.pwait.union((s["L"]["project"] for s in self.st), (r[0] for r in book.active_peer))
            book.single = len({_P.fair_person(book.pol.get("own") or {}, p) for p in projects if p}) <= 1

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
            _S.apply_reclaims([y for y in V.own if (y["t0"] is None or y["t0"] <= now) and ((at := _rel_t1(y)) is None or at > now)], now)
            _ps_init_live(V.own, now, model=V.model, cache=self.ps_cache, active=V.active_at(now))
            _run_clock(V.active_at(now), V.S, now, self._make_ps_updater(h_id, V, self.ev.append))

    def _make_ps_updater(self, h_id, V, push):
        cleared = False
        def _upd(y, new_t1, new_vrel_t):
            nonlocal cleared
            book = self.by_host[h_id]
            book.live_at = book.used_at = book.running_contended = None
            _ps_apply_t1(y, new_t1, new_vrel_t, self.deps.set_end, ends_at=V.ends_at)
            if V.versions:
                V.versions.retime(y, new_t1, new_vrel_t, notify=not cleared or not V.index)
            if V.index:
                V.index.retime(y)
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

    @staticmethod
    def _hl(s):
        return bool(s.get("chunks") or s["left"] or s["window"].pending)
