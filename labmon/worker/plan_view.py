"""worker 与看板共用的计划协议。先定整份计划，再按物理机投影，不做调度。"""
from . import common as C
from . import pure as P
from . import runtime as RT


def digest(value):
    return P.sync_content_hash(value)[:24]


def metadata(host, planner, inputs, now, previous, reason=None) -> dict:
    """时间戳给轮次定下界，同一时刻重新求解也要递增。"""
    epoch = max(int(now * 1000000), previous + 1)
    component = digest(sorted(inputs))
    return dict(component_id=component, planner_host=planner, planner_epoch=epoch,
                plan_version=digest([component, planner, host, epoch, inputs]),
                input_versions=inputs, computed_at=now, horizon_end=now + C.FORECAST_S,
                complete=not reason, stale_reason=reason)


def status_meta(worker):
    diag = worker.forecast_diag or {}
    budget = diag.get("aborted") or diag.get("reason") == "backoff"
    meta = getattr(worker, "plan_meta", None)
    if not meta:
        return metadata(worker.host, None, {worker.host: 0}, 0, getattr(worker, "_prev_plan_epoch", 0),
                        "budget" if budget else "unavailable")
    if budget:
        return dict(meta, complete=False, stale_reason="budget")
    if diag.get("reason") in ("hit", "soft_throttled") and not meta.get("stale_reason"):
        return dict(meta, stale_reason=diag["reason"])
    return meta


def pack_peer(view, result, covered=None):
    """按私有车道序号、原行号回传联合堆结果。零时长的折叠段仍只记一次。"""
    rows, blocked, uncertain = [], {}, []
    for key, job in result.items():
        if key[0] == "stuck":
            blocked[str(key[1])] = job
            continue
        pi, oi = key[1:3] if key[0] == "z" else key
        row = [pi, oi, round(job["t0"]), job["t1"] and round(job["t1"]), job["gpus"]]
        fields = P.run_fields(job)
        mode = "none" if job.get("share_gpu") else job.get("excl")
        if key[0] == "z" or mode or fields:
            row.extend([key[3] if key[0] == "z" else 1, mode])
            if fields:
                row.append(fields)
        # 先按未取整的结束时刻判断，避免跨界不足半秒的行被当成已完成。
        if covered is not None and job["t1"] is not None and job["t1"] > covered:
            uncertain.append(len(rows))
        rows.append(row)
    return dict(key=view["priv_key"], rows=rows, blocked=blocked, **({"partial_ends": uncertain} if uncertain else {}))


def _matches(st, peer):
    fixed = peer.get("fixed") or peer.get("gang")
    return ((not fixed or fixed == (st.get("plan_meta") or {}).get("plan_version"))
            and (not peer.get("key") or peer["key"] == (st.get("shared_room") or {}).get("priv_key")))


def _private(st, peer, skew):
    """原行号仅对同一批有序任务有效。顺序不符时整机略去，不借本地推演补洞。"""
    if not peer:
        return None
    if not _matches(st, peer):
        return None
    if peer.get("fixed"):
        return [ln for ln in _lanes(st) if not ln.get("shared")]
    index = st.get("plan_index") or []
    if peer.get("key") and (not index or peer["key"] != digest(index)):
        return None
    lanes = [dict(info, jobs=[], stuck=peer["blocked"].get(str(i)), stuck_dep=None)
             for i, (info, _) in enumerate(index)] if peer.get("key") else []
    uncertain = set(peer.get("partial_ends") or ())
    for i, (pi, oi, start, end, cards, *span) in enumerate(peer.get("rows", ())):
        if not 0 <= pi < len(index) or not 0 <= oi < len(index[pi][1]):
            return None
        for name in index[pi][1][oi:oi + (span[0] if span else 1)]:
            # 只有联合堆解出的行用发布机时钟。看板投影时就换算，原机运行和成组预订不经此处。
            job = dict(name=name, t0=start - skew, t1=end - skew if end else end, gpus=cards,
                       clock_source="planner")
            if i in uncertain:
                job["partial_end"] = True
            if len(span) > 2 and isinstance(span[2], dict):
                job.update(P.run_fields(span[2], skew))
            if span and span[1]:
                job["excl"] = span[1]
            lanes[pi]["jobs"].append(job)
    if peer.get("gang"):
        lanes.extend(ln for ln in _lanes(st) if not ln.get("shared")
                     and any(j.get("gang") for j in ln.get("jobs") or ()))
    return lanes


