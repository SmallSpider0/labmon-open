"""推演：分量选主与联合事件时钟。"""
from collections import Counter
from .. import frontier as _F
from ... import common as _C, plan_view as _PV, pure as _P, queue as _Q, runtime as _RT
from ...pure import _rel_t1
from ..base import _check_budget, _instant_spec, _limits, _soft_expired, spec_key
from ..windows import _stuck_reason
from .bulk import _Bulk
from .dispatch import _Dispatch
from ..base import FLUID_ENABLED  # noqa: F401
from .peer import _PoolLedger, _apply_priv_out, _pack_priv, _unpack_priv  # noqa: F401


# 半小时起按十分钟发布，一小时后按半小时发布。升级留半档，降级最多补算 200 毫秒。
_SHORT_STEP = 10 * 60
_LONG_STEP = 30 * 60
_GRACE_S = .2


def _stop_prefix(marks, first, following):
    raw = marks["advanced_s"] = marks["horizon_covered_s"]
    old = marks.get("prev_horizon", 0)
    if raw < old <= raw + _SHORT_STEP and old >= _LONG_STEP:
        # 下一个事件尚未发生，开区间内没有遗漏。补算也不能跳过硬截止。
        if following > old:
            raw = old
        elif not _soft_expired(_GRACE_S):
            return False
    step = _LONG_STEP if raw >= 2 * _LONG_STEP else _SHORT_STEP
    edge = raw // step * step
    if edge > old >= _LONG_STEP and raw - edge < step / 2:
        edge = max(old, edge - step)
    if raw >= _LONG_STEP:
        marks["horizon_covered_s"] = max(first, edge)
    elif "near_limit" in marks:
        marks["horizon_covered_s"] = max(first, raw // 300 * 300)
    return True


def _prefix_done(marks, first, following):
    budget = _limits.get()
    target = budget.near_s if budget else 0
    if target and following > target:
        marks["horizon_covered_s"] = max(target, marks["horizon_covered_s"])
        return True
    return _soft_expired() and _stop_prefix(marks, first, following)


class _BacklogRunner(_Dispatch, _Bulk):
    """分量共用一个事件堆、物理机容量与清单窗口。公平份额按执行池分别推进。"""

    def _prepare(self, t, push):
        _check_budget()
        self._tick_advance(t, push)
        for s in self.st if not self.init_done or self.resume else ():
            scopes = s["scopes"] = {}
            for h in s["hosts"]:
                scopes.setdefault(self.by_host[h], []).append(h)

    def _tick(self, t, push):
        self._prepare(t, push)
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
        if marks.get("tail_only"):
            self._prepare(t, push)
            self.following = t
            self.partial = marks["partial"] = True
            return False
        # 小队列等首次共享放行。大积压用完近景配额时，全忙也可在完整事件后交接。
        if (t > self.now and self.fluid_from is None and (self.out or ("near_limit" in marks and _soft_expired()))
                and _prefix_done(marks, self.out[0]["t0"] - self.now if self.out else 0, t - self.now)):
            self.following = t
            self.partial = marks["partial"] = True
            return False
        _check_budget()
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
        result = self._build_result()
        if self.partial and self.marks is not None and "tail" in self.marks:
            self.marks["tail"](self)
        return result


def backlog_sched(now, lists, views, ends=None, dead=(), horizon=None, on_dep=None,
                  pol=None, focus=None, use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None, reasons=None, init_holds=None, live_out=None, use_priv=True, priv_out=None, priv_host=None, prev_place=None, peer_out=None, host_pool=None, pools=None, syncing=(), marks=None):
    """算力池共享清单与私有队列统一堆多机推演（详述见 docs/scheduler.md）。"""
    return _BacklogRunner(now, lists, views, ends=ends, dead=dead, horizon=horizon, on_dep=on_dep, pol=pol, focus=focus,
                          use=use, cuse=cuse, peer_runs=peer_runs, peer_wait=peer_wait, dead_deps=dead_deps,
                          live_ram=live_ram, reasons=reasons, init_holds=init_holds,
                          live_out=live_out, use_priv=use_priv, priv_out=priv_out, priv_host=priv_host, prev_place=prev_place, peer_out=peer_out, host_pool=host_pool, pools=pools, syncing=syncing, marks=marks).run()


def _next_key(q, room, trials, instant, r):
    # 资源相同的行也可能在等不同试跑名额、依赖或修复预约。
    if instant and _P.job_block(room.S["pol"], r, q["project"], q):
        return None
    trial = _RT.canary_key(r, trials, r.get("known_short"))
    identity = r["name"] if room.waiters or room.repairs else trial
    return spec_key(_instant_spec(r) if instant and (r.get("dur") or 0) > 0 else r), identity


def _next_specs(q, host, room, trials, pool, now):
    """同一规格只试一次。首行可放时不展开后续行。"""
    jobs, moves = q["jobs"], q.get("moves")
    instant = not trials and room.instant(now)
    seen = set()
    for r in jobs if moves or trials or room.waiters or room.repairs else _F.representatives(jobs):
        _check_budget()
        if moves and _RT.move_block(pool, moves.get(r["name"])):
            continue
        if r["hold"] or r.get("gang") or host in (r.get("miss_hosts") or ()):
            continue
        key = _next_key(q, room, trials, instant, r)
        if key and key not in seen:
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
        for i, row in enumerate(specs or _next_specs(q, host, room, trials, pool, now)):
            _check_budget()
            if i == len(specs):
                specs.append(row)
            if blocked and blocked(row, reserve=False):
                continue
            x = runner._cand_job(state, row, t)
            if not room.cap_wait(x, t) and runner._fit(state, x, t, i):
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
