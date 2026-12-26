"""推演：求解编排、完成上界、并行提示与整版发布。"""
from typing import Optional
import time as _time
from . import common as _C
from . import crash as _CR
from . import measure as _M
from . import pure as _P
from . import plan_view as _PV
from .plan_view import backlog_group
from .pure import _fin, _rel_t1
from . import queue as _Q
from . import deps as _DP
from . import sched as _S
from .forecast_base import (
    _ForecastTimeout, _check_budget, _forecast_start, _iint, _priv_lanes, uwin_stale_card_cap,
)
from .forecast_rate import (
    _ps_cr_of,
)
from .forecast_room import (
    _hi_ext_reg, _live_runs, _norm_ext_reg, _room_count, joint_host_pool, peer_room, shared_room, sim_snapshot,
)
from .forecast_engine import (
    simulate,
)
from .forecast_pool import (
    _apply_priv_out, _pack_priv, backlog_next, backlog_sched, comp_fc, lane_end, spec_key,
)
from .forecast_input import (
    _FrozenDict, _backlog_share, _forecast_diag, _pool_reservations, build_forecast_input,
)


def status_plan(worker):
    """超时只给本轮状态附记耗时，保留发布计划的内容、身份与时间戳。"""
    diag = worker.forecast_diag
    if diag and diag["aborted"]:
        return dict(worker.plan, over=round(diag["elapsed_ms"] / 1000),
                    **({"reuse": "budget"} if worker.plan["t"] else {}))
    return worker.plan