def _lanes(st):
    plan = st.get("plan")
    return (plan.get("lanes") or ()) if isinstance(plan, dict) else ()


def backlog_group(sid, project, joint=None):
    """联合登记一份一组，普通域按项目、池按池名。"""
    if joint:
        return "joint/" + (joint["id"] if isinstance(joint, dict) else joint)
    return "%s/%s" % (sid, project) if sid == P.DOMAIN else sid


def topology(sts, grp=None, published=False):
    """选主和读计划共用消费关系。读侧还认旧 worker 及跨池代理已经发布的车道。"""
    all_grp, edges = dict(grp or {}), {g: set() for g in (grp or ())}
    def _add(pid, proj, h, rid=None):
        if P.is_source(pid) and (pid != P.DOMAIN or proj):
            g = backlog_group(pid, proj, rid)
            all_grp.setdefault(g, (pid, proj, rid) if rid else (pid, proj if pid == P.DOMAIN else None))
            edges.setdefault(g, set()).add(h)
    for h, st in (sts or {}).items():
        if not isinstance(st, dict) or (not published and C.SHARED_CAP not in (st.get("caps") or ())):
            continue
        if published:
            for lane in _lanes(st):
                if isinstance(lane, dict) and lane.get("shared"):
                    _add(lane["shared"], lane.get("project"), h, lane.get("joint"))
        for rid, project in (st.get("joint_scope") or {}).items():
            if P.consumes(st, P.DOMAIN, project, joint={"id": rid}):
                _add(P.DOMAIN, project, h, rid)
        sc = st.get("shared_scope")
        if isinstance(sc, dict):
            for pid, ps in sc.items():
                if pid == P.DOMAIN:
                    for pr in (ps or ()):
                        _add(pid, pr, h)
                elif P.consumes(st, pid):
                    _add(pid, None, h)
        for x in st.get("shared_lists") or ():
            if isinstance(x, dict) and not x.get("drain") and not x.get("joint"):
                _add(x.get("pool"), x.get("project"), h)
        for pid in st.get("shared_pools") or ():
            if pid != P.DOMAIN and P.consumes(st, pid):
                _add(pid, None, h)
    return all_grp, edges


def _components(states, homes):
    edges = {}
    for h, st in states.items():
        home = homes.get(h) or ""
        edges[("host", h)] = {h}
        meta = st.get("plan_meta") or {}
        if meta.get("component_id"):
            edge = edges.setdefault(("component", home, meta["component_id"]), set())
            edge.add(h)
            edge.update(k for k in meta.get("input_versions") or () if k in states and (homes.get(k) or "") == home)
    for group, hosts in topology(states, published=True)[1].items():
        for h in hosts:
            edges.setdefault(("source", homes.get(h) or "", group), set()).add(h)
    return P.shared_components(edges)


def same_resources(st, before):
    """影响排期的策略和登记身份必须同时没变。"""
    fields = ("job_policy", "shared_scope", "joint_scope", "shared_pools", "job_limit_sources")
    if P.limit_view(st) != P.limit_view(before) or any(st.get(k) != before.get(k) for k in fields):
        return False

    def resources(state):
        cards = {(g["i"], g.get("uuid")) for g in (state.get("info") or {}).get("gpus") or ()}
        keys = ("pool", "project", "root", "jobs", "joint", "generation", "per_host")
        lists = {tuple(q.get(k) for k in keys) for q in state.get("shared_lists") or ()
                 if not q.get("drain") and not q.get("empty")}
        return cards, lists
    return resources(st) == resources(before)


