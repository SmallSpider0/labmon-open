"""推演：联合落机与预约选举。"""
from collections import Counter
from .. import wake as _W
from ... import common as _C, crash as _CR, pure as _P, queue as _Q, sched as _S
from ..base import (
    RESERVE_REUSE, STICKY_FAR_S, STICKY_NEAR_S, _add_cap, _apply_sim_gates, _dyn_wpar_allowed, _near_place, _sticky_release,
)
from .peer import _PoolState


def _close_end(end, old, slack):
    return end == old or (end is not None and old is not None and old <= end + slack)


class _Placement(_PoolState):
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
            key = (L["_priv_pi"], x["_orig_i"])
            if L["hosts"] != [self.priv_host]:
                key = (L["hosts"][0],) + key
        else:
            key = (x["project"], x["name"])
        pref = _near_place(self.prev_place.get(key), x, self.now, t, exact=self.exact)
        if pref:
            h = L["hosts"][0] if L.get("_priv") else pref[0]
            if h in s["hosts"]:
                return h, pref[1], pref[2]
        return None

    def _host_policy(self, h):
        return self.by_host[h].pol

    def _prefer_place(self, x, t, got, pref, can_wait, *, joint=False):
        """以本轮首次可行为基准，同档原机只容许小幅耗时差。只在无竞争时短等。"""
        h, _, _, cs, end = got
        target, indices, limit = pref
        dest = self.H[target]

        def rank(host):
            return _P.host_fit_rank(len(self.H[host].S["cards"]), x["ngpu"], pol=self._host_policy(host),
                                    project=x["project"], joint=joint)
        if (self.has_repairs or x.get("wpar_lim") is not None
                or rank(target) != rank(h)
                or (h == target and tuple(c["i"] for c in cs) == indices)):
            return got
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

    def _policy_hosts(self, x, scope):
        # 只缓存本遍、该行在各机的静态准入。试跑占座和移池仍由每次选窗重判。
        memo = x.get("_limits")
        if memo is None:
            return [h for h in scope if not _P.job_block(self.H[h].S["pol"], x)]
        for h in scope:
            if h not in memo:
                memo[h] = not _P.job_block(self.H[h].S["pol"], x)
        return [h for h in scope if memo[h]]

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
            scope = self._policy_hosts(x, scope)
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
            got = V.probe(xh, t, end, _spec_done=True, cache=ps_cache, gpu_cpu_dyn=dyn,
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
            if pref and not x.get("hold"):
                return self._prefer_exact(x, t, got, pref, hosts, probe, joint)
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

    def _prefer_exact(self, x, t, got, pref, hosts, probe, joint):
        """只补试同优先级且尚未试过的原机。共用本轮准入与屏障，不等待。"""
        target, indices, _ = pref
        first = got[0]
        if target == first or target not in hosts or hosts.index(target) < hosts.index(first):
            return got

        def priority(h):
            rank = _P.host_fit_rank(len(self.H[h].S["cards"]), x["ngpu"], pol=self._host_policy(h),
                                    project=x["project"], joint=joint)
            return rank[0] if self.exact else rank, self.has_repairs and bool(_CR.match(self.H[h].repairs, x, t))

        if priority(first) != priority(target):
            return got
        # 联合行已经同时赢得这些池的首选。只在同一优先级内打破装箱平局。
        if self.by_host[first] is not self.by_host[target] and not joint:
            return got
        old = probe(target)
        if not old:
            return got
        end, old_end = got[-1], old[-1]
        if not self.exact:
            same = tuple(c["i"] for c in old[3]) == indices
            return old if same and _close_end(end, old_end, STICKY_NEAR_S) else got
        return old if end is None or _close_end(end, old_end, STICKY_FAR_S) else got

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
                rt = V.reservation(xh, t, self.now + self.horizon, self.ps_cache, rk if RESERVE_REUSE else None)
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
        # 即使本轮已有屏障，也要登记前瞻结果。后续回填会沿用此次选举的预约点。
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
