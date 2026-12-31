"""推演：真实请求、预约与清单采样。"""
from collections import Counter
from typing import Optional, TYPE_CHECKING
from .. import common as _C, crash as _CR, measure as _M, plan_view as _PV, pure as _P, queue as _Q, sched as _S
from ..plan_view import backlog_group
from ..pure import _fin, _rel_t1
from .base import _check_budget, uwin_stale_card_cap
from .engine import simulate
from .passes import _Passes
from .pool import comp_fc
from .rate import _dep_time, _ps_cr_of
from .room import consumer_list, joint_host_pool, shared_list_rows
from .snapshot import _room_count


class _Collect(_Passes):
    if TYPE_CHECKING:
        durs: dict
        gone: set
        peer_ends: dict
        qlists: dict

    excl_hold: dict
    ends: dict
    plan: dict
    plan_key: Optional[dict]
    forecast_diag: Optional[dict]
    _shared_paths: Optional[dict] = None

    # ---- 推演 ----
    def job_spec(self, n, h, est, dur, durk=None, cut=None, v_tail=None, c_ref=1.0):
        return _P.job_spec(self.info, n, h, est, dur, durk, cut, v_tail, c_ref)

    def as_job(self, r, now=None):
        """补全过的请求（prep）→ place 认的任务：job_spec 加 key、project 与能用的卡（清单登记的 --gpus）。"""
        cr, d_j = r.get("c_ref"), None
        if cr is None and not _C.is_hold(r["name"]) and r.get("ngpu", 0) > 0:
            if r.get("kind", "queue") == "queue":
                lk = (r.get("q") or {}).get("key") or r.get("key")
                d_j = (getattr(self, "durs", None) or {}).get(lk, {}).get(r["name"])
            else:
                d_j = _S.duration(getattr(self, "hist", ()), r, self.model(), 1, require_eta=True, resets=getattr(self, "hist_resets", None))
            cr = _S.dur_c_ref(d_j)
        return dict(self.job_spec(r["name"], r, r["est"], r["dur"], cut=r.get("cut"), c_ref=cr if cr is not None else 1.0), key=r["key"], project=r["project"],
                    **({"cut_base": d_j["cut_base"]} if d_j and "cut_base" in d_j else {}),
                    **({"shared": r["q"]["shared"]} if (r.get("q") or {}).get("shared") else {}),
                    **(_S.quota_fields(r.get("q")) or ({"lane": _C.lane_key(r)} if _CR.match(self.excl_hold, r, _C.time.time() if now is None else now) else {})), allowed=r["q"]["gpus"] if r["kind"] == "queue" else None)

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
            if q.get("per_host") and _P.PER_HOST_CAP not in (st.get("caps") or ()):
                continue
            if q.get("joint") and h in self.gone:
                continue
            s = consumer_list(st, q, h, self._shared_paths)
            if s is not None:
                out[h] = dict(s, take=False, next=None) if (st.get("disk_gate") or {}).get("on") else s
        if not q.get("_proxy"):
            out[self.host] = (getattr(self, "shq", None) or {}).get(q["key"]) or {}
        return out

    def host_pref_enabled(self, q, pol, now, peers=None):
        """按同代登记核对全体有效消费者。临时忙碌不会缩小混跑降级范围。"""
        if not q.get("joint"):
            return False
        for h in self.shared_peers(q) if peers is None else peers:
            if h == self.host:
                if not _P.host_pref_ready(pol, _C.CAPS):
                    return False
            else:
                st = self.peer_st[h]
                if now - st.get("t", 0) <= _C.STATUS_STALE_S and not _P.host_pref_ready(st.get("share"), st.get("caps")):
                    return False
        return True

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
                if yj.get("t1") is None and not yj.get("per_host"):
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
                        cr_sl = _ps_cr_of(lambda kk: _S.duration(self.hist, jraw, mod, kk, require_eta=True, resets=getattr(self, "hist_resets", None)), None, mod, {})
                        if cr_sl is not None:
                            yj["_ps_cr"] = cr_sl
            sjobs.append(yj)
        return dict(base, jobs=sjobs, clock_full=set(getattr(self, "ufull", None) or ()), **({"renew_resume": resume} if resume else {}))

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

    def _fc_since(self, now, scope, joint):
        """只从成功写出的上次心跳延续健康期，维护、断联和撤销资格都重置。"""
        last, since = getattr(self, "_fc_heartbeat", (0, {}))
        if any(map(_C.maintenance_override, self.ovr)):
            return {}
        if now - last > _C.STATUS_STALE_S:
            since = {}
        groups = {backlog_group(pid, p) for pid, ps in scope.items() for p in ((ps or ()) if pid == _P.DOMAIN else [None])}
        groups.update(backlog_group(_P.DOMAIN, p, rid) for rid, p in joint.items())
        return {k: since.get(k, now) for k in groups}

    def _comp_fc_info(self, queues, pol, now=None):
        grp = {backlog_group(q["shared"], q["project"], q.get("joint")): (q["shared"], q["project"] if q["shared"] == _P.DOMAIN else None)
               for q in queues if q.get("shared") and not q.get("drain") and not q.get("joint")}
        sp = self.shared_pools(pol)
        if not grp and not sp and not any(q.get("joint") for q in queues):
            return {}, {}, []
        return comp_fc(self._fc_states(queues, self.shared_scope(pol), sp, now), grp)

    def _fc_states(self, queues, scope, sp, now):
        """本机和同伴使用同一份心跳字段，跳过两次读取间刚过期的同伴。"""
        now = _C.time.time() if now is None else now
        me = {"t": now, "info": self.info, "overrides": self.ovr,
              "joint_scope": {q["key"]: q["project"] for q in queues if q.get("joint") and not q.get("drain")},
              "shared_pools": sp, "shared_scope": scope, "caps": list(_C.CAPS),
              "shared_lists": list((getattr(self, "shq", None) or {}).values())}
        me["fc_since"] = self._fc_since(now, scope, me["joint_scope"])
        sts = {h: st for h, st in self.peer_st.items() if h not in self.gone and now - st.get("t", now) <= _C.STATUS_STALE_S}
        sts[self.host] = me
        return sts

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
                              root=sl["root"], jobs=sl["jobs"], par=sl["par"], per_host=sl.get("per_host"), gpus=None,
                              generation=at[0], _hosts=data["_hosts"], _proxy=True, _forward=data,
                              ctl=data.get("ctl"), empty=sl.get("empty"))
        return latest

    def _proxy_status(self, pid, q):
        rows = ((st["t"], sl) for st in self.peer_st.values()
                if _P.consumes(st, pid, q["project"]) and _C.SHARED_CAP in (st.get("caps") or ())
                for sl in shared_list_rows(st, q, self._shared_paths) if not sl.get("drain"))
        _, sl = max(rows, default=(0, None), key=lambda row: row[0])
        return sl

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
                sl = self._proxy_status(pid, q)
                if sl:
                    own_k.add(q["key"])
                    out.append(dict(q, _proxy=True, ctl=sl.get("ctl"), empty=sl.get("empty")))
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

    def _claim_job(self, q, c, pst, index):
        """同伴每轮只建一次索引。计划可能复用旧版，须与本次在跑行对得上。"""
        host = c[3]
        if host not in index:
            running = {}
            for j in pst.get("running") or ():
                if not isinstance(j, dict) or j.get("kind", "queue") != "queue":
                    continue
                path = _P.list_key(j.get("root"), j["queue"]) if j.get("queue") else None
                running[j.get("project"), j.get("name"), j.get("attempt"), j.get("joint"), path] = j
            index[host] = running
        running = index[host]
        attempt = c[4] if len(c) > 4 else None
        key = (q["project"], c[0], attempt, q["key"] if q.get("joint") else None)
        path = _P.list_key(q["root"], q["jobs"]) if q.get("jobs") else None
        job = running.get(key + (path,)) or running.get(key + (None,))
        if not job:
            return None, None
        # stop 是清单的停止方式，正常运行时也会发布。
        if job.get("killing") or job.get("stop_reason"):
            return job, None
        if not pst.get("plan"):
            return job, (self.peer_ends.get(host) or {}).get(key[:2])
        if (host, "plan") not in index:
            index[host, "plan"] = {_PV.row_key(ln, j): j for ln in _PV._lanes(pst)
                                   for j in ln.get("jobs") or () if j.get("run")}
        plan = index[host, "plan"].get((q["project"], path, c[0]))
        if not plan or not _PV.same_run(plan, job.get("t0")) or not _fin(plan.get("t1")):
            return job, None
        if plan.get("partial_end"):
            job = dict(job, partial_end=True)
        return job, _dep_time(plan)

    @staticmethod
    def _claim_cards(pj, peer_info):
        if pj.get("vrel") or (pj.get("use") or {}).get("sus_on"):
            return 0.0
        if _fin(pj.get("cards")):
            return pj["cards"]
        # 旧同伴缺估值时由车道默认卡数预记。
        ng = len(pj.get("gpus") or ())
        vr = (pj.get("est") or {}).get("vram")
        if vr is None:
            vr = pj.get("vram")
        if _fin(vr) or pj.get("excl") or not ng:
            return _P.host_cards(peer_info, ng, vr if _fin(vr) else 0.0, pj.get("excl"), _P.job_util(pj))
        return None

    @staticmethod
    def _claim_estimates(pr_rm):
        """同伴的统计释放时刻按原始行号解码一次，只供资源释放使用。"""
        pr_et = pr_rm.get("est_t1")
        pr_proj = pr_rm.get("proj")
        pr_et = pr_et if isinstance(pr_et, dict) else {}
        pr_proj = pr_proj if isinstance(pr_proj, dict) else {}
        pr_nrun = _room_count(pr_rm, "nrun")
        estimates = {}
        for jidx, rj in _P.decode_room_jobs(pr_rm.get("jobs") if pr_et else None, pr_nrun):
            end = pr_et.get(str(jidx))
            if rj["t1"] is None and end is not None and _fin(end):
                estimates.setdefault(rj["name"], []).append((pr_proj.get(str(jidx)), rj["t0"], float(end)))
        return estimates

    def _claim_end(self, q, c, pst, pj, now, pol, estimates):
        pr_rm = pst.get("shared_room") or {}
        if c[3] not in estimates:
            estimates[c[3]] = self._claim_estimates(pr_rm)
        pj_t0 = pj.get("t0") if _fin(pj.get("t0")) else None
        cand_et = [end for project, start, end in estimates[c[3]].get(c[0], ())
                   if project in (None, q["project"]) and (pj_t0 is None or start is None or abs(start - pj_t0) <= 2.0)]
        if len(cand_et) == 1:
            return cand_et[0]
        pm = pr_rm.get("model") or _P.gpu_model(pst.get("info") or {})
        return _S.fallback_run_end(pj, now, self.hist, host=c[3], model=pm, pol=pol,
                                   resets=getattr(self, "hist_resets", None))

    def _forecast_ext_claims(self, q, cl, now, pol, matches=None, estimates=None):
        """汇总其他主机的活跃认领，只用本次运行的预计结束。"""
        ext, ext_hosts, index = [], [], {}
        if estimates is None:
            estimates = {}
        for c in cl:
            host = c[3]
            if host == self.host and not (q.get("joint") or q.get("per_host")):
                continue
            pst = self.peer_st.get(host)
            if matches is None:
                pj, end = self._claim_job(q, c, pst or {}, index)
            else:
                pj, end = matches.get((q["key"], c[0]), (None, None))
            cards = None
            estimated = False
            if pst is not None and pj is not None:
                if _C.is_hold(c[0]):
                    cards = 0.0
                else:
                    cards = self._claim_cards(pj, pst.get("info") or {})
                    if end is None and not q.get("per_host") and not pj.get("partial_end"):
                        end = self._claim_end(q, c, pst, pj, now, pol, estimates)
                        estimated = end is not None
            row = (q["project"], c[0], end)
            ext.append(row + (cards, True) if estimated else row if cards is None else row + (cards,))
            ext_hosts.append(host)
        return ext, ext_hosts

    def _pending_rows(self, q, cur, claims, now):
        if q.get("_forward"):
            return set(), q["_forward"]["rows"]
        proxy = q.get("_proxy")
        rows = _Q.list_jobs(q) if proxy else self.qlists[q["key"]][1]
        if proxy and not q.get("_jobs_ok"):
            return None, []
        rows = _CR.order(self.excl_hold, q, rows, now)
        marks, pending = _Q.rows_left(q["state"], rows, list(cur) + [c[0] for c in claims], skip_verify=True)
        if proxy:
            pending = [(n, _Q.row_hints(n, cmd)) for n, cmd in pending]
        return marks, pending

    def _forecast_collect_queues(self, queues, wait, now, pol, held, ctx, g_whole_reg):
        """组装推演队列，复用本轮标记排除已收尾或待核验的认领。"""
        fchs, proxy_qs = ctx["fchs"], ctx["proxy_qs"]
        shut, throttled = ctx["shut"], ctx["throttled"]
        gpar_empty_lanes, lvl, g_whole = ctx["gpar_empty_lanes"], ctx["lvl"], ctx["g_whole"]
        qs, info, guest_stuck_lanes, reg_lanes = [], {}, {}, set()
        syncing, estimates = set(ctx["syncing"]), {}
        heads, row_since_by, lanes = {}, {}, {}
        for r in sorted(wait, key=lambda r: -r["since"]):
            lk = _C.lane_key(r)
            heads[lk] = r
            if not r.get("held") and not r.get("dep"):
                row_since_by.setdefault(lk, {})[r["name"]] = r["since"]
        for j in self.running.values():
            lanes.setdefault(_C.lane_key(j), []).append(j["name"])
        runs, live = ctx["runs"], self.live_cpu()
        shq, shl, full = {}, {}, {}
        for q in list(queues) + proxy_qs:
            k, is_prx = q["key"], bool(q.get("_proxy"))
            fck = is_prx or (bool(q.get("shared")) and not q.get("drain") and fchs.get(backlog_group(q["shared"], q["project"], q.get("joint"))) == self.host)
            if not is_prx and ((k in held and not fck) or (k not in lanes and k not in heads and not q.get("shared")) or k not in self.qlists):
                continue
            cur = set() if is_prx else set(lanes.get(k, ()))
            frozen = (q.get("_forward") or {}).get("bindings") or ctx.get("bindings", {}).get(k, {})
            cl = [c for c in ctx["claims"].get(k, ()) if c[0] not in cur]
            marks, pend = self._pending_rows(q, cur, cl, now)
            if marks is None:
                continue
            if "paused" in marks or q.get("drain"):
                pend = []
            ext, ext_hosts = None, None
            if q.get("shared") and not q.get("drain"):
                for c in cl:
                    if _Q.marked(marks, c[0]):
                        syncing.discard((q["project"], c[0]))
                ext, ext_hosts = self._forecast_ext_claims(q, cl, now, pol, ctx["matches"], estimates)
                fch = fchs.get(backlog_group(q["shared"], q["project"], q.get("joint")))
                shq[k] = {"next": None, "take": False, "fc": fch == self.host, "fch": fch, "pool": q["shared"], "project": q["project"],
                          "pk": _P.path_key(_P.list_path(q["root"], q["jobs"])), **({"_proxy": True} if is_prx else {})}
                if q.get("joint") and not is_prx and fch and fch not in q["_hosts"]:
                    # 不转发命令、环境和文件依赖。认领包含本机行，代理据此扣全局窗口。
                    shq[k]["forward"] = dict(_hosts=q["_hosts"], generation=q["generation"], ctl=q.get("ctl"),
                                             claims=ctx["claims"][k], bindings=frozen,
                                             rows=[(n, dict(h, needs=[]))
                                                   for n, h in pend])
                if q.get("joint") and not pend and cl and "paused" not in marks:
                    # 当前只有别机认领的行时，take 为假；仍可验证重排后的接手资格。
                    shq[k]["idle_claim"] = not (is_prx or ctx["disk_gate"] or ctx["gate"] or g_whole)
                if not (cur or pend):
                    continue
            host_gated = ctx["disk_gate"] or ctx["gate"]
            take = (not is_prx) and (k not in held) and (not host_gated)
            hit = (not is_prx) and (bool(cur) or k not in heads) and pend and self.override_hit(dict(pend[0][1], q=q, key=k, kind="queue", name=pend[0][0], project=q["project"]), lasting=True, now=now, pol=pol)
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
                        info[k] = {"par": q.get("par") or 1, "per_host": q.get("per_host"), "root": q["root"], "queue": q["jobs"], "project": q["project"], "kind": "queue"}
                        continue
            vt_memo = {}
            def _vtail_for(n, h):
                if _C.is_hold(n) or h["ngpu"] != 1 or h.get("excl"):
                    return None
                rk = (q["project"], h["tag"], _C.base_name(n))
                if rk not in vt_memo:
                    vt_memo[rk] = self._vtail_info({"project": q["project"], "tag": h["tag"], "name": n})[1]
                return vt_memo[rk]
            metrics = ctx.get("metrics")
            if metrics is not None and pend and (fck or k not in shq):
                metrics["input_jobs"] = metrics.get("input_jobs", 0) + len(pend)
                metrics["input_lanes"] = metrics.get("input_lanes", 0) + 1
            jobs = []
            for n, h in pend:
                _check_budget()
                x_r = {"key": k, "name": n, "project": q["project"], "gang": None if _C.is_hold(n) else h["gang"]}
                dk_r = self.dur_k(dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"]), runs=runs)
                if is_prx:
                    evidence = None if _C.is_hold(n) else dk_r(1)
                    dur_r, cut_r, cr_r = (evidence["min"], evidence["cut"], _S.dur_c_ref(evidence)) if evidence else (None, None, 1.0)
                else:
                    dur_r, cut_r = self.req_dur(x_r, now=now), self.req_dur(x_r, cut=True, now=now)
                    evidence = self.durs.get(k, {}).get(n)
                    cr_r = 1.0 if _C.is_hold(n) else _S.dur_c_ref(evidence)
                est_r = self.qest.get(k, {}).get(n) or _S.estimate(self.hist, dict(h, name=n, project=q["project"]), live=live, resets=getattr(self, "hist_resets", None))
                minutes = (evidence or {}).get("admit_min")
                if is_prx:
                    ix = _S.hist_index(self.hist, getattr(self, "hist_resets", None), dur=True)
                    h = dict(h)
                    minutes = _P.admit_minutes(ix.admit, dict(h, project=q["project"], name=n), evidence=h)
                hints = dict(h, q=q, admit_min=max(minutes or 0, h.get("admit_min") or 0, h.get("est_min") or 0) or None)
                job = self.job_spec(n, hints, est_r, dur_r, dk_r, cut_r, v_tail=_vtail_for(n, h), c_ref=cr_r)
                if not q.get("shared") and _P.job_policy(pol, q).get("max_job_min") and not job.get("known_short"):
                    job["canary_pool"] = True
                missing = ctx["missing_files"].get((k, n))
                if missing:
                    if q.get("shared"):
                        job["miss_hosts"] = missing
                    else:
                        job["miss"] = "缺依赖文件"
                jobs.append(job)
            par, wpar, allowed, gpar, gpar_until, gpar_empty, par_lvl = q.get("par") or 1, None, q["gpus"], None, None, False, 0
            if par > 1 and not is_prx:
                if cur and shut and throttled:
                    wpar = max(1, len(cur))
                    gpar_until = now + _C.GPAR_TRANSIENT_S
                    gpar_empty = k in gpar_empty_lanes
                elif lvl.get(k, 0) > 0:
                    par_lvl = lvl[k]
            qe = {"key": k, "kind": "queue", "project": q["project"], "allowed": allowed, "par": par, "per_host": q.get("per_host"), "gpar": gpar,
                  "shared": q.get("shared"),
                  **({"wpar": wpar} if wpar is not None else {}),
                  **({"gpar_until": gpar_until} if gpar_until is not None else {}),
                  **({"gpar_empty": True} if gpar_empty else {}),
                  **({"par_lvl": par_lvl} if par_lvl else {}),
                  **({"row_since": row_since_by[k]} if k in row_since_by else {}),
                  "since": heads[k]["since"] if k in heads else now, "jobs": jobs}
            info[k] = {"par": par, "per_host": q.get("per_host"), "root": q["root"], "queue": q["jobs"], "project": q["project"], "kind": "queue",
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
                qe.update(binding, ctl=q.get("ctl"), wait_pools=owners, host_pools=q["_hosts"], **frozen)
            if q.get("per_host") and cl:
                qe["claimed"] = dict(Counter(ext_hosts or ()))
            if k in shq:
                shq[k]["per_host"] = q.get("per_host")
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
        return qs, shl, shq, full, info, guest_stuck_lanes, reg_lanes, syncing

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