def _policy_matches(meta, members):
    """逐台核对策略。无策略允许双方都缺版本，读取出错则一律拒绝。"""
    expected = meta.get("job_limits") or {}
    return all(not st.get("job_limit_error") and expected.get(h) == st.get("job_limit_revision")
               for h, st in members.items())


def _candidate(h, st, members, now, offline):
    plan = st.get("plan") or {}
    meta = st.get("plan_meta") or {}
    versioned = bool(meta.get("plan_version"))
    claims = any(x.get("fc") and not x.get("drain") for x in st.get("shared_lists") or ()) or any(
        ln.get("fc") for ln in _lanes(st))
    shared = any(ln.get("shared") and (ln.get("stuck") or any(not j.get("run") for j in ln.get("jobs") or ()))
                 for ln in _lanes(st))
    if not versioned:
        # 旧状态全部退出快照后可删。无时间的旧副本用计划内容区分。
        at = P._num(plan.get("t")) or P._num(st.get("t")) or 0
        meta = metadata(h, h, {k: P._num(v.get("t")) or 0 for k, v in members.items()}, at, 0)
        meta.update(plan_version=digest([h, plan]), stale_reason="legacy", complete="over" not in plan)
    at = P._num(meta.get("computed_at")) or 0
    inputs = meta.get("input_versions") or {}
    peers = st.get("plan_peers") or {}
    if not _policy_matches(meta, members):
        meta = dict(meta, complete=False, stale_reason="job_policy")
    elif (any(k not in members or k in offline or (versioned and P._fin(t) and at - t > C.STATUS_STALE_S)
              for k, t in inputs.items()) or
          any(k not in members or k in offline or not _matches(members[k], row) for k, row in peers.items())):
        meta = dict(meta, complete=False, stale_reason="peer_stale")
    valid = meta.get("stale_reason") not in ("peer_stale", "job_policy")
    fresh = valid and (not at or now - at <= 2 * C.FORECAST_EVERY)
    if P._fin(meta.get("horizon_end")) and meta["horizon_end"] < now:
        fresh = False
    authority = meta.get("planner_host") == h if versioned else claims
    waiting = not versioned and any(P._fin(w.get("start")) for w in st.get("waiting") or ())
    # 新近景与全量版本按同一发布轮次选主，旧预算回退仍降级。
    published = bool(meta.get("complete")) or meta.get("stale_reason") == "partial"
    rank = (authority, fresh, published, versioned, shared and not versioned, waiting,
            P._num(meta.get("planner_epoch")) or 0, at, h)
    # 首轮超时的占位版本没有计算时间，视界从零起算，保留真实中止原因。
    if not fresh and valid and not (not at and meta.get("stale_reason") == "budget"):
        meta = dict(meta, stale_reason="stale")
    elif fresh and not authority and (versioned or len(members) > 1):
        meta = dict(meta, complete=False, stale_reason="no_fc")
    return rank, meta


def row_key(ln, job):
    root, queue = ln.get("root"), ln.get("queue")
    path = P.list_key(root, queue) if root and queue else ln.get("joint") or ln.get("shared") or ""
    return ln.get("project"), path, job.get("name")


def joint_versions(states):
    """每份登记取最新代。完整待办比滞后的预测优先，空清单可撤掉上一版最后一行。"""
    versions, latest, pending = {}, {}, {}
    for st in states:
        for sl in st.get("shared_lists") or ():
            rid = sl.get("joint")
            if rid:
                gen = sl.get("generation") or 0
                versions[rid] = max(gen, versions.get(rid, 0))
                at = (gen, st.get("t") or 0)
                if sl.get("empty") and at > latest.get(rid, (-1, 0)):
                    latest[rid], pending[rid] = at, set()
        for lane in st.get("todo") or ():
            rid = lane.get("joint")
            if rid and "requirements" in lane:
                at = (lane.get("generation") or 0, st.get("t") or 0)
                if at >= latest.get(rid, (-1, 0)):
                    latest[rid], pending[rid] = at, set(lane["jobs"])
    return versions, {rid: ns for rid, ns in pending.items() if latest[rid][0] >= versions.get(rid, 0)}