class ForecastMixin:
    pool_holds: list
    excl_hold: dict
    host: str
    peer_st: dict
    ends: dict
    plan: dict
    plan_key: Optional[dict]
    forecast_diag: Optional[dict]

    # ---- 推演 ----
    def job_spec(self, n, h, est, dur, durk=None, cut=None, v_tail=None, c_ref=1.0):
        return _P.job_spec(self.info, n, h, est, dur, durk, cut, v_tail, c_ref)

    def as_job(self, r, now=None):
        """补全过的请求（prep）→ place 认的任务：job_spec 加 key、project 与能用的卡（清单登记的 --gpus）。"""
        cr = r.get("c_ref")
        if cr is None and not _C.is_hold(r["name"]) and r.get("ngpu", 0) > 0:
            if r.get("kind", "queue") == "queue":
                lk = (r.get("q") or {}).get("key") or r.get("key")
                d_j = (getattr(self, "durs", None) or {}).get(lk, {}).get(r["name"])
            else:
                d_j = _S.duration(getattr(self, "hist", ()), r, self.model(), 1, resets=getattr(self, "hist_resets", None))
            cr = _S.dur_c_ref(d_j)
        return dict(self.job_spec(r["name"], r, r["est"], r["dur"], cut=r.get("cut"), c_ref=cr if cr is not None else 1.0), key=r["key"], project=r["project"],
                    **({"shared": r["q"]["shared"]} if (r.get("q") or {}).get("shared") else {}),
                    **({"lane": _C.lane_key(r)} if _CR.match(self.excl_hold, r, _C.time.time() if now is None else now) else {}), allowed=r["q"]["gpus"] if r["kind"] == "queue" else None)

    def cutoff(self):
        """推演里的截止：最早的 deadline 指令时刻与是否允许无估时任务 (时刻, 没估时的放不放)；没有为 None。
        多条 deadline 共存时，时刻取最早者，无估时许可仅在所有生效 deadline 均允许时为 True（与 override_hit 逐条校验一致）。"""
        return _P.cutoff(self.ovr)

    def shadow(self, r, now, pol, focus, limits, gpus=None, gp=()):
        """屏障（等满 wait_cap 还卡在资源上的请求）预计最早何时放行：只排它一个，在跑的按预计结束腾出资源（simulate）；推不出为 None。
        成组的按它自己最早何时放得下算（不等同伴）。与真放行 place_tick 同口径透传 gp 与 reclaim_ka=True（#922）。"""
        q = {"key": r["key"], "kind": r["kind"], "project": r["project"], "since": r["since"],
             "allowed": r["q"]["gpus"] if r["kind"] == "queue" else None, "jobs": [dict(self.as_job(r), gang=None)]}
        out, _ = simulate(now, self.snapshot(limits, gpus=gpus, gp=gp, reclaim_ka=True), [q], focus, self.cutoff(),
                          pol=pol, ends=self.ends, dead=self.dead, keep_owner=True)
        return out[0]["t0"] if out else None

    def shared_peers(self, q):
        """共享清单 q 的健康消费者上一轮 shared_lists 条目 {主机: 条目}（跳过 drain，本机取 self.shq，#581/#671）。"""
        out = {}
        for h, st in self.peer_st.items():
            meta = q.get("joint")
            if not _P.consumes(st, q["shared"], q["project"] if meta else None, joint=meta) or _C.SHARED_CAP not in (st.get("caps") or []):
                continue
            s = next((x for x in st.get("shared_lists") or [] if _P.same_list(q, x.get("root"), x.get("jobs"))), None)
            if meta and (not s or s.get("joint") != q["key"] or s.get("generation") != q["generation"]
                         or not joint_host_pool(st, q, h)):
                continue
            if s is not None and not s.get("drain") and bool(s.get("joint")) == bool(meta):
                out[h] = s
        if not q.get("_proxy"):
            out[self.host] = (getattr(self, "shq", None) or {}).get(q["key"]) or {}
        return out

    def _vtail_info(self, r):
        if self.guest() or str((getattr(self, "info", None) or {}).get("os") or "").lower() == "windows":
            return False, None
        vb = getattr(self, "vback_keys", ()) or ()
        vok = not any(_C.hist_key(r, fk) in vb for fk in _S.vram_kinds(r)) and _S.vram_tail_ok(self.hist, r)
        return vok, (_S.vram_tail_min(self.hist, r, resets=getattr(self, "hist_resets", None)) if vok else None)

    def _sim_base(self, base, now, pol, resume=None):
        """构造推演释放层快照副本（补 est_t1 与稳态回收事件，零改 base['jobs'] 真准入契约，#920）。"""
        mod, sjobs = self.model(), []
        for y in base["jobs"]:
            yj, jraw = dict(y), self.running.get(y["key"]) or y
            if not yj.get("hold") and not _C.is_hold(yj.get("name")):
                if yj.get("t1") is None:
                    et = _S.fallback_run_end(yj, now, self.hist, host=self.host, model=mod, pol=pol, sus=_M.job_sus(jraw, now), resets=getattr(self, "hist_resets", None), marks=yj)
                    if et is not None:
                        yj["est_t1"], yj["est_end"] = et, True
                vok, tmin = self._vtail_info(yj)
                rc = _S.job_reclaim_events(yj, now, base, vrel_ok=vok, tail_min=tmin, end_t=_rel_t1(yj))
                if rc:
                    yj["reclaim"] = rc
                if yj.get("gpus") and not yj.get("vrel"):
                    ek = "%s|%s" % (yj.get("project"), yj["name"])
                    eta_e = (getattr(self, "eta", None) or {}).get(ek)
                    if eta_e and (getattr(self, "eta_t", 0) or 0) >= (jraw.get("t0") or 0) and eta_e > now and ek in (getattr(self, "eta_prog", None) or ()):
                        yj["_eta_live"] = True
                    if jraw.get("kind", "queue") == "queue":
                        yj["durk"] = self.dur_k(jraw)
                    else:
                        cr_sl = _ps_cr_of(lambda kk: _S.duration(self.hist, jraw, mod, kk, resets=getattr(self, "hist_resets", None)), None, mod, {})
                        if cr_sl is not None:
                            yj["_ps_cr"] = cr_sl
            sjobs.append(yj)
        return dict(base, jobs=sjobs, **({"renew_resume": resume} if resume else {}))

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
        cut = self.cutoff()
        blog = {(q["project"], x["name"]) for q in shl.values() for x in q["jobs"]}
        up = {(q["project"], x["name"]): {(p, n) for p, n, _ in _DP.dep_keys(x, q["project"])} for q in shl.values() for x in q["jobs"]}
        up.update({(e["project"], e["name"]): {(p, n) for p, n, _ in waits.get((e["key"], e["name"])) or ()} for e in book})
        wait = {k: ds & blog for k, ds in up.items()}
        grow = True
        while grow:
            _check_budget()
            grow = False
            for k, ds in up.items():
                _check_budget()
                more = set().union(*(wait.get(d, ()) for d in ds)) - wait[k]
                if more:
                    wait[k] |= more
                    grow = True
        wait = {k: sorted([p, n] for p, n in v) for k, v in wait.items() if v and k not in blog}
        priv_refs = set()
        if priv_qs:
            if dead_deps:
                priv_refs.update(dead_deps)
            for q in list(shl.values()) + list(priv_qs):
                for x in q.get("jobs") or ():
                    for dp, dn, _ in _DP.dep_keys(x, q.get("project")):
                        priv_refs.add((dp, dn))
            dls = [ln for _, _, _, ln in (getattr(self, "dep_lanes", None) or ())] or [
                x[3] for x in (getattr(self, "peer_todo", None) or ())]
            for ln in dls:
                for dk_f in ("deps", "deps_any"):
                    for ds in (ln.get(dk_f) or {}).values():
                        for d in ds or ():
                            if len(d) >= 2:
                                priv_refs.add((d[0], d[1]))
        own_map = []
        self.shv = view = self._make_room(base, book, now, cut, owner_extra, wait, _norm_ext_reg(ext_reg, bool(reg_lanes)), own_map, priv_qs=priv_qs, priv_refs=priv_refs, card_cap=card_cap, card_cap_until=card_cap_until, live_ram=live_ram)
        if view and pol and pol.get("own"):
            view["owners"] = pol["own"]
        for k, v in shq.items():
            if view and v.get("forward"):
                view.setdefault("joint_lanes", {})[k] = v["forward"]
        peers = dict.fromkeys(h for ps in speers.values() for h in ps if h != self.host)
        views = dict(fc.views) if fc is not None else {h: self._peer_room_fallback(h, peer_room(self.peer_st[h]), now, pol) for h in peers}
        views[self.host] = view
        init_holds = {}
        for h_k, item in _pool_reservations(self.host, self.pool_holds, self.peer_st, views):
            init_holds.setdefault(item, []).append(h_k)
        lists = []
        for k, x in shl.items():
            v = shq[k]
            v["next"] = backlog_next(now, x, view) if v["take"] else None
            if not (v["fc"] and x["jobs"]):
                continue
            hosts = [h for h, p in speers[k].items() if h != self.host and (
                p.get("take") or (((views.get(h) or {}).get("ext_reg") or [0, (), 0, 0, 0])[4] and self._peer_reg_ok(h, x["project"], v["pool"]))
            )] + ([self.host] if (v["take"] or k in reg_lanes) else [])
            own_run = [y for y in base["jobs"] if (y.get("lane") or y["key"]) == k]
            run = [(y["project"], y["name"], _rel_t1(y), 0.0 if y.get("hold") else float(y.get("cards") or 0.0), bool(y.get("est_end")))
                   for y in own_run] + list(x["ext"] or ())
            run_hosts = [self.host] * len(own_run) + list(x.get("ext_hosts") or ())
            lists.append(dict(x, hosts=hosts, run=run, run_hosts=run_hosts, pk=v["pk"]))
        bl_pol, bl_use, bl_cuse, bl_pr, bl_pw = pol, use, cuse, peer_runs, peer_wait
        extra = fc.fair_share["extra"] if fc is not None else _backlog_share(self, now, pol, speers)
        if extra and "pools" not in extra:
            bl_pol, bl_use = extra["pol"], extra["use"]
            bl_pr = list(extra["runs"]) + list(extra["fallback"]) + _live_runs(base, now, bl_pol)
            if cuse is not None:
                bl_cuse = _S.usage_cuse(bl_pr, now, bl_pol["hl"], extra["cuse"], contended=False)
            if peer_wait is not None:
                bl_pw = set(peer_wait) | extra["wait"]
        bl_kw: dict = {"pol": bl_pol, "focus": focus, "use": bl_use, "cuse": bl_cuse, "peer_runs": bl_pr, "peer_wait": bl_pw, "dead_deps": dead_deps, "live_ram": live_ram, "init_holds": init_holds or None}
        if extra and "pools" in extra:
            bl_kw.update(extra)
        self.blin = (lists, views, dict(ends), bl_kw)   # 这一遍积压推演的输入：调 par 提示照原样换掉 par 再推一次（par_hints）
        self._bl_wait = wait
        self._bl_priv_refs = priv_refs
        self.peer_out = {}
        if not lists:
            return [], {}
        bl_live = {} if live_out is not None else None
        res = backlog_sched(now, lists, views, ends, self.dead, on_dep=on_dep, reasons=reasons, live_out=bl_live, priv_out=priv_out, priv_host=self.host, prev_place=prev_place, peer_out=self.peer_out, **bl_kw)
        if bl_live:
            for kk, adj in bl_live.items():
                if len(kk) == 2 and kk[0] == self.host and 0 <= kk[1] < len(own_map):
                    live_out[own_map[kk[1]]] = adj
        return res

    def spare_cards(self, cards, now):
        """此刻还能再放一行的卡（调 par 提示，#671 PR3：排除近 UTIL_WIN_S 内有新开跑任务的卡）。"""
        if not cards:
            return []
        t0 = {}
        for j in self.running.values():
            if not _C.is_hold(j["name"]):
                for u in j.get("gpus") or ():
                    t0[u] = max(t0.get(u, j["t0"]), j["t0"])
        uu = {g["i"]: g["uuid"] for g in self.info.get("gpus") or []}
        return [i for i in cards if uu.get(i) not in t0 or now - t0[uu[i]] >= _C.UTIL_WIN_S]

    def par_rows(self, q):
        """调 par 能让它早开跑的行（par_more 逐行问、par_hints 封顶 N）：清单 q（forecast 的队列项）里还没开跑的非占位、非成组、依赖此刻已满足的，
        至多 PAR_MAX 行。等依赖的行调了 par 也要等依赖，占位任务不占资源，成组的要整组一起放。"""
        return [x for x in q["jobs"] if not x["hold"] and not x.get("gang") and not self.dep_waiting(q["project"], x)][:_C.PAR_MAX]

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
                sk = (spec_key(x), q["project"], None if al is None else tuple(al))
                if sk in bad:
                    continue
                y = dict(x, key=_Q.run_key(q, x["name"]), lane=k, project=q["project"], allowed=al)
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

    def _comp_fc_info(self, queues, pol):
        grp = {backlog_group(q["shared"], q["project"], q.get("joint")): (q["shared"], q["project"] if q["shared"] == _P.DOMAIN else None)
               for q in queues if q.get("shared") and not q.get("drain") and not q.get("joint")}
        sp = self.shared_pools(pol)
        if not grp and not sp and not any(q.get("joint") for q in queues):
            return {}, {}, []
        me = {"joint_scope": {q["key"]: q["project"] for q in queues if q.get("joint") and not q.get("drain")},
              "shared_pools": sp, "shared_scope": self.shared_scope(pol), "caps": list(_C.CAPS),
              "shared_lists": list((getattr(self, "shq", None) or {}).values())}
        sts = dict(self.peer_st, **{self.host: me})
        return comp_fc(sts, grp, _C.SHQ_FC_HYST_S)

    def _joint_proxy(self, pid, project, rid):
        """无本地授权的推演机只读消费者上报的资源和依赖，不打开登记目录。"""
        latest = None
        stamp = (0, 0)
        for h, st in sorted(self.peer_st.items()):
            data = ((st.get("shared_room") or {}).get("joint_lanes") or {}).get(rid)
            if not data or not _P.consumes(st, pid, project, joint={"id": rid}):
                continue
            sl = next((s for s in st.get("shared_lists") or () if s.get("joint") == rid), None)
            if not sl or sl.get("drain") or sl.get("generation") != data["generation"]:
                continue
            if not joint_host_pool(st, data, h):
                continue
            at = (data["generation"], st["t"])
            if at > stamp:
                stamp = at
                latest = dict(key=rid, project=project, shared=pid, joint={"id": rid},
                              root=sl["root"], jobs=sl["jobs"], par=sl["par"], gpus=None,
                              generation=at[0], _hosts=data["_hosts"], _proxy=True, _forward=data)
        return latest

    def _proxy_shared_queues(self, queues, fchs, all_grp, pol):
        own_k, sc, out = {q["key"] for q in queues}, self.shared_scope(pol), []
        for g, fh in sorted(fchs.items()):
            if fh != self.host or g not in all_grp:
                continue
            if len(all_grp[g]) == 3:
                if all_grp[g][2] not in own_k:
                    proxy = self._joint_proxy(*all_grp[g])
                    if proxy:
                        out.append(proxy)
                continue
            pid, proj = all_grp[g]
            if (pid in sc and sc[pid] is None) or (proj is not None and proj in (sc.get(pid) or ())):
                continue
            for q in self.shared_dir(pid, lambda reg, pr=proj: pr is None or reg["project"] == pr):
                if q["key"] in own_k:
                    continue
                if any(_P.consumes(st, pid, q["project"]) and _C.SHARED_CAP in (st.get("caps") or ())
                       and any(not x.get("drain") and _P.same_list(q, x.get("root"), x.get("jobs")) for x in st.get("shared_lists") or ())
                       for st in self.peer_st.values()):
                    own_k.add(q["key"])
                    out.append(dict(q, _proxy=True))
        return out

    def pool_fc(self, queues, pol):
        """各来源组积压推演机 {group: 主机}（#671/#920）。"""
        return self._comp_fc_info(queues, pol)[0]

    def _forecast_stale_cap_cards(self, now, shut, throttled):
        """找出非 CFS 限流期利用历史已过期需按宽限回收的 ufull 卡集合。"""
        if (shut and throttled) or not self.ufull:
            return frozenset()
        recent_gpu_ends = {}
        cut_u = now - _C.UTIL_WIN_S
        is_sorted = isinstance(self.hist, _C.HistRows) and len(self.hist) == len(self.hist.ts)
        for h in reversed(self.hist):
            t1_h = h.get("t1")
            if not isinstance(t1_h, (int, float)) or isinstance(t1_h, bool):
                continue
            if t1_h <= cut_u:
                if is_sorted:
                    break
                continue
            if h.get("shared_hist") or h.get("host") not in (None, self.host) or _C.is_hold(h.get("name") or ""):
                continue
            for u in h.get("gpus") or ():
                if u in self.ufull and t1_h > recent_gpu_ends.get(u, 0.0):
                    recent_gpu_ends[u] = float(t1_h)
        return frozenset(
            u for u in self.ufull
            if uwin_stale_card_cap(self.uwin.get(u),
                                   [j for j in self.running.values() if not _C.is_hold(j["name"]) and not j.get("vrel") and u in (j.get("gpus") or ())],
                                   now, recent_end=recent_gpu_ends.get(u))
        )

    def _forecast_ext_claims(self, q, cl, now, pol):
        """汇总共享清单 q 在其他主机上的活跃认领，返回 (ext, ext_hosts)。"""
        ext, ext_hosts = [], []
        for c in cl:
            if c[3] == self.host and not q.get("joint"):
                continue
            pend_c = None if c[3] not in self.peer_st else (self.peer_ends.get(c[3]) or {}).get((q["project"], c[0]))
            ec = pj = None
            est_c = False
            if c[3] in self.peer_st:
                pst = self.peer_st[c[3]]
                pj = next((j for j in pst.get("running") or ()
                           if isinstance(j, dict) and j.get("kind", "queue") == "queue"
                           and j.get("name") == c[0] and j.get("project") == q["project"]
                           and (not q.get("joint") or (j.get("joint") == q["key"] and j.get("attempt") == c[4]))
                           and (not j.get("queue") or _P.same_list(q, j.get("root"), j.get("queue")))), None)
                if pj is not None:
                    if _C.is_hold(c[0]):
                        ec = 0.0
                    else:
                        peer_info = pst.get("info") or {}
                        if pj.get("vrel") or (pj.get("use") or {}).get("sus_on"):
                            ec = 0.0
                        elif _fin(pj.get("cards")):
                            ec = pj["cards"]
                        else:
                            # 旧同伴无 cards，沿用清单提示，缺估值时由车道的默认卡数预记。
                            ng = len(pj.get("gpus") or ())
                            vr = (pj.get("est") or {}).get("vram")
                            if vr is None:
                                vr = pj.get("vram")
                            if _fin(vr) or pj.get("excl") or not ng:
                                ec = _P.host_cards(peer_info, ng, vr if _fin(vr) else 0.0, pj.get("excl"), _P.job_util(pj))
                        if pend_c is None:
                            pr_rm = pst.get("shared_room") or {}
                            pr_et = pr_rm.get("est_t1") if isinstance(pr_rm.get("est_t1"), dict) else {}
                            pr_proj = pr_rm.get("proj") if isinstance(pr_rm.get("proj"), dict) else {}
                            pr_nrun = _room_count(pr_rm, "nrun")
                            cand_et = []
                            pj_t0 = pj.get("t0") if _fin(pj.get("t0")) else None
                            for jidx, rj in _P.decode_room_jobs(pr_rm.get("jobs") if pr_et else None, pr_nrun):
                                if rj["name"] == c[0] and rj["t1"] is None and str(jidx) in pr_et:
                                    if str(jidx) in pr_proj and pr_proj[str(jidx)] != q["project"]:
                                        continue
                                    ev_raw = pr_et[str(jidx)]
                                    if not _fin(ev_raw):
                                        continue
                                    if pj_t0 is not None and rj["t0"] is not None and abs(rj["t0"] - pj_t0) > 2.0:
                                        continue
                                    cand_et.append(float(ev_raw))
                            if len(cand_et) == 1:
                                pend_c = cand_et[0]
                            if pend_c is None:
                                pm = pr_rm.get("model") or _P.gpu_model(peer_info)
                                pend_c = _S.fallback_run_end(pj, now, self.hist, host=c[3], model=pm, pol=pol, resets=getattr(self, "hist_resets", None))
                            if pend_c is not None:
                                est_c = True
            if q.get("joint") and (c[3] not in self.peer_st or pj is None):
                pend_c = None
            ext.append((q["project"], c[0], pend_c, ec, est_c) if est_c else ((q["project"], c[0], pend_c) if ec is None else (q["project"], c[0], pend_c, ec)))
            ext_hosts.append(c[3])
        return ext, ext_hosts

    def _forecast_collect_queues(self, queues, wait, now, pol, held, ctx, g_whole_reg):
        """组装推演队列输入 (qs, shl, shq, full, info, guest_stuck_lanes, reg_lanes)。"""
        fchs, proxy_qs = ctx["fchs"], ctx["proxy_qs"]
        shut, throttled = ctx["shut"], ctx["throttled"]
        gpar_empty_lanes, lvl, g_whole = ctx["gpar_empty_lanes"], ctx["lvl"], ctx["g_whole"]
        qs, info, guest_stuck_lanes, reg_lanes = [], {}, {}, set()
        heads, row_since_by, lanes = {}, {}, {}
        for r in sorted(wait, key=lambda r: -r["since"]):
            lk = _C.lane_key(r)
            heads[lk] = r
            if not r.get("held") and not r.get("dep"):
                row_since_by.setdefault(lk, {})[r["name"]] = r["since"]
        for j in self.running.values():
            lanes.setdefault(_C.lane_key(j), []).append(j["name"])
        shq, shl, full = {}, {}, {}
        for q in list(queues) + proxy_qs:
            k, is_prx = q["key"], bool(q.get("_proxy"))
            fck = is_prx or (bool(q.get("shared")) and not q.get("drain") and fchs.get(backlog_group(q["shared"], q["project"], q.get("joint"))) == self.host)
            if not is_prx and ((k in held and not fck) or (k not in lanes and k not in heads and not q.get("shared")) or k not in self.qlists):
                continue
            cur = [] if is_prx else lanes.get(k, [])
            cl = [c for c in ctx["claims"].get(k, ()) if c[0] not in cur]
            if q.get("_forward"):
                marks, pend = set(), q["_forward"]["rows"]
            else:
                qrows = [(n, _Q.row_hints(n, c)) for n, c in _Q.list_jobs(q)] if is_prx else self.qlists[k][1]
                if is_prx and not q.get("_jobs_ok"):
                    continue
                qrows = _CR.order(self.excl_hold, q, qrows, now)
                marks, pend = _Q.rows_left(q["state"], qrows, list(cur) + [c[0] for c in cl], skip_verify=True)
            if marks is None:
                continue
            if "paused" in marks or q.get("drain"):
                pend = []
            ext, ext_hosts = None, None
            if q.get("shared") and not q.get("drain"):
                ext, ext_hosts = self._forecast_ext_claims(q, cl, now, pol)
                fch = fchs.get(backlog_group(q["shared"], q["project"], q.get("joint")))
                shq[k] = {"next": None, "take": False, "fc": fch == self.host, "fch": fch, "pool": q["shared"], "project": q["project"],
                          "pk": _P.path_key(_P.list_path(q["root"], q["jobs"])), **({"_proxy": True} if is_prx else {})}
                if q.get("joint") and not is_prx and fch and fch not in q["_hosts"]:
                    # 不转发命令、环境和文件依赖。认领包含本机行，代理据此扣全局窗口。
                    shq[k]["forward"] = dict(_hosts=q["_hosts"], generation=q["generation"],
                                             claims=ctx["claims"][k],
                                             rows=[(n, dict(h, needs=[])) for n, h in pend])
                if not (cur or pend):
                    continue
            host_gated = ctx["disk_gate"] or ctx["gate"]
            take = (not is_prx) and (k not in held) and (not host_gated)
            hit = (not is_prx) and (cur or k not in heads) and pend and self.override_hit(dict(pend[0][1], q=q, key=k, kind="queue", name=pend[0][0], project=q["project"]), lasting=True, now=now, pol=pol)
            if hit and hit[0] != "deadline":
                take = False
                if not fck:
                    pend = []
            if not is_prx and g_whole and pend:
                if g_whole_reg and take:
                    take = False
                    if k in shq:
                        reg_lanes.add(k)
                else:
                    take = False
                    if not fck:
                        guest_stuck_lanes[k] = g_whole
                        info[k] = {"root": q["root"], "queue": q["jobs"], "project": q["project"], "kind": "queue"}
                        continue
            vt_memo = {}
            def _vtail_for(n, h):
                if _C.is_hold(n) or h["ngpu"] != 1 or h.get("excl"):
                    return None
                rk = (q["project"], h["tag"], _C.base_name(n))
                if rk not in vt_memo:
                    vt_memo[rk] = self._vtail_info({"project": q["project"], "tag": h["tag"], "name": n})[1]
                return vt_memo[rk]
            jobs = []
            for n, h in pend:
                _check_budget()
                x_r = {"key": k, "name": n, "project": q["project"], "gang": None if _C.is_hold(n) else h["gang"]}
                dk_r = self.dur_k(dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"]))
                if is_prx:
                    d0_p = None if _C.is_hold(n) else dk_r(1)
                    dur_r, cut_r, cr_r = (d0_p["min"], d0_p["cut"], _S.dur_c_ref(d0_p)) if d0_p else (None, None, 1.0)
                else:
                    dur_r, cut_r = self.req_dur(x_r, now=now), self.req_dur(x_r, cut=True, now=now)
                    cr_r = 1.0 if _C.is_hold(n) else _S.dur_c_ref(self.durs.get(k, {}).get(n))
                est_r = self.qest.get(k, {}).get(n) or _S.estimate(self.hist, dict(h, name=n, project=q["project"]), live=self.live_cpu(), resets=getattr(self, "hist_resets", None))
                jobs.append(self.job_spec(n, dict(h, q=q) if q.get("joint") else h, est_r, dur_r, dk_r, cut_r, v_tail=_vtail_for(n, h), c_ref=cr_r))
            par, wpar, allowed, gpar, gpar_until, gpar_empty, par_lvl = q.get("par") or 1, None, q["gpus"], None, None, False, 0
            if par > 1 and not is_prx:
                if cur and shut and throttled:
                    wpar = max(1, len(cur))
                    gpar_until = now + _C.GPAR_TRANSIENT_S
                    gpar_empty = k in gpar_empty_lanes
                elif lvl.get(k, 0) > 0:
                    par_lvl = lvl[k]
            qe = {"key": k, "kind": "queue", "project": q["project"], "allowed": allowed, "par": par, "gpar": gpar,
                  "shared": q.get("shared"),
                  **({"wpar": wpar} if wpar is not None else {}),
                  **({"gpar_until": gpar_until} if gpar_until is not None else {}),
                  **({"gpar_empty": True} if gpar_empty else {}),
                  **({"par_lvl": par_lvl} if par_lvl else {}),
                  **({"row_since": row_since_by[k]} if k in row_since_by else {}),
                  "since": heads[k]["since"] if k in heads else now, "jobs": jobs}
            info[k] = {"root": q["root"], "queue": q["jobs"], "project": q["project"], "kind": "queue",
                       **({"shared": q["shared"]} if q.get("shared") else {}),
                       **({"fc": True, "proxy": True} if is_prx else {})}
            if q.get("joint") and k in shq:
                binding = dict(joint=k, generation=q["generation"])
                info[k].update(binding)
                shq[k].update(binding)
                owners = {r["name"]: r["wait_pool"] for h in ctx["speers"][k] if h != self.host
                          for r in self.peer_st[h].get("waiting") or () if r.get("joint") == k
                          and r.get("generation") == q["generation"] and r.get("wait_pool") == q["_hosts"][h]}
                owners.update({r["name"]: r["wait_pool"] for r in wait if _C.lane_key(r) == k and r.get("wait_pool")})
                qe.update(binding, wait_pools=owners)
            if k in shq:
                shq[k]["take"] = take and bool(pend)
                shl[k] = dict(qe, ext=ext, ext_hosts=ext_hosts)
            else:
                qs.append(qe)
            if jobs and len(cur) + len(cl) >= par:
                full[k] = qe
        for r in wait:
            if r["kind"] == "slot" and _C.lane_key(r) not in held:
                qs.append({"key": r["key"], "kind": "slot", "project": r["project"], "allowed": None, "since": r["since"],
                           "jobs": [ctx["requests"][r["key"]]]})
        for j in self.running.values():
            jq = j.get("q") or {}
            info.setdefault(_C.lane_key(j), {"root": None, "queue": None, "project": j.get("project"), "kind": j.get("kind", "queue")} if not jq.get("shared") else
                            {"root": jq["root"], "queue": jq["jobs"], "project": j.get("project"), "kind": "queue", "shared": jq["shared"]})
        for r in wait:
            info.setdefault(r["key"], {"root": None, "queue": None, "project": r["project"], "kind": r["kind"]})
        return qs, shl, shq, full, info, guest_stuck_lanes, reg_lanes

    def _forecast_card_caps(self, base, cards, shut, throttled, stale_cap_cards, now):
        """非 CFS 限流期按此刻不可加行的卡计算卡级满载并发容量基线 (card_cap, card_cap_until)。"""
        if shut and throttled:
            return None, None
        full_cards = base["cards"] if shut else [c for c in base["cards"] if c["i"] not in cards] if cards is not None else []
        if not full_cards:
            return None, None
        card_n = {}
        for y in base["jobs"]:
            if not y["hold"] and not y.get("vrel"):
                for u in y["gpus"]:
                    card_n[u] = card_n.get(u, 0) + 1
        card_cap = {c["uuid"]: max(1, card_n.get(c["uuid"], 0)) for c in full_cards}
        stale_u = {c["uuid"]: now + _C.GPAR_TRANSIENT_S for c in full_cards if c["uuid"] in stale_cap_cards}
        return card_cap, (stale_u or None)

    @staticmethod
    def _forecast_apply_bl_adj(sim_run, out, bl_adj):
        """将共享积压 PS 调整写回本机在跑与计划行副本，返回 (sim_run, next_bl_ext)。"""
        s_jobs, n_run, next_bl_ext = list(sim_run["jobs"]), len(sim_run["jobs"]), {}
        for pos_i, (new_t1, new_vt) in bl_adj.items():
            if pos_i < n_run:
                ly = dict(s_jobs[pos_i])
                if ly.get("t1") is not None:
                    ly["t1"] = new_t1
                elif ly.get("est_t1") is not None:
                    ly["est_t1"] = new_t1
                if new_vt is not None and ly.get("reclaim"):
                    ly["reclaim"] = [[new_vt, ev[1], ev[2]] if ev[1] == "vram" else list(ev) for ev in ly["reclaim"]]
                s_jobs[pos_i] = ly
                next_bl_ext[(ly["key"], ly["name"])] = (new_t1, new_vt)
            elif pos_i - n_run < len(out):
                eo = out[pos_i - n_run]
                eo["t1"] = new_t1
                next_bl_ext[(eo["key"], eo["name"])] = (new_t1, new_vt)
        return dict(sim_run, jobs=s_jobs), next_bl_ext

    def forecast(self, queues, reqs, limits, now, pol):
        """本轮采集、求解和诊断全部完成后一次发布，超时只更新诊断。"""
        marks = {"start": _time.monotonic(), "passes": 0,
                 "periodic": self.plan_key is not None and now - self.plan["t"] >= _C.FORECAST_EVERY}
        token = _forecast_start.set(marks["start"])
        samples, result, fc = {}, {}, None
        old = self.plan_key
        try:
            fc = build_forecast_input(self, queues, reqs, limits, now, pol, samples=samples, marks=marks)
            result = solve_forecast(fc, marks)
        except _ForecastTimeout:
            samples = {}
            aborted = True
        else:
            aborted = False
        finally:
            _forecast_start.reset(token)
        marks["end"] = _time.monotonic()
        key = marks.get("key", old)
        versions = fc.peer_versions if fc else tuple(st["t"] for st in self.peer_st.values() if st.get("t"))
        diag = _forecast_diag(old, key, self.plan, now, marks, aborted, result, self.host, versions,
                              (self.forecast_diag or {}).get("jobs", 0))
        if aborted or "over" in result.get("plan", {}):
            if not (self.forecast_diag or {}).get("aborted") or (self.forecast_diag or {}).get("changed") != diag["changed"]:
                action = ("沿用上次排期" if self.plan["t"] else "暂无可用排期") if aborted else "跳过进一步推演"
                self.wlog("推演用了 %.1f 秒，超过预算 %g 秒，%s" % (marks["end"] - marks["start"], _C.FORECAST_BUDGET_S, action))
        vars(self).update(samples, **result, forecast_diag=diag)

    def _calc_eta_hi(self, now, t_go, over, qs, focus, base_ends, waits, gangs, sim_kw, sim_base, sim_run, out, stuck, ext_reg, reg_lanes):
        if over or _time.monotonic() - t_go > _C.FORECAST_BUDGET_S * 0.5:
            return {}
        bl_l, bl_v, _, bl_kw = self.blin
        has_lu = any(not y.get("hold") and y.get("est_end") and _fin(y.get("est_t1")) and y["est_t1"] > now for y in sim_base["jobs"])
        if not (ext_reg or has_lu or any(isinstance(v, dict) and (v.get("ext_reg") or v.get("est_t1")) for v in bl_v.values())
                or any(any(len(x) >= 5 and x[4] and _fin(x[2]) and x[2] > now for x in L.get("run") or ()) for L in bl_l)):
            return {}
        def _col(rjs, ojs, mp=None):
            mp = {} if mp is None else mp
            for y in rjs:
                mp.setdefault(y.get("lane") or y["key"], []).append(_rel_t1(y))
            for e in ojs:
                mp.setdefault(e.get("lane") or e["key"], []).append(e.get("t1"))
            return mp
        bm = _col(sim_run["jobs"], out)
        for L in bl_l:
            bm.setdefault(L["key"], []).extend(x[2] for x in L.get("run") or ())
        base_end = {k: max(float(x) for x in ts) for k, ts in bm.items() if k not in stuck and ts and all(_fin(x) for x in ts)}
        if not base_end:
            return {}
        sc, cut = (lambda et: min(now + _C.FORECAST_S, now + max(0.0, float(et) - now) * _C.EXT_UNK_HI_MULT)), self.cutoff()
        sh = lambda rcs, d, ri=0: [[(int(round(max(now, float(e[0]) + d))) if ri else max(now, float(e[0]) + d))] + list(e[1:]) if len(e) >= 3 and e[1] == "vram" else list(e) for e in rcs]
        sb_j = []
        for y in sim_base["jobs"]:
            if not y.get("hold") and y.get("est_end") and _fin(y.get("est_t1")) and y["est_t1"] > now:
                e0, e1 = float(y["est_t1"]), sc(y["est_t1"])
                yj = dict(y, est_t1=e1)
                if _fin(y.get("_ps_d0")) and float(y["_ps_d0"]) > 0:
                    yj["_ps_d0"] = float(y["_ps_d0"]) * (e1 - now) / (e0 - now)
                if y.get("reclaim") and e1 > e0:
                    yj["reclaim"] = sh(y["reclaim"], e1 - e0)
                sb_j.append(yj)
            else:
                sb_j.append(y)
        sb_hi, er_hi = dict(sim_base, jobs=sb_j), (_hi_ext_reg(sim_base, ext_reg, now, cut) if ext_reg else None)
        hi_base = dict(base_ends)
        hi_base.update(((y["project"], y["name"]), y["t1"]) for y in sb_j)
        vh_p = {}
        for h, v in (bl_v.items() if bl_l else ()):
            if h == self.host or not isinstance(v, dict):
                continue
            v2 = dict(v)
            if isinstance(v2.get("est_t1"), dict):
                em, pm, rm = {}, dict(v2["ps_d0"]) if isinstance(v2.get("ps_d0"), dict) else None, dict(v2["reclaim"]) if isinstance(v2.get("reclaim"), dict) else None
                for k, val in v2["est_t1"].items():
                    if _fin(val):
                        v0, v1 = float(val), sc(val)
                        em[k] = int(round(v1))
                        if v0 > now:
                            if pm and k in pm and _fin(pm[k]) and float(pm[k]) > 0:
                                pm[k] = int(round(float(pm[k]) * (v1 - now) / (v0 - now)))
                            if rm and k in rm and v1 > v0 and isinstance(rm[k], list):
                                rm[k] = sh(rm[k], v1 - v0, 1)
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
            vh_p[h] = v2
        lhi = [dict(L, run=[(x[0], x[1], sc(x[2]), x[3], x[4]) if (len(x) >= 5 and x[4] and _fin(x[2]) and x[2] > now) else x for x in L.get("run") or ()]) for L in bl_l]
        hi_loc, hi_n, hi_by, stuck_hi = {}, (3 if waits else 1), {}, {}
        for pi in range(hi_n):
            hi_e = dict(hi_base)
            hi_e.update(hi_loc)
            out_hi, stuck_hi, book_hi, live_hi, bo_hi = [], {}, [], [], []
            if qs or (bl_l and (ext_reg or has_lu)):
                out_hi, stuck_hi = simulate(now, sb_hi, qs, focus, cut, ends=hi_e, gangs=gangs, book=book_hi, live_out=live_hi, ext_reg=er_hi, **sim_kw)
            hi_by = _col(live_hi or sb_j, out_hi)
            if bl_l and _time.monotonic() - t_go < _C.FORECAST_BUDGET_S * 0.75:
                vh = dict(vh_p)
                if self.host in bl_v and isinstance(bl_v[self.host], dict):
                    vh[self.host] = self._make_room(dict(sb_hi, jobs=live_hi or sb_j), book_hi, now, cut, sim_kw["owner_extra"], getattr(self, "_bl_wait", None), _norm_ext_reg(er_hi, bool(reg_lanes)), priv_qs=qs, priv_refs=getattr(self, "_bl_priv_refs", None), card_cap=sim_kw.get("card_cap"), card_cap_until=sim_kw.get("card_cap_until"), live_ram=sim_kw.get("live_ram"))
                hi_be = dict(hi_e)
                hi_be.update(((y["project"], y["name"]), y["t1"]) for y in (live_hi or sb_j) if y.get("t1") is not None)
                hi_be.update(((e["project"], e["name"]), e["t1"]) for e in out_hi)
                po_hi = {}
                bo_hi, bs_hi = backlog_sched(now, lhi, vh, hi_be, self.dead, priv_out=po_hi, priv_host=self.host, **bl_kw)
                if po_hi:
                    out_hi = _apply_priv_out(out_hi, stuck_hi, qs, po_hi, {g["i"]: g["uuid"] for g in self.info.get("gpus") or ()})
                    hi_by = _col(live_hi or sb_j, out_hi)
                for L in lhi:
                    hi_by.setdefault(L["key"], []).extend(x[2] for x in L["run"])
                _col((), bo_hi, hi_by)
                stuck_hi.update(bs_hi)
            if pi + 1 >= hi_n or _time.monotonic() - t_go >= _C.FORECAST_BUDGET_S * 0.75:
                break
            nxt = {(e["project"], e["name"]): e["t1"] for e in out_hi + bo_hi}
            if nxt == hi_loc:
                break
            hi_loc = nxt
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

    def plan_lanes(self, run, out, stuck, info, waits, on_dep=None, more=None, reasons=None, eta_hi=None):
        """推演结果（simulate 的排上的与排不上的，加开始时在跑的 run）→ 状态里 plan 的车道 [{root, queue, project, kind, jobs, stuck, stuck_dep, more, eta_reasons, eta_hi}]。"""
        idx = {g["uuid"]: g["i"] for g in self.info.get("gpus") or []}
        lanes, rel_ts = {}, {}
        for e in [dict(x, run=True) for x in run] + out:
            _check_budget()
            lk = e.get("lane") or e["key"]
            rel_ts.setdefault(lk, []).append(_rel_t1(e))
            ln = lanes.setdefault(lk, dict(info[lk], jobs=[], stuck=None, stuck_dep=None))
            x = {"name": e["name"], "t0": round(e["t0"]), "t1": e["t1"] and round(e["t1"]),
                 "gpus": [u if _iint(u) else idx.get(u) for u in e["gpus"]],
                 **({"run": True} if e.get("run") else {"after": e["after"]} if e.get("after") else {}),
                 **({"est_end": True, "est_t1": round(e["est_t1"])} if e.get("est_end") and _fin(e.get("est_t1")) else {}),
                 **({"est_overrun": True} if e.get("est_overrun") else {}),
                 **({"host": e["host"]} if e.get("host") else {}),
                 **({"gpu_n": e["gpu_n"]} if not e.get("run") and e.get("gpu_n") is not None else {}),
                 **({"excl": e["excl"]} if not e.get("run") and e.get("excl") else {}),
                 **({"gang": e["gang"]} if e.get("gang") else {})}     # 成组的组名：同组的在各台的推演里一起开跑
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
    result = _ForecastRun(fc).forecast(fc, marks)
    _check_budget()
    return dict(result, _plan_anchors=fc.next_anchors)


class _ForecastRun(ForecastMixin):
    """每次求解独占的临时状态。只接收快照，不持有 worker。"""
    dep_met = _DP.DepsMixin.dep_met
    dep_waiting = _DP.DepsMixin.dep_waiting

    def __init__(self, fc):
        self.host = fc.host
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
        qs, shl, shared, full, info, guest_stuck_lanes, reg_lanes = fc.queues
        shq = {k: dict(v) for k, v in shared.items()}
        more = self.par_more({k: q for k, q in full.items() if k not in shq or shq[k]["take"]}, base, now,
                             base["spare"], fc.events["shut"] and fc.events["throttled"]) if full else {}
        for k, n in more.items():
            if k in shq and n:
                shq[k]["more"] = n
        focus = {o.get("target") for o in self.ovr if o["kind"] == "focus"}
        use = _S.usage(peer_runs, now, pol["hl"], hist_use, default_min=_C.DEFAULT_CHARGE_MIN)
        own_past = _live_runs(sim_base, now, pol)
        cuse = _S.usage_cuse(list(peer_runs) + own_past, now, pol["hl"], hist_cuse, contended=False)
        waits = {(_Q.run_key(q, x["name"]), x["name"]): _DP.dep_keys(x, q["project"]) for q in list(qs) + [x for k, x in shl.items() if shq[k]["fc"]] for x in q["jobs"]}
        waits.update(fc.dependencies["running"])
        waits = {k: v for k, v in waits.items() if v}
        gangs = base["gangs"]
        local_ends, run_ends, bl_ext = {}, None, {}
        need_iter = bool(waits or any(e is None for g in gangs.values() for e in g["local"].values()))
        max_pass = 6 if (need_iter or (shl and qs)) else 1
        t_go = _forecast_start.get()
        over = False
        self.shv = None
        self.blin = ([], {}, {}, {})
        local_wait = [r for r in wait if not r.get("held") and not r.get("dep")]
        sim_peer_wait = peer_wait | _S.wait_gpu_projs([r for r in local_wait if r["lane"] in shl])
        bl_peer_wait = peer_wait | _S.wait_gpu_projs([r for r in local_wait if r["lane"] not in shl])
        reasons = {}
        sim_run = sim_base
        sim_kw: dict = dict(pol=pol, use=use, dead=self.dead, card_cap=card_cap, owner_extra=g_gpus, cuse=cuse,
                      peer_runs=peer_runs, peer_wait=sim_peer_wait, dead_deps=dd,
                      live_ram=live_ram, card_cap_until=card_cap_until)
        prev_place = fc.prev_place
        for i in range(max_pass):
            _check_budget()
            marks["passes"] = i + 1
            ends_in = dict(base_ends)
            ends_in.update(local_ends)
            ends_in.update(((y["project"], y["name"]), y["t1"]) for y in base["jobs"])
            if run_ends:
                ends_in.update(run_ends)
            on_dep, reasons, first, book, live_sim = {}, {}, {}, [], []
            out, stuck = simulate(now, sim_base, qs, focus, self.cutoff(), ends=ends_in, on_dep=on_dep,
                                  gangs=gangs, first=first, book=book, live_out=live_sim,
                                  reasons=reasons, _ext_adj=bl_ext or None, ext_reg=ext_reg, prev_place=prev_place, **sim_kw)
            sim_run = dict(sim_base, jobs=live_sim) if live_sim else sim_base
            next_bl_ext = {}
            if shl:
                ends_in.update(((y["project"], y["name"]), y["t1"]) for y in sim_run["jobs"] if y.get("t1") is not None)
                ends_in.update(((e["project"], e["name"]), e["t1"]) for e in out)
                own_r = _live_runs(sim_run, now, pol)
                bl_runs_r = list(peer_runs) + own_r
                bl_adj, bl_priv = {}, {}
                bo, bstuck = self.shared_backlog(now, shl, shq, speers, sim_run, book, g_gpus, ends_in, on_dep, waits,
                                                 pol=pol, focus=focus, use=hist_use, cuse=cuse, peer_runs=bl_runs_r, peer_wait=bl_peer_wait, dead_deps=dd, live_ram=live_ram, reasons=reasons, live_out=bl_adj, ext_reg=ext_reg, reg_lanes=reg_lanes, priv_qs=qs, priv_out=bl_priv, card_cap=card_cap, card_cap_until=card_cap_until, prev_place=prev_place, fc=fc)
                if bl_adj:
                    sim_run, next_bl_ext = self._forecast_apply_bl_adj(sim_run, out, bl_adj)
                if bl_priv:
                    out = _apply_priv_out(out, stuck, qs, bl_priv, {g["i"]: g["uuid"] for g in self.info.get("gpus") or ()})
                out = out + bo
                stuck.update(bstuck)
            new_local = {(e["project"], e["name"]): e["t1"] for e in out}
            new_run = {(y["project"], y["name"]): y["t1"] for y in sim_run["jobs"]}
            ends_out = dict(base_ends)
            ends_out.update(new_run)
            ends_out.update(new_local)
            unk = any(e is None for g in gangs.values() for e in g["local"].values())
            if i + 1 >= max_pass or (not unk and not need_iter and next_bl_ext == bl_ext) or (not unk and new_local == local_ends and new_run == run_ends and next_bl_ext == bl_ext):
                break
            over = _time.monotonic() - t_go > _C.FORECAST_BUDGET_S
            if over:
                break
            local_ends, run_ends, bl_ext = new_local, new_run, next_bl_ext
            gangs = {gk: dict(g, local={x: first.get(x) if e is None else e for x, e in g["local"].items()}) for gk, g in gangs.items()}
            sim_base = _refresh_hold_ends(sim_base, waits, ends_out, self.dead, now)
        for k, why in guest_stuck_lanes.items():
            stuck.setdefault(k, why)
        over = over or _time.monotonic() - t_go > _C.FORECAST_BUDGET_S

        def rerun(pars):
            """调 par 提示：把这几条清单的 par 换掉、别的输入照最后一遍原样再推一次（私有+共享同入统一堆），返回排上的。"""
            o2, s2, b2, l2 = [], {}, [], []
            priv_chg = any(q["key"] in pars for q in qs)
            q2 = [dict({x: v for x, v in q.items() if x not in ("wpar", "gpar_until", "gpar_empty", "par_lvl")}, par=pars[q["key"]]) if q["key"] in pars else q for q in qs]
            if priv_chg:
                o2, s2 = simulate(now, sim_base, q2, focus, self.cutoff(), ends=ends_in, gangs=gangs, book=b2, live_out=l2, _ext_adj=bl_ext or None, ext_reg=ext_reg, **sim_kw)
            lists, views, ends, bl_kw = self.blin
            sh_chg = any(L["key"] in pars for L in lists)
            if lists and (sh_chg or (priv_chg and self.host in views)):
                l2_sh = [dict({k: v for k, v in L.items() if k != "par_lvl"}, par=pars[L["key"]]) if L["key"] in pars else L for L in lists] if sh_chg else lists
                v2, e2 = views, ends
                if priv_chg and self.host in views:
                    sb2 = dict(sim_base, jobs=l2) if l2 else sim_base
                    v2 = dict(views)
                    v2[self.host] = self._make_room(sb2, b2, now, self.cutoff(), g_gpus, getattr(self, "_bl_wait", None), _norm_ext_reg(ext_reg, bool(reg_lanes)), priv_qs=q2, priv_refs=getattr(self, "_bl_priv_refs", None), card_cap=card_cap, card_cap_until=card_cap_until, live_ram=live_ram)
                    e2 = dict(ends)
                    e2.update(((y["project"], y["name"]), y["t1"]) for y in sb2["jobs"] if y.get("t1") is not None)
                    e2.update(((e["project"], e["name"]), e["t1"]) for e in o2)
                po2 = {}
                bo2, _ = backlog_sched(now, l2_sh, v2, e2, self.dead, priv_out=po2 if priv_chg else None, priv_host=self.host if priv_chg else None, **bl_kw)
                if priv_chg and po2:
                    o2 = _apply_priv_out(o2, s2, q2, po2, {g["i"]: g["uuid"] for g in self.info.get("gpus") or ()})
                if sh_chg:
                    o2 = o2 + bo2
            return o2
        marks["eta_hi"] = _time.monotonic()
        eta_hi = self._calc_eta_hi(now, t_go, over, qs, focus, base_ends, waits, base["gangs"], sim_kw, sim_base, sim_run, out, stuck, ext_reg, reg_lanes)
        marks["par_hints"] = _time.monotonic()
        hints = {} if over or not full else self.par_hints(now, full, more, shq, speers, out, rerun)
        finished = _time.monotonic()
        marks["done"] = marks["par_hints"] if over or not full else finished
        over = over or finished - t_go > _C.FORECAST_BUDGET_S
        _check_budget()
        lanes = self.plan_lanes(sim_run["jobs"], out, stuck, info, waits, on_dep, more=hints, reasons=reasons, eta_hi=eta_hi)
        plan = {"t": now, "lanes": lanes}
        if over:
            plan["over"] = round(_time.monotonic() - t_go)
        publication = self._publication(fc, qs, info, over)
        return dict(plan=plan, ends=ends_out, shv=self.shv, blin=self.blin, gang_eta=first, **publication,
                    starts={(e["key"], e["name"]): round(e["t0"]) for e in out},
                    shq={k: v for k, v in shq.items() if not v.get("_proxy")})

    def _publication(self, fc, qs, info, over):
        """只发布最后一次联合求解。索引独立于匿名压缩行，不改变旧版容量协议。"""
        planner, members = fc.events["component"]
        inputs = {h: fc.as_of if h == fc.host else fc.hosts[h].get("t") or 0
                  for h in sorted(set(members).union(fc.views))}
        index = []
        if self.shv and self.shv.get("priv"):
            index = [[info[q["key"]], [r["name"] for r in q["jobs"]]] for q in _priv_lanes(qs)]
            self.shv["priv_key"] = _PV.digest(index)
        peers = {h: _PV.pack_peer(fc.views[h], rows) for h, rows in getattr(self, "peer_out", {}).items()}
        # 求解后才知道哪些车道引用原机版本。暂缺版本也记录，首次发布时立即重算。
        refs = []
        if planner == fc.host:
            for h in inputs:
                if h == fc.host:
                    continue
                if not self.blin[0]:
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
        meta = _PV.metadata(fc.host, planner, inputs, fc.as_of, fc.hosts[fc.host]["epoch"], reason)
        return dict(plan_meta=meta, plan_index=index, plan_peers=peers,
                    plan_key=_FrozenDict(fc.key, plan_refs=tuple(refs)))