def current_row(lane, name, versions):
    rid = lane.get("joint")
    if not rid:
        return True
    gens, pending = versions
    return (lane.get("generation") or 0) >= gens.get(rid, 0) and (rid not in pending or name in pending[rid])


def unavailable_rows(st):
    """认领、冻结与待核验仍占用逻辑行，不能再次排期。"""
    for lane in st.get("todo") or ():
        for field in ("frozen", "verify", "claimed"):
            for n in lane.get(field) or ():
                yield row_key(lane, {"name": n})


def _matched_run(job, current, key, st):
    if key not in current:
        return None if isinstance(st.get("running"), list) else job
    actual = current[key]
    if same_run(job, actual.get("t0"), actual):
        # 相同的运行模式保留原行。补写缺省值会让投影误判整版车道已经变化。
        if mode(job) == mode(actual) and bool(job.get("share_gpu")) == bool(actual.get("share_gpu")):
            return job
        return dict(job, excl=mode(actual), share_gpu=actual.get("share_gpu"))


def strip_aggregate(view, meta, original=None):
    """换代、冲突或落选时，摘要与它的完整性声明一起撤下。"""
    if original and meta.get("stale_reason") == "partial" and view["plan"]["lanes"] == original.get("lanes"):
        return
    if view["plan"].pop("aggregate", None) is not None:
        precision = dict(meta.get("precision") or {}, far_complete=False)
        view["plan_meta"] = dict(meta, aggregate_complete=False, precision=precision)


def _project_member(st, leader, own, meta, live, versions, private=None):
    plan = leader.get("plan") or {}
    lanes = []
    if own:
        lanes.extend(_lanes(st))
    else:
        lanes.extend(private or ())
        queues = {row_key(ln, {}): i for i, ln in enumerate(lanes) if ln.get("queue")}
        for ln in _lanes(st):
            jobs = [j for j in ln.get("jobs") or () if j.get("run")]
            if not jobs:
                continue
            # 原机在跑行仍展示，近景发布者没有确认其原机结束估计。
            if "horizon_covered_s" in meta:
                jobs = [dict(j, partial_end=True) for j in jobs]
            i = queues.get(row_key(ln, {})) if not ln.get("shared") else None
            if i is None:
                lanes.append(dict({k: ln[k] for k in ("project", "root", "queue", "kind", "shared", "joint", "generation") if k in ln}, jobs=jobs))
            elif lanes[i] is not ln:
                lanes[i] = dict(lanes[i], jobs=jobs + lanes[i]["jobs"])
    if live or versions[0] or isinstance(st.get("running"), list):
        seen = set()
        current = {row_key(j, j): j for j in st.get("running") or ()}
        for i, ln in enumerate(lanes):
            jobs = []
            for j in ln.get("jobs") or ():
                if j.get("run"):
                    key = row_key(ln, j)
                    j = _matched_run(j, current, key, st)
                    if not j:
                        continue
                else:
                    key = row_key(ln, j)
                    if not current_row(ln, key[-1], versions):
                        continue
                    if key in (live if ln.get("shared") else current):
                        continue
                    if ln.get("shared") and key[1]:
                        if key in seen:
                            continue
                        seen.add(key)
                jobs.append(j)
            lanes[i] = dict(ln, jobs=jobs)
    out = dict(st, plan=dict(plan, lanes=lanes), plan_meta=meta)
    strip_aggregate(out, meta, plan if own else None)
    if st.get("waiting") and not (own and not lanes and not st.get("plan_meta")):
        starts = {row_key(ln, j): j.get("t0")
                  for ln in lanes for j in ln.get("jobs") or () if not j.get("run")}
        out["waiting"] = [dict(w, start=starts.get(row_key(w, w)))
                          for w in st["waiting"]]
    return out


def estimate_marks(job: dict) -> dict:
    """只传估时来源标记，不把推演内部信息带进时间线。"""
    if job.get("est_overrun") is True:
        return {"est_kind": "overrun"}
    if job.get("est_end") is True or P._fin(job.get("est_t1")):
        return {"est_kind": "rough"}
    return {}


def run_end(j: dict, planned: dict, t0: float, now: float, *, conflict=False):
    """统计释放只用于时间线。没有推演记录时按实时任务的估时顺序回退。"""
    minimum = max(now, t0 + 60)
    # 沿用旧计划时同名任务可能已经重跑。
    if not same_run(planned, t0, j):
        planned = {}
    pt1 = P._rel_t1(planned)
    prog = j.get("prog") or {}
    # 项目页已把滚动外推写回 worker 时，计划终点仍在未来。
    over = prog.get("overrun_min")
    marks = {"est_kind": "overrun"} if over is not None and P._fin(over) and over > 0 else estimate_marks(planned)
    if pt1 is not None and P._fin(pt1) and pt1 > t0:
        if pt1 < now:
            return minimum, marks or {"est_kind": "overrun"}
        return pt1, marks
    return _live_estimate(j, prog, marks, minimum, now, t0, conflict)


def _live_estimate(j, prog, marks, minimum, now, t0, conflict):
    dur = j.get("dur") if j.get("dur") is not None else j.get("est_min")
    for end in (prog.get("eta_ts"), j.get("eta"), j.get("t1"), t0 + dur * 60 if dur is not None and P._fin(dur) else None):
        if end is not None and P._fin(end) and end > t0:
            return (end, marks or estimate_marks(j)) if end >= now else (minimum, {"est_kind": "overrun"})
    # 仅冲突检查覆盖采样这一秒，时间线止于当前时刻或最短展示终点。
    return (max(minimum, now + 1) if conflict else minimum), {"est_kind": "rough"}


def mode(job):
    cards = job.get("gpus") or job.get("g") or ()
    count = job.get("gpu_n", job.get("ngpu")) or len(cards)
    return P.effective_excl(count, job.get("excl"), job.get("share_gpu"))


def same_run(planned, t0, actual=None):
    """推演起点按秒取整。只在核对同名运行时允许舍入差，区间相交仍精确判断。"""
    if actual and any(actual.get(k) != v for k, v in P.run_identity(planned).items()):
        return False
    start = planned.get("t0")
    return not (P._fin(start) and P._fin(t0) and abs(start - t0) > 1)


def _conflict(projected, skews):
    """返回首个独占冲突的来源。run 有缓存运行行，live 只有实时占用。"""
    intervals = []
    def add(job, target, idx, skew, source, planned=None):
        start, end = job.get("t0"), P._rel_t1(job)
        if source != "plan" and P._fin(start):
            end = run_end(job, planned or {}, start, st.get("t") or start, conflict=True)[0]
        if not P._fin(start) or not P._fin(end) or end <= start or job.get("hold") or P.is_hold(job.get("name")):
            return
        cards = [i if type(i) is int else idx[i] for i in job.get("gpus") or () if type(i) is int or i in idx]
        intervals.append((start - skew, end - skew, target, cards, source, mode(job)))

    for h, st in projected.items():
        idx = {g["uuid"]: g["i"] for g in (st.get("info") or {}).get("gpus") or () if "uuid" in g and "i" in g}
        live = {row_key(j, j): j for j in st.get("running") or ()}
        for ln in _lanes(st):
            for job in ln.get("jobs") or ():
                if job.get("run"):
                    key = row_key(ln, job)
                    actual = live.get(key)
                    if not actual:
                        add(job, h, idx, skews.get(h, 0), "run", job)
                    elif same_run(job, actual.get("t0"), actual):
                        add(live.pop(key), h, idx, skews.get(h, 0), "run", job)
                else:
                    add(job, job.get("host") or h, idx, P.plan_skew(job, skews.get(h, 0)), "plan")
        for job in live.values():
            add(job, h, idx, skews.get(h, 0), "live")
    return interval_conflict(intervals)


def interval_conflict(intervals, *, cross_only=False):
    """短窗回填只比较运行与计划，分开记录两侧占用，避免同侧重叠误报。"""
    if not any(x[-1] for x in intervals):
        return None
    occupied, exclusive = {}, {}
    for start, end, h, cards, source, mode in sorted(intervals, key=lambda x: x[0]):
        side = cross_only and source == "plan"
        for i in [None] + cards:
            slot = h, i, side
            locked = mode == "host" if i is None else mode in ("gpu", "host")
            prev = (occupied if locked else exclusive).get((h, i, not side) if cross_only else slot)
            if prev and prev[0] > start:
                if "plan" not in (source, prev[1]):
                    return "run-run"
                return (prev[1] if source == "plan" else source) + "-plan"
            if slot not in occupied or occupied[slot][0] < end:
                occupied[slot] = end, source
            if locked and (slot not in exclusive or exclusive[slot][0] < end):
                exclusive[slot] = end, source
    return None


def carry_identity(lane, job):
    return [job.get(k, lane.get(k)) for k in ("joint", "generation", "attempt", "attempt_id")]


def _host_pool(host):
    return host.get("pool_id") or (host["status"].get("share") or {}).get("pool")


def active_trials(group):
    active = {}
    for host in group.values():
        for job in host["status"].get("running") or ():
            pool = job.get("pool") or _host_pool(host)
            key = row_key(job, job)[:2]
            active.setdefault((key, pool), set()).add(P.base_name(job["name"]))
    return active


def _carry_policy(host, key, pending, row, active):
    h, st = host["id"], host["status"]
    lane = pending.get("todo") or pending["lane"]
    pool = _host_pool(host)
    name = key[-1]
    move = pending.get("migration") or (lane.get("migrations") or {}).get(name)
    if RT.move_block(pool, move):
        return False
    for target, w in pending["waiting"]:
        if RT.move_block(pool, w.get("migration")) or (target == h and P.policy_wait(w)):
            return False
    return _carry_limit(st, lane, pending, key, active, pool, row)


def _carry_limit(st, lane, pending, key, active, pool, row):
    name = key[-1]
    minutes = (lane.get("admission") or {}).get(name)
    lower = pending.get("admit_overrun_min")
    job = dict(name=name, project=key[1], admit_min=max(minutes or 0, lower or 0) or None)
    rule = st.get("job_policy") or st
    if job["admit_min"] and P.job_block(rule, job, key[1], lane):
        return False
    limit = P.run_limits(rule, job, lane)["pool_max_job_min"]
    if limit:
        busy = active.get((key[1:3], pool), ())
        known = (lane.get("known_short") or {}).get(name)
        if RT.canary_block(RT.canary_key(job, limit, known), busy):
            return False
    return _carry_timeout(lane, name, row)


def _carry_timeout(lane, name, row):
    timeout = (lane.get("timeouts") or {}).get(name) or lane.get("timeout_min")
    if timeout and abs((row.get("timeout_at") or 0) - row["t0"] - 60 * timeout) > 1:
        return False
    return not any(k in row for k in ("timeout_at", "timeout_kind", "truncated", "timeout_risk")) or (
        P._fin(row.get("timeout_at")) and all(k in row for k in ("timeout_risk", "truncated", "natural_t1")))


def carry_allowed(host, key, pending, row, identity, active, now):
    lane = pending.get("todo") or pending["lane"]
    current = carry_identity(lane, lane)
    if identity != current and (identity or any(current)):
        return False
    shared = _host_pool(host) if lane.get("joint") else P.pause_scope(lane)
    if P.override_hit(host["status"].get("overrides") or (), key[1], now,
                      kinds=("pause", "target_pause", "drain"), shared=shared):
        return False
    return _carry_policy(host, key, pending, row, active)


def carry_conflict(h, prior, keys, rows, live_keys, plans):
    """新增占卡仍须避让。既有运行也须复核独占，不能沿用另一代的释放时间。"""
    runs = dict(zip(keys.get("run", ()), (r for r in prior if r["st"] == "run")))
    live = iter(live_keys.get("run", ()))
    intervals = []
    for r in rows:
        if r["st"] != "run":
            continue
        before = runs.get(next(live, None))
        same = (before and before["t0"] == r["t0"] and before["g"] == r["g"]
                and before["t1"] >= r["t1"] and mode(before) == mode(r))
        lock = mode(r) or (None if same else "gpu")
        intervals.append((r["t0"], r["t1"], h, r["g"], "run", lock))
    if intervals and plans:
        intervals.extend((r["t0"], r["t1"], h, r["g"], "plan", mode(r)) for r in plans)
        return interval_conflict(intervals, cross_only=True)


def _project_component(members, winner, meta, offline, skews):
    leader = members[winner]
    peers = leader.get("plan_peers") or {}
    private = {h: _private(members[h], rows, skews.get(winner, 0))
               for h, rows in peers.items() if h in members and h not in offline}
    if any(private.get(h) is None for h in peers):
        meta = dict(meta, complete=False, stale_reason="peer_stale")
    # 独立请求只参与本机运行比对，不能占用其他主机的同名清单行。
    live = set()
    versions = joint_versions(members.values())
    for st in members.values():
        for j in st.get("running") or ():
            key = row_key(j, j)
            if key[1]:
                live.add(key)
        live.update(key for key in unavailable_rows(st) if key[1])
    if _policy_matches(meta, members):
        projected = {h: _project_member(st, leader, h == winner, meta, live, versions, private.get(h))
                     for h, st in members.items()}
        if not (len(members) > 1 or leader.get("plan_meta") or leader.get("running")) or not _conflict(projected, skews):
            return projected
        reason = "conflict"
    else:
        reason = "job_policy"
    # 整版拒绝，保留真实占用和待办，不从落选版本找替代行。
    meta = dict(meta, complete=False, stale_reason=reason)
    return {h: _project_member(st, leader, False, meta, live, versions) for h, st in members.items()}


def project(states, homes=None, offline=(), skews=None, *, superseded=()):
    """一次选择一个发布者。只投影同源未来行，各机真实运行行保留在原机。"""
    result, offsets = {}, skews or {}
    for _, hosts in _components(states, homes or {}):
        members = {h: states[h] for h in hosts}
        now = max((P._num(st.get("t")) or 0) - offsets.get(h, 0) for h, st in members.items())
        candidates = [h for h, st in members.items() if isinstance(st.get("plan"), dict)]
        if not candidates:
            result.update(members)
            continue
        online = [h for h in candidates if h not in offline]
        ranked = {h: _candidate(h, members[h], members, now + offsets.get(h, 0), offline) for h in online or candidates}
        winner = max(ranked, key=lambda h: (h not in superseded, ranked[h][0]))
        meta = ranked[winner][1]
        result.update(_project_component(members, winner, meta, offline, skews or {}))
    return result


def shared_rows(states):
    """按版本和共享清单索引落点。todo 的归属主机只决定依赖拓扑，不决定预测来源。"""
    out = {}
    for h, st in states.items():
        version = (st.get("plan_meta") or {}).get("plan_version")
        for ln in _lanes(st):
            if not ln.get("shared") or not ln.get("root") or not ln.get("queue"):
                continue
            key = (version, ln["shared"], P.path_key(P.list_path(ln["root"], ln["queue"])))
            rows = out.setdefault(key, {})
            for job in ln.get("jobs") or ():
                k = ln.get("project"), job["name"]
                if job.get("run") or k not in rows:
                    # 仅供依赖中转。跨界结束估计留给时间线。
                    rows[k] = h, dict(job, t1=None) if job.get("partial_end") else job
    return out


def lane_rows(shared, st, ln):
    if not (ln.get("shared") and ln.get("root") and ln.get("queue")):
        return {}
    version = (st.get("plan_meta") or {}).get("plan_version")
    return shared.get((version, ln["shared"], P.path_key(P.list_path(ln["root"], ln["queue"]))), {})
