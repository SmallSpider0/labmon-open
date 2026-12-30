"""推演：输入采集、不可变快照、缓存签名与漂移诊断。"""
from collections import Counter
from copy import copy
from dataclasses import InitVar, dataclass, field as dc_field
from typing import AbstractSet, Any, Callable, Collection, Optional, Sequence
import json
import math
import time as _time
from . import common as _C
from . import forecast_frontier as _F
from . import crash as _CR
from . import keepalive as _K
from . import pure as _P
from .plan_view import backlog_group
from . import queue as _Q
from . import deps as _DP
from . import sched as _S
from .forecast_base import (
    CPU_PLAN_STEP, ETA_PLAN_STEP_S, HIST_SHARE_PLAN_STEP_H, RAM_PLAN_STEP_GB, RUN_TOT_PLAN_STEP_M, SCRATCH_PLAN_STEP_GB,
    VRAM_PLAN_STEP_MB, _call_durk, _check_budget, _deadband_item, _future_jobs, _plan_sample, _prev_place,
)
from .forecast_room import (
    _RoomHost, _UNSET, _build_ext_reg, _idle_mask, peer_room, room_key,
)
from .forecast_pool import (
    SPEC_ID, spec_key,
)


FORECAST_SOFT_MIN_S = 60         # 连续估计变化距上次发布至少等一分钟


def _needs_scratch(fc, pending):
    """本机请求、在跑与展开的清单共用规格。同伴另有在跑旁表和压缩的私有待办。"""
    if any((j.get("scratch") or 0) > 0 for rows in (fc.reqs, fc.hosts[fc.host]["jobs"], pending) for j in rows):
        return True
    peers = {h for k, _, planner, _ in fc.shared if planner == fc.host for h in fc.speers[k] if h != fc.host}
    for h in peers:
        view = fc.hosts[h].get("shared_room") or {}
        if any(n > 0 for n in (view.get("scratch") or {}).values()):
            return True
        if any(len(r) > 10 and isinstance(r[10], dict) and r[10].get("sc", 0) > 0
               for lane in view.get("priv") or () if isinstance(lane, dict) for r in lane.get("j") or () if isinstance(r, (list, tuple))):
            return True
    return False


def _capacity_key(base, prev, anchors, scratch):
    return (_plan_sample(prev, anchors, "scratch", base.get("scratch_room") if scratch else None, SCRATCH_PLAN_STEP_GB),
            _plan_sample(prev, anchors, "mem", base["room"], RAM_PLAN_STEP_GB),
            _plan_sample(prev, anchors, "cpu", base["cpu_room"], CPU_PLAN_STEP),
            tuple((c["uuid"], _plan_sample(prev, anchors, ("free", c["uuid"]), c["free"], VRAM_PLAN_STEP_MB))
                  for c in base["cards"]))


def _deadband_map(prev, items, step, fresh=False, omit_zero=False):
    """对排序后的 (key, val) 序列统一套 _deadband_item，返回 (缓存键元组, 新锚点字典)。"""
    out, nxt = [], {}
    for k, val in items:
        tok, anch = _deadband_item(prev, k, val, step, fresh=fresh, omit_zero=omit_zero)
        nxt[k] = anch
        if not (omit_zero and tok == 0):
            out.append((k, tok))
    return tuple(out), nxt


def _eta_plan_key(running, eta, eta_prog, eta_verified, eta_t, now, prev, fresh=False):
    """提取仅与本机非占位在跑任务相关的 ETA 签名（替代 eta.json mtime，#1595）。"""
    out, nxt = [], {}
    for k, j in sorted(running.items()):
        if _C.is_hold(j["name"]):
            continue
        ek = "%s|%s" % (j.get("project"), j["name"])
        e = eta.get(ek)
        if not e or eta_t < j["t0"]:
            continue
        in_prog = ek in eta_prog
        in_ver = ek in eta_verified
        is_fut = bool(e > now)
        if is_fut or in_prog:
            ak = (k, in_prog, in_ver, is_fut)
            tok, anch = _deadband_item(prev, ak, e, ETA_PLAN_STEP_S, fresh=fresh)
            nxt[ak] = anch
        else:
            tok = None
        out.append((k, in_prog, in_ver, is_fut, tok))
    return tuple(out), nxt


def _durs_plan_key(durs_key, prev, fresh=False):
    """保留 durs_key 全部结构与依赖版本，仅对 durs_key[4]（run_tot 分钟数）套 5 分钟死区（#1595）。"""
    if not durs_key or len(durs_key) < 5:
        return durs_key, {}
    out_grps, nxt = [], {}
    for grp, entries in durs_key[4]:
        out_ent = []
        for entry in entries:
            if len(entry) >= 2 and isinstance(entry[1], (int, float)) and not isinstance(entry[1], bool):
                ak = (grp, entry[0], entry[2] if len(entry) >= 3 else None)
                tok, anch = _deadband_item(prev, ak, entry[1], RUN_TOT_PLAN_STEP_M, fresh=fresh)
                nxt[ak] = anch
                out_ent.append((entry[0], tok) + tuple(entry[2:]))
            else:
                out_ent.append(entry)
        out_grps.append((grp, tuple(out_ent)))
    return durs_key[:4] + (tuple(out_grps),) + durs_key[5:], nxt


def _hist_share_plan_key(sig, prev, fresh=False):
    """对 DecayAcc 累计卡·时签名套 0.1 卡·时死区（过滤短任务微抖动，保留实质用量与 late 刷新，#1595）。"""
    if sig is None:
        return (), {}
    raw_items, late_h = sig
    p = prev or {}
    raw_key, raw_prev = _deadband_map(None if prev is None else p.get("raw"), raw_items, HIST_SHARE_PLAN_STEP_H, fresh=fresh, omit_zero=True)
    late_key, late_prev = _deadband_map(None if prev is None else p.get("late"), (("late", late_h),), HIST_SHARE_PLAN_STEP_H, fresh=fresh, omit_zero=True)
    return (raw_key, late_key), {"raw": raw_prev, "late": late_prev}


def _shared_changes(old, new):
    """共享清单按队列、同伴对齐。同一台的容量签名只比较一次，不透出动态字段名。"""
    before = {row[0]: row[1:] for row in old}
    seen = set()
    if tuple(before) != tuple(row[0] for row in new):
        yield "shared.queues"
    for key, fc, proxy, claims, peers in new:
        if key not in before:
            continue
        old_fc, old_proxy, old_claims, prev = before[key]
        if old_fc != fc:
            yield "shared.fc"
        if old_proxy != proxy:
            yield "shared.proxy"
        if old_claims != claims:
            yield "shared.claims"
        hosts = {row[0]: row[1:] for row in prev}
        if tuple(hosts) != tuple(row[0] for row in peers):
            yield "shared.peers"
        for h, take, room in peers:
            if h not in hosts:
                continue
            old_take, old_room = hosts[h]
            if old_take != take:
                yield "peer_take"
            if h in seen or old_room == room:
                continue
            seen.add(h)
            left, right = json.loads(old_room or "{}"), json.loads(room or "{}")
            for field in ("mem", "cpu", "mem_hi", "cards", "jobs", "run_clocks", "job_util", "live_cards", "priv", "plan_runs", "ram_hint"):
                if left.pop(field, _UNSET) != right.pop(field, _UNSET):
                    yield "peer_room." + field
            if left != right or not old_room or not room:
                yield "peer_room"


def _pool_reservations(local, local_holds, states, peers):
    """初始预约和缓存键共用同一组规范任务标识。"""
    for host in [local] + [h for h in peers if h != local]:
        holds = local_holds if host == local else states[host].get("pool_holds")
        for item in holds or ():
            if isinstance(item, (list, tuple)) and len(item) == 2:
                yield host, (str(item[0]), str(item[1]))


def _room_events(raw):
    """只在同伴摘要变化时比较离散事件，保留任务身份、卡归属、门控和依赖。"""
    if not raw:
        return None
    # room_key 已去掉连续计时。保留限额、触线和越过死区的自然结束时间。
    v = json.loads(raw)
    for field in ("job_util", "live_cards", "plan_runs", "reclaim", "ps_d0", "ps_cr", "ps_k", "ram_hint", "est_t1", "cu"):
        v.pop(field, None)
    if v.get("mem"):
        v["mem"][0] = None
    v["scratch_room"] = v.get("scratch_room") is not None
    v["cpu"] = v.get("cpu") is not None
    for card in v["cards"]:
        card[2] = None
    v["jobs"] = [(i, {k: val for k, val in zip(_P.ROOM_JOB, row) if k not in ("t0", "t1", "vram", "ram", "cpu")})
                 for i, row in v["jobs"]]
    for lane in v.get("priv", ()):
        lane[2] = lane[6] = None
        for job in lane[-1]:
            job[2:5] = [None] * 3
            job[7:9] = [None] * 2
            job[10] = {k: val for k, val in (job[10] or {}).items() if k in ("g", "d", "da", "nm", "am", "sc", "se")}
    if v.get("ext_reg"):
        v["ext_reg"] = v["ext_reg"][4:]
    return v


def _share_members(rows):
    return Counter((r[0],) + tuple(r[2:]) for r in rows)


def _shared_events(rows):
    rooms = {}
    lanes = []
    for k, fc, proxy, claims, peers in rows:
        for h, _, raw in peers:
            if h not in rooms:
                rooms[h] = _room_events(raw)
        lanes.append((k, fc, proxy, [claim[:-1] for claim in claims], [(h, take) for h, take, _ in peers]))
    return lanes, rooms


def _hard_part(name, value):
    """默认按硬事件处理。混合分量只取离散部分，提示不进键。"""
    if name in ("live_ram", "hist_share", "ext_profile", "capacity"):
        return None
    if name == "wait":
        return [r[:3] + r[5:] for r in value]
    if name == "running":
        return [r[:2] + r[3:] for r in value]
    if name == "unacct":
        return [r[:1] + r[2:] for r in value]
    if name == "eta":
        return [r[:-1] for r in value]
    if name == "peer_ends":
        return value[0], [k for k, _ in value[1]]
    if name == "durs" and value and len(value) >= 5:
        return value[:3], [(g, [r[0] for r in rows]) for g, rows in value[4]]
    if name == "peer_share":
        return _share_members(value)
    if name == "pool_ledgers" and value:
        return value[0], {pid: (row[0], _share_members(row[1]), row[-1]) for pid, row in value[1].items()}
    if name == "backlog_share" and value:
        return value[0], _share_members(value[1]), value[-1]
    if name == "shared":
        return _shared_events(value)
    return value


def _pending_specs(fc):
    """沿用已展开的待排清单，按资源规格去重。命中路径不重读清单、不保留估时闭包。"""
    if not fc.queues:
        return (fc.anchors or {}).get("pending", ())
    qs, shl = fc.queues[:2]
    specs = {}
    for lane in list(qs) + list(shl.values()):
        if lane["kind"] != "queue":
            continue
        for job in _F.representatives(lane["jobs"]):
            _check_budget()
            x = dict(job, key=lane["key"], project=lane["project"], allowed=lane["allowed"], shared=lane.get("shared"))
            if lane.get("per_host"):
                x.update(per_host=lane["per_host"], lane=lane["key"])
            for field in SPEC_ID[1:]:
                x.pop(field, None)
            specs.setdefault(spec_key(x), x)
    return list(specs.values())


def _fit_key(fc, specs):
    """只比较能否放下。每次探测独占预约副本，绝不写回真实留卡表。"""
    base, speers, now = fc.hosts[fc.host], fc.speers, fc.as_of

    def fits(x, snap):
        probe = _S.probe_snapshot(snap, brief=True)
        cards, _, _ = _S.evaluate_candidate(x, probe, now)
        # 成组成员放得下时只记最早可放时刻，仍需等其余成员。
        return cards is not None or bool(probe["gfirst"])

    result, hosts = [], {}
    for x in specs:
        _check_budget()
        result.append(fits(x, base))
        for h in sorted(speers.get(x["key"], {})):
            if h == fc.host:
                continue
            if h not in hosts:
                view = fc.hosts[h].get("shared_room")
                if not view:
                    continue
                room = _RoomHost(view, drop_book=True)
                hosts[h] = room.at(now)
            result.append(fits(x, hosts[h]))
    return tuple(result)


def _plan_changes(old, new):
    """只解释已发生的键差异，不参与命中判定。"""
    changed = []
    for name, value in new.items():
        prev = old[name]
        if prev == value:
            continue
        parts = []
        if name == "shared":
            parts = list(dict.fromkeys(_shared_changes(prev, value)))
        elif name == "wait" and [r[:2] for r in prev] == [r[:2] for r in value]:
            parts = ["wait." + field for i, field in enumerate(("held", "dur", "est", "dep", "spec"), 2)
                     if any(a[i] != b[i] for a, b in zip(prev, value))]
        elif name == "peer_share":
            # 签名按卡数优先排序，换卡可使同项目各行换序。
            if _share_members(prev) == _share_members(value):
                parts = ["peer_share.cards"]
        changed.extend(parts or [name])
    return changed


def _plan_drift(old, new, host):
    """按项目和任务匹配未来行，分叉取新版中最早的开始时间，同秒按车道遍历顺序。"""
    stats = dict(jobs=0, common_jobs=0, moved_host=0, moved_gpu=0, time_only=0)
    divergence = None
    prev = dict(_future_jobs(old))
    first = math.inf
    for i, (key, job) in enumerate(_future_jobs(new)):
        stats["jobs"] += 1
        prior = prev.get(key)
        if prior is None:
            continue
        stats["common_jobs"] += 1
        if prior.get("host", host) != job.get("host", host):
            kind = "moved_host"
        elif set(prior["gpus"]) != set(job["gpus"]):
            kind = "moved_gpu"
        elif (prior["t0"], prior["t1"]) != (job["t0"], job["t1"]):
            kind = "time_only"
        else:
            continue
        stats[kind] += 1
        if job["t0"] < first:
            first = job["t0"]
            divergence = {"index": i, "kind": kind}
    return dict(stats, first_diverge=divergence)


_COUNTERS = ("input_jobs", "input_lanes", "dep_edges", "pass_completed", "ticks", "fit_calls",
             "ready_calls", "launched", "max_candidates", "horizon_covered_s",
             "place_calls", "wake_skips", "wake_hits", "stale_events", "audit_fallbacks")


def _input_counts(lanes, marks):
    qs, shl, shared = lanes[:3]
    active = [q for q in list(qs) + [v for k, v in shl.items() if shared[k]["fc"]] if q["jobs"]]
    waits = {(_Q.run_key(q, x["name"]), x["name"]): _DP.dep_keys(x, q["project"]) for q in active
             for x in (_F.dependency_rows(q["jobs"]) if _F.FORECAST_FRONTIER else q["jobs"])}
    marks.update(input_lanes=len(active), input_jobs=sum(len(q["jobs"]) for q in active),
                 dep_edges=sum(map(len, waits.values())))
    return waits


class _ForecastBackoff(Exception):
    """相同输入仍在硬超时退避期。"""


def _forecast_diag(old, key, plan, now, marks, aborted, result, host, versions, jobs):
    age = now - plan["t"] if plan["t"] else None
    periodic = marks.get("periodic", False)
    # 命中直接返回，定时重算即使值相等也会换成新键。
    if marks.get("backoff"):
        reason = "backoff"
    elif old is None:
        reason = "cold"
    elif marks.get("soft"):
        reason = "soft_throttled"
    elif periodic:
        reason = "periodic"
    else:
        reason = "hit" if old is key else "changed"
    if reason in ("hit", "soft_throttled", "backoff") or aborted:
        # 沿用已发布版本，命中路径不遍历排期。
        n = jobs
        stats = dict(jobs=n, common_jobs=n, moved_host=0, moved_gpu=0, time_only=0, first_diverge=None)
    else:
        stats = _plan_drift(plan, result["plan"], host)
    diag = dict(stats, reason=reason, periodic=periodic, prev_age_s=None if age is None else round(age, 3),
                changed=[] if old is None or old is key else _plan_changes(old, key),
                peer_version=max(versions, default=None),
                peer_age_max_s=round(max(0, now - min(versions)), 3) if versions else None,
                aborted=aborted, passes=marks["passes"])
    diag.update((name, marks.get(name, 0)) for name in _COUNTERS)
    diag.update(pass_started=marks["passes"], partial=bool(result and marks.get("partial")),
                abort_phase=marks.get("phase", "input") if aborted else None)
    end = marks["end"]
    for phase, following in (("main", "eta_hi"), ("eta_hi", "par_hints"), ("par_hints", "done")):
        diag[phase + "_ms"] = round(1000 * (marks.get(following, end) - marks.get(phase, end)), 3)
    main = marks.get("main", end)
    sample = marks.get("sample", main)
    diag["collect_ms"] = round(1000 * (sample - marks["start"]), 3)
    diag["key_ms"] = round(1000 * (main - sample), 3)
    diag["expand_ms"] = round(1000 * (marks.get("solve", end) - main), 3) if "main" in marks else 0
    diag["next_ms"] = round(1000 * marks.get("next_s", 0), 3)
    diag["publish_ms"] = round(1000 * (end - marks.get("done", end)), 3)
    diag["elapsed_ms"] = round(1000 * (end - marks["start"]), 3)
    return diag


def _share_signatures(worker):
    return worker.hacc.sig(), worker.hcacc.sig()


def _source_policy(worker, pid, members, pol, hosts) -> dict:
    rep = next((h for h in sorted(members) if h in hosts), members[0] if members else None)
    st = worker.peer_st.get(rep, {})
    sh = st.get("share") or {}
    policy = dict(pool=pid, pool_hosts=members, hl=(sh.get("half_life_h") or pol["hl"] / 3600) * 3600,
                  cap=(sh.get("wait_cap_min") or pol["cap"] / 60) * 60,
                  own=(st.get("shared_room") or {}).get("owners", pol.get("own", {})),
                  w=sh.get("weight", pol["w"]), pw=sh.get("person_weight") or {},
                  admin_prio=sh.get("admin_prio"), owner_projects=sh.get("owner_projects") or [])
    policy.update(_P.limit_view(st))
    for k in ("fair_scope", "fair_epoch", "fair_exempt_projects", "fair_legacy_projects"):
        if k in sh:
            policy[k] = sh[k]
    return policy


def _missing_scope(worker, pol, local):
    scope = pol.get("fair_scope") or {}
    for pid, members in scope.get("hosts", {}).items():
        for h in members:
            if h == worker.host:
                if local.get("pool") != pid or local.get("fair_scope") != scope:
                    return True
                continue
            sh = (worker.peer_st.get(h) or {}).get("share") or {}
            if h in getattr(worker, "gone", ()) or not _S.same_scope(sh, dict(pol, pool=pid)) or "contended" not in sh:
                return True
    return False


def _component_pools(worker, now, pol, speers):
    """每个互通组只推进一次历史游标。每个执行池独立维护在跑、等待和后续竞争。"""
    local = pol.get("pool")
    hosts: dict = {worker.host: local}
    members = {}
    for h, st in worker.peer_st.items():
        members.setdefault((st.get("share") or {}).get("pool"), []).append(h)
    for h in sorted({h for ps in speers.values() for h in ps} - {worker.host}):
        hosts[h] = (worker.peer_st[h].get("share") or {}).get("pool", local)
    pools, cache, seen = {}, {}, set()
    base_use, base_cuse = {}, {}
    extra = dict(host_pool=hosts, pools=pools)
    for leader in [local] + sorted(set(hosts.values()) - {local}, key=str):
        if leader in seen:
            continue
        policy = pol if leader == local else _source_policy(worker, leader, sorted(members.get(leader, [])), pol, hosts)
        scope = policy.get("fair_scope") or {}
        if scope and (_missing_scope(worker, policy, pol) or seen.intersection(scope["pools"])):
            return dict(extra, missing=True)
        pool = worker
        if leader != local:
            pool = copy(worker)
            saved = getattr(worker, "_pool_acc", {}).get(leader, (None,) * 5 + ({},))
            pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool, pool._fair_finished = saved
            _isolate_share(pool)
            _, base_use, base_cuse = pool.share_parts(now, policy)
            cache[leader] = (pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool, pool._fair_finished)
        for pid in scope.get("pools", [leader]):
            seen.add(pid)
            if pid == local:
                if scope:
                    extra["local_base"] = pool._fair_sources[pid]
                continue
            hs = scope["hosts"][pid] if scope else policy["pool_hosts"]
            source = _source_policy(worker, pid, hs, policy, hosts)
            if scope:
                source["fair_scope"] = scope
            if pid not in hosts.values():
                source["external_contended"] = bool(hs and worker.peer_st[hs[0]]["share"]["contended"])
            runs = pool.peer_runs(source, local=True)
            if not scope:
                runs.extend(r for h in hs if h not in worker.peer_by for raw in (worker.peer_st[h].get("share") or {}).get("run") or ()
                            if (r := _S.fair_run(raw, source)) is not None)
            use, cuse = pool._fair_sources[pid] if scope else (base_use, base_cuse)
            hist = _share_signatures(pool) if pid == leader else (None, None)
            pools[pid] = dict(pol=source, use=use, cuse=_S.usage_cuse(runs, now, source["hl"], cuse),
                              peer_runs=runs, peer_wait=pool.peer_wait_projs(source), hist=hist)
    worker._pool_acc = cache
    return extra if pools else None


def _backlog_share(worker, now, pol, speers) -> Optional[dict]:
    """扩展份额只采一次。在独立副本推进跨池累加器，不切换主池的历史游标。"""
    if isinstance(pol, dict) and (speers or pol.get("fair_scope")):
        component = _component_pools(worker, now, pol, speers)
        if component:
            return component
    if not isinstance(pol, dict) or pol.get("pool_hosts") is None:
        return None
    orig = set(pol["pool_hosts"])
    extra = list(dict.fromkeys(h for ps in speers.values() for h in ps if h != worker.host and h not in orig))
    if not extra:
        return None
    expanded = dict(pol, pool_hosts=sorted(orig.union(extra)))
    pool = copy(worker)
    pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool = getattr(worker, "_bl_hacc", None) or (None,) * 5
    _isolate_share(pool)
    runs, use, cuse = pool.share_parts(now, expanded)
    worker._bl_hacc = (pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts, pool.hacc_pool)
    fallback = [row for h in worker.share_peers(extra, expanded) if h not in worker.peer_by
                for row in ((worker.peer_st[h].get("share") or {}).get("run") or ())]
    return dict(hosts=tuple(sorted(extra)), pol=expanded, runs=runs, fallback=fallback, use=use, cuse=cuse,
                wait=worker.peer_wait_projs(expanded), hist=_share_signatures(pool))


def _missing_files(worker, wait, queues, speers):
    """只带上准入已经检查出的缺文件行，不重扫磁盘，也不传文件名。"""
    missing = {(_C.lane_key(r), r["name"]): [worker.host] for r in wait if r.get("miss")}
    for q in queues:
        for h in speers[q["key"]]:
            if h == worker.host:
                continue
            for r in worker.peer_st[h].get("waiting") or ():
                if (r.get("miss") and r.get("name") and r.get("project") == q["project"]
                        and r.get("root") and r.get("queue") and _P.same_list(q, r["root"], r["queue"])
                        and (not q.get("joint") or (r.get("joint") == q["key"] and r.get("generation") == q["generation"]))):
                    missing.setdefault((q["key"], r["name"]), []).append(h)
    return {k: tuple(sorted(v)) for k, v in missing.items()}


def _claim_samples(worker, queues, claims, speers, now, ends, blocked):
    """用同一份认领核对运行身份、依赖结束和告警宽限。握手不重置计时。"""
    index, matches, syncing, seen = {}, {}, set(), set()
    for q in queues:
        k = q["key"]
        for c in claims[k]:
            name, _, start, host, attempt = c
            if host == worker.host:
                continue
            st = worker.peer_st.get(host) or {}
            job, end = worker._claim_job(q, c, st, index)
            matches[k, name] = job, end
            pair = q["project"], name
            # 显式依赖只带项目和任务名。不同清单同名时，不能据其中一次认领暂缓整条依赖。
            if pair in seen:
                syncing.discard(pair)
                continue
            seen.add(pair)
            if worker.dep_idx.get(pair) in ("done", "failed", "stale") or pair in blocked or pair in worker.dead:
                continue
            # 基础表可能含同名旧预测，单机下游和没有待排行的共享清单也要核对。
            ends[pair] = end
            if job and job.get("partial_end"):
                # 认领仍有效，等下一版覆盖结束时刻，不把下游判为永久阻塞。
                syncing.add(pair)
            if not attempt or not host:
                continue
            stamp = st.get("t")
            if (job is None and host in speers[k] and host not in worker.gone and not q.get("drain")
                    and stamp and start and now - _C.STATUS_STALE_S <= stamp < start <= now
                    and now - start < _C.CLAIM_SYNC_GRACE_S):
                syncing.add(pair)
    return matches, syncing


def _claim_input(q, bindings):
    """复用本轮 current 读取，不为缓存判定重读登记或展开清单。"""
    if q.get("_forward"):
        return q["_forward"]["claims"]
    if not q.get("joint"):
        return _Q.claims(q)
    pools = {}
    rows = _Q.claims(q, pools=pools)
    moves = {n: {"from_pool": rec["row"]["migration"]["from_pool"]}
             for n, rec in q.get("_moves", {}).items() if not rec.get("unsent")}
    if pools or moves:
        bindings[q["key"]] = dict(run_pools=pools, moves=moves)
    return rows


def _forecast_samples(worker, queues, wait, now, pol):
    """采集主机门控、共享清单与份额。每份认领同时用于比较和排除已认领行。"""
    running = worker.running
    fchs, all_grp, comps = worker._comp_fc_info(queues, pol)
    groups, members = next(((gs, hs) for gs, hs in comps if worker.host in hs), ([], [worker.host]))
    planner = fchs.get(groups[0]) if groups else worker.host
    proxy_qs = worker._proxy_shared_queues(queues, fchs, all_grp, pol)
    all_sh_qs = [q for q in queues if q.get("shared")] + proxy_qs
    speers = {q["key"]: worker.shared_peers(q) for q in all_sh_qs}
    cards, shut = worker.local_cards(now)
    th_info = worker.throttle(now)
    throttled = bool(th_info)
    live_info = _P.admission_info(worker.info)
    all_g_fc = [g for g in (live_info.get("gpus") or ()) if isinstance(g, dict) and g.get("backend") != "mps"]
    gpar_empty_lanes = frozenset()
    if shut and throttled and len(all_g_fc) >= 2:
        run_by_lane = {}
        for j in running.values():
            run_by_lane.setdefault(_C.lane_key(j), set()).add(j["name"])
        gpar_empty_lanes = frozenset(
            q["key"] for q in queues
            if (q.get("par") or 1) > 1 and run_by_lane.get(q["key"])
            and _P.cfs_exempt_lane(th_info, q["project"], run_by_lane[q["key"]])
        )
    gpar_empty_cards = frozenset(worker.idle_gpu_cards(min_cards=2)) if gpar_empty_lanes else frozenset()
    gpar_ext_busy = frozenset(worker._ext_busy_uuids()) if gpar_empty_lanes else frozenset()
    lvl = {q["key"]: worker.par_level(q["key"], now) for q in queues if (q.get("par") or 1) > 1}
    g_whole, g_gpus, _ = worker.guest_stuck(now)
    peer_wait = worker.peer_wait_projs(pol)
    contended_now = worker.is_contended(now, pol, [r for r in wait if not r.get("held") and not r.get("dep")])
    peer_runs, hist_use, hist_cuse = worker.share_parts(now, pol)
    extra = _backlog_share(worker, now, pol, speers) if planner == worker.host else None
    missing_scope = bool(extra and extra.get("missing")) or _missing_scope(worker, pol, pol)
    if missing_scope:
        extra = None
    expanded = extra and any(fchs.get(backlog_group(q["shared"], q["project"], q.get("joint"))) == worker.host for q in all_sh_qs)
    stale_cap_cards = worker._forecast_stale_cap_cards(now, shut, throttled)
    ext_prof = worker.ext_reg_profile(now) if hasattr(worker, "ext_reg_profile") else None
    ext_prof_key = (ext_prof["dwell"] // 600, tuple(sorted((k, v // 256) for k, v in (ext_prof.get("v") or {}).items())),
                    tuple(ext_prof.get("b") or ()), round(ext_prof.get("r") or 0), round(ext_prof.get("c") or 0),
                    bool(ext_prof.get("w"))) if ext_prof else None
    ext_gp_u = frozenset(g["uuid"] for g in (getattr(worker, "gp", None) or ()) if isinstance(g, dict) and g.get("uuid") and g.get("owner") == "other")
    ext_leg_u = frozenset(u for ex in (getattr(worker, "ext", None) or {}).values() if isinstance(ex, dict) and not _C.is_hold(ex.get("name")) for u in (ex.get("gpus") or ()))
    ks_cur = worker.ka_stuck()
    ka_stuck_u = frozenset(g["uuid"] for g in (worker.info.get("gpus") or ()) if isinstance(g, dict) and g.get("uuid") and _K.ka_card_stuck(ks_cur, g.get("i")))
    ext_cpu_busy = bool(getattr(worker, "cpu_n", 0) >= 2 and float((worker.other.get("cpu") or 0.0)) > _C.VOID_CPU)
    bindings = {}
    claims = {q["key"]: _claim_input(q, bindings) for q in all_sh_qs}
    shared = tuple((q["key"], q["project"], fchs.get(backlog_group(q["shared"], q["project"], q.get("joint"))),
                    q["_forward"] if q.get("_forward") else
                    (_P.file_sig(q["jobs_path"]), _P.file_sig(q["state"])) if q.get("_proxy") else None)
                   for q in all_sh_qs)
    events = {
        "bindings": bindings,
        "missing_files": _missing_files(worker, wait, all_sh_qs, speers),
        "host_pref": frozenset(q["key"] for q in all_sh_qs if q.get("joint")
                               and worker.host_pref_enabled(q, pol, now, speers[q["key"]])),
        "joint_wait": tuple(sorted((h, w["joint"], w["name"], w["wait_pool"])
                                   for h in members if h != worker.host for w in worker.peer_st[h].get("waiting") or ()
                                   if w.get("joint") and w.get("wait_pool") and w.get("name"))) if planner == worker.host else (),
        "missing_joint": missing_scope or planner == worker.host and any(len(all_grp[g]) == 3 and all_grp[g][2] not in speers for g in groups),
        "component": (planner, tuple(members)),
        "queues": tuple((q["key"], q.get("drain"), q.get("sleeping"), q.get("generation"), q.get("par"), q.get("per_host"), tuple(q.get("gpus") or ()))
                        for q in queues),
        "proxy_limits": tuple((q["key"], q["per_host"]) for q in proxy_qs if q.get("per_host")),
        "todo": json.dumps(worker.todo),
        "ka": frozenset(worker.other["ka"]),
        "unacct": tuple(sorted((u, round((v.get("deduct") or 0.0) / 128), v.get("kind"), bool(v.get("busy"))) for u, v in (worker.other.get("unacct") or {}).items())),
        "allow_shared_gpu": bool(worker.allow_shared_gpu()),
        "shut": bool(shut),
        "throttled": throttled,
        "gpar_empty_lanes": gpar_empty_lanes,
        "gpar_empty_cards": gpar_empty_cards,
        "gpar_ext_busy": gpar_ext_busy,
        "cards": tuple(cards or ()),
        "gpu_state": (bool(live_info.get("gpu_blocked")), tuple((g.get("uuid"), g.get("backend")) for g in all_g_fc)),
        "par_level": tuple(sorted(lvl.items())),
        "guest_whole": bool(g_whole),
        "guest_gpus": frozenset(g_gpus),
        "disk_gate": bool((getattr(worker, "disk_gate", None) or {}).get("on")),
        "gate": bool(getattr(worker, "gate", False)),
        "ext_gpu": ext_gp_u,
        "ext_legacy": ext_leg_u,
        "ka_stuck": ka_stuck_u,
        "ext_cpu": ext_cpu_busy,
        "contended": bool(contended_now),
        "stale_cap_cards": stale_cap_cards,
        "ext_profile": ext_prof_key,
    }
    ctx = {"members": members, "fchs": fchs, "proxy_qs": proxy_qs, "speers": speers, "cards": cards, "shut": shut,
           "throttled": throttled, "gpar_empty_lanes": gpar_empty_lanes, "lvl": lvl,
           "g_whole": g_whole, "g_gpus": g_gpus, "stale_cap_cards": stale_cap_cards, "ext_prof": ext_prof,
           "claims": claims, "shared_queues": all_sh_qs, "disk_gate": events["disk_gate"], "gate": events["gate"]}
    share = dict(runs=peer_runs, use=hist_use, cuse=hist_cuse, wait=peer_wait, extra=extra, expanded=bool(expanded),
                 hist=_share_signatures(worker))
    return events, ctx, shared, share


def _forecast_plan_key(fc, pending=None):
    """只从本轮输入和上次成功发布的锚点生成比较键，探测不移动锚点。"""
    pending = _pending_specs(fc) if pending is None else pending
    scratch = _needs_scratch(fc, pending)
    now, pol, wait = fc.as_of, fc.policy, fc.reqs
    base, dep, share = fc.hosts[fc.host], fc.dependencies, fc.fair_share
    base_ends, live_ram = dep["ends"], fc.live_ram
    fresh = fc.fresh
    pa = None if fresh else fc.anchors
    peer_none = tuple(sorted(k for k, v in base_ends.items() if v is None))
    peer_num_items = sorted((k, float(v)) for k, v in base_ends.items() if v is not None and v != 0)
    peer_num_key, peer_ends_prev = _deadband_map(None if pa is None else pa.get("peer_ends"), peer_num_items, ETA_PLAN_STEP_S, fresh=fresh)
    peer_key = (peer_none, peer_num_key)
    ram_off = (base["ram_shrink_off"], base["ram_oom_cool"])
    running = {j["key"]: j for j in base["jobs"]}
    acct_prev = None if pa is None else pa.get("acct_ram")
    run_rows, acct_next = [], {}
    for k, j in sorted(running.items()):
        rtok, ranch = _deadband_item(acct_prev, k, j["ram"], RAM_PLAN_STEP_GB, fresh=fresh)
        acct_next[k] = ranch
        run_rows.append((k, j["name"], rtok, bool(j.get("ram_no_shrink")),
                         bool(j.get("vrel")), (j.get("use") or {}).get("v_off") is not None,
                         j.get("pool_max_job_min"), j.get("timeout_min"), j.get("equiv_rate"), j.get("overrun_at"),
                         j["t0"], tuple(j["gpus"]), _idle_mask(j, j["gpus"]), j.get("scratch"), j.get("excl"), j.get("pool"), j.get("fair_charge"), j.get("fair_owner"), j.get("fair_epoch")))
    live_ram_key, live_ram_next = _deadband_map(
        None if pa is None else pa.get("live_ram"),
        sorted((k, float(v)) for k, v in live_ram.items()),
        RAM_PLAN_STEP_GB, fresh=fresh,
    )
    eta, prog, verified, eta_t = fc.duration_models["eta"]
    eta_key, eta_next = _eta_plan_key(running, eta, prog, verified, eta_t, now,
                                      None if pa is None else pa.get("eta"), fresh=fresh)
    durs_key, durs_next = _durs_plan_key(fc.duration_models["key"], None if pa is None else pa.get("run_tot"), fresh=fresh)
    wait_next = {}

    def wait_dur(r):
        if not r.get("dur"):
            return r.get("dur")
        k = (r["key"], r["name"])
        return _plan_sample((pa or {}).get("wait"), wait_next, k, r["dur"], RUN_TOT_PLAN_STEP_M)

    key: dict = {
        "bindings": fc.events.get("bindings", {}),
        "missing_files": fc.events.get("missing_files", {}),
        "pool_ledgers": (),
        "host_pref": fc.events.get("host_pref", frozenset()),
        "missing_joint": fc.events.get("missing_joint", False),
        "joint_wait": fc.events.get("joint_wait", ()),
        "wait": tuple(sorted((r["key"], r["name"], bool(r["held"]), wait_dur(r),
                              tuple((r.get("est") or {}).get(x) for x in ("vram", "ram", "cpus", "util")), bool(r.get("dep")),
                              (r.get("ngpu"), r.get("scratch"), r.get("scratch_error"), r.get("excl"), r.get("share_gpu"),
                               r.get("tag"), r.get("wait_pool"), r.get("slot_cut"))) for r in wait)),
        "running": tuple(run_rows),
        "live_ram": live_ram_key,
        "ram_off": ram_off,
        "queues": fc.events["queues"],
        "proxy_limits": fc.events["proxy_limits"],
        "component": fc.events["component"],
        # 只复核上次实际引用的版本。被引用方不订阅发布机的每轮更新。
        "plan_refs": tuple((h, fc.hosts.get(h, {}).get("version"))
                           for h, _ in (fc.previous or {}).get("plan_refs", ())),
        "durs": durs_key,
        "overrides": json.dumps(fc.overrides, sort_keys=True),
        "eta": eta_key,
        "policy": json.dumps(pol, sort_keys=True),
        "dep_idx": frozenset(dep["index"].items()),
        "dead_deps": frozenset((k, v[0]) for k, v in dep["blocked"].items()),
        "dep_board_stale": dep["stale"],
        "peer_ends": peer_key,
    }
    previous = {} if fresh else fc.previous
    peer_runs_key = _S.peer_runs_plan_key(share["runs"], previous.get("peer_share", ()))
    h0_key, h0_next = _hist_share_plan_key(share["hist"][0], (pa or {}).get("h0"), fresh=fresh)
    h1_key, h1_next = _hist_share_plan_key(share["hist"][1], (pa or {}).get("h1"), fresh=fresh)
    hist_share_key = (h0_key, h1_key)
    bl_extra_key, bh0_next, bh1_next = (), {}, {}
    if share["expanded"] and "pools" in share["extra"]:
        extra = share["extra"]
        ledgers = {}
        prior = (previous.get("pool_ledgers") or (None, {}))[1]
        for pid, book in extra["pools"].items():
            hist0, bh0_next[pid] = _hist_share_plan_key(book["hist"][0], (pa or {}).get("bh0", {}).get(pid), fresh=fresh)
            hist1, bh1_next[pid] = _hist_share_plan_key(book["hist"][1], (pa or {}).get("bh1", {}).get(pid), fresh=fresh)
            runs = _S.peer_runs_plan_key(book["peer_runs"], prior[pid][1] if pid in prior else ())
            ledgers[pid] = (book["pol"], runs, hist0, hist1, tuple(sorted(book["peer_wait"])))
        key["pool_ledgers"] = (extra["host_pool"], ledgers)
    elif share["expanded"]:
        extra = share["extra"]
        bh0_key, bh0_next = _hist_share_plan_key(extra["hist"][0], (pa or {}).get("bh0"), fresh=fresh)
        bh1_key, bh1_next = _hist_share_plan_key(extra["hist"][1], (pa or {}).get("bh1"), fresh=fresh)
        old_bl = previous.get("backlog_share")
        bl_extra_key = (extra["hosts"], _S.peer_runs_plan_key(extra["runs"], old_bl[1] if old_bl else ()),
                        bh0_key, bh1_key, tuple(sorted(extra["wait"])))
    # 同一台同伴机可能消费多条清单，每次构造 plan_key 只解码一次。
    room_keys, room_next = {}, {}
    claim_prev = None if pa is None else pa.get("claims")
    claim_next = {}
    peer_st = fc.hosts
    claim_ends = dep["claim_ends"]

    def peer_key_for(h):
        if h not in room_keys:
            room_next[h] = {}
            room_keys[h] = room_key(peer_st[h].get("shared_room"), (pa or {}).get("rooms", {}).get(h), room_next[h], scratch=scratch)
        return room_keys[h]

    def claim_key(qk, project, c):
        key = qk, c[0]
        ev = claim_ends.get(key)
        # 最后一项是连续估计，其余均为硬事件，同步到期不受软节流影响。
        state = (c[0], c[3], c[4], (project, c[0]) in dep["syncing"], key in claim_ends, ev is not None)
        if ev is None:
            return state + (0,)
        ak = (qk, c[0], c[3])
        tok, anch = _deadband_item(claim_prev, ak, ev, ETA_PLAN_STEP_S, fresh=fresh)
        claim_next[ak] = anch
        return state + (tok,)

    key.update({
        "todo": fc.events["todo"],
        "job_limits": (base.get("pol"), tuple(sorted((h, st.get("job_limit_revision"), st.get("job_limit_error"))
                                                    for h, st in fc.hosts.items()
                                                    if st.get("job_limit_revision") or st.get("job_limit_error")))),
        "ka": fc.events["ka"],
        "unacct": fc.events["unacct"],
        "allow_shared_gpu": fc.events["allow_shared_gpu"],
        "gangs": tuple((gk, g["at"] and (0 if g["at"] <= now else round(g["at"] / 60)), tuple(sorted((k, n, e and e <= now) for (k, n), e in g["local"].items())))
                       for gk, g in sorted(base["gangs"].items())),
        "excl_hold": tuple((k, h["until"], tuple(h["names"])) for k, h in _CR.active(base["holds"], now).items()),
        "shut": fc.events["shut"],
        "throttled": fc.events["throttled"],
        "gpar_empty_lanes": fc.events["gpar_empty_lanes"],
        "gpar_empty_cards": fc.events["gpar_empty_cards"],
        "gpar_ext_busy": fc.events["gpar_ext_busy"],
        "cards": fc.events["cards"],
        "gpu_state": fc.events["gpu_state"],
        "pool_holds": tuple(sorted(_pool_reservations(fc.host, base["pool_holds"], fc.hosts, fc.hosts))),
        "par_level": fc.events["par_level"],
        "guest_whole": fc.events["guest_whole"],
        "guest_gpus": fc.events["guest_gpus"],
        "disk_gate": fc.events["disk_gate"],
        "gate": fc.events["gate"],
        "ext_gpu": fc.events["ext_gpu"],
        "ext_legacy": fc.events["ext_legacy"],
        "ka_stuck": fc.events["ka_stuck"],
        "ext_cpu": fc.events["ext_cpu"],
        "contended": fc.events["contended"],
        "peer_wait": tuple(sorted(share["wait"])),
        "peer_share": peer_runs_key,
        "hist_share": hist_share_key,
        "backlog_share": bl_extra_key,
        "stale_cap_cards": fc.events["stale_cap_cards"],
        "ext_profile": fc.events["ext_profile"],
        "shared": tuple((k, fch, sig,
                         tuple(sorted(claim_key(k, project, c) for c in fc.claims[k])),
                         tuple(sorted((h, bool(x.get("take")), peer_key_for(h))
                                      for h, x in fc.speers[k].items() if h != fc.host)) if fch == fc.host else ())
                        for k, project, fch, sig in fc.shared),
    })
    anchors = {"peer_ends": peer_ends_prev, "acct_ram": acct_next, "live_ram": live_ram_next,
               "eta": eta_next, "run_tot": durs_next, "h0": h0_next, "h1": h1_next,
               "bh0": bh0_next, "bh1": bh1_next, "claims": claim_next, "rooms": room_next, "wait": wait_next}
    key["capacity"] = _capacity_key(base, (pa or {}).get("capacity"), anchors.setdefault("capacity", {}), scratch)
    key["limits"] = (base.get("scratch_margin"), base["cpu_cap"], base["limit"], tuple(sorted(base["tags"].items())))
    anchors["needs_scratch"] = scratch
    if fc.queues:
        _pending_fit(fc, key, anchors, pending)
    else:
        key["fit"] = (fc.previous or {}).get("fit", ()) if fresh else _fit_key(fc, list(fc.requests) + pending)
    return key, anchors


def _pending_fit(fc, key, anchors, specs):
    anchors["pending"] = specs
    # 非周期重算在比较旧键时已用本轮快照试放。规格与顺序未变时直接沿用本轮结果。
    if "fit" not in key or fc.fresh or specs != (fc.anchors or {}).get("pending"):
        key["fit"] = _fit_key(fc, list(fc.requests) + specs)


def _readonly(*args, **kwargs):
    raise TypeError("推演输入只读")


# 保留协议的 dict/list 类型判断和 JSON 编码。只冻结投影后的输入，共用的清单行只复制一次。
class _FrozenDict(dict):
    __slots__ = ()
    __setitem__ = __delitem__ = __ior__ = clear = pop = popitem = setdefault = update = _readonly


class _FrozenList(list):
    __slots__ = ()
    __setitem__ = __delitem__ = __iadd__ = __imul__ = append = clear = extend = insert = pop = remove = reverse = sort = _readonly


def _freeze(value, memo) -> Any:
    kind = type(value)
    if kind is set:
        return frozenset(value)
    if kind not in (dict, list, tuple):
        return value
    ident = id(value)
    if ident not in memo:
        if kind is dict:
            memo[ident] = _FrozenDict({k: _freeze(v, memo) for k, v in value.items()})
        else:
            memo[ident] = (_FrozenList if kind is list else tuple)(_freeze(v, memo) for v in value)
    return memo[ident]


@dataclass(frozen=True)
class _DurationCurve:
    """替换会回读历史和写 durk 缓存的闭包，保留异构型号与流体分组语义。"""
    rows: dict
    _fluid_ck: Optional[tuple]
    _has_model: bool

    def __call__(self, k, model=None):
        return self.rows[model][_S.conc_key(k) - 1]


def _capture_curves(jobs, models, curves):
    for job in jobs:
        fn = job.get("durk")
        if not fn:
            continue
        _check_budget()
        has_model = getattr(fn, "_has_model", False)
        sig = getattr(fn, "_fluid_ck", None)
        key = (sig or fn, models if has_model else (None,), job.get("hold"), getattr(fn, "_est_min", None))
        if key not in curves:
            rows = {}
            for model in key[1]:
                values = []
                for k in range(1, _C.CONC_MAX + 1):
                    d = _call_durk(fn, k, model)
                    values.append(_FrozenDict(d) if d else None)
                rows[model] = tuple(values)
            curves[key] = _DurationCurve(_FrozenDict(rows), sig, has_model)
        job["durk"] = curves[key]


@dataclass(frozen=True)
class _SimInputs:
    """单机求解参数。只替换当遍变化的字段，输出容器由调用方提供。"""
    now: float
    snap: dict
    queues: list
    focus: Optional[AbstractSet]
    cut: Optional[tuple] = None
    pol: Optional[dict] = None
    use: Optional[dict] = None
    ends: dict = dc_field(default_factory=dict)
    dead: Collection = ()
    gangs: Optional[dict] = None
    card_cap: Optional[dict] = None
    owner_extra: Optional[AbstractSet] = None
    cuse: Optional[dict] = None
    peer_runs: Optional[Sequence] = None
    peer_wait: Optional[AbstractSet] = None
    dead_deps: Optional[Collection] = None
    syncing: Collection = ()
    live_ram: Optional[dict] = None
    card_cap_until: Optional[dict] = None
    ext_reg: Optional[list] = None


@dataclass(frozen=True)
class _BacklogInputs:
    """单遍积压输入。wait 与 priv_refs 仅用于重建本机视图。"""
    lists: list = dc_field(default_factory=list)
    views: dict = dc_field(default_factory=dict)
    ends: dict = dc_field(default_factory=dict)
    wait: dict = dc_field(default_factory=dict)
    priv_refs: set = dc_field(default_factory=set)
    pol: Optional[dict] = None
    focus: Optional[AbstractSet] = None
    use: Optional[dict] = None
    cuse: Optional[dict] = None
    peer_runs: Optional[Sequence] = None
    peer_wait: Optional[AbstractSet] = None
    dead_deps: Optional[Collection] = None
    syncing: Collection = ()
    live_ram: Optional[dict] = None
    init_holds: Optional[dict] = None
    host_pool: Optional[dict] = None
    pools: Optional[dict] = None


@dataclass(frozen=True)
class ForecastInput:
    """本轮唯一的推演输入。只带求解需要的行和估计，不持有 worker、文件句柄或整份历史。"""
    as_of: float
    host: str
    hosts: dict
    queues: tuple = dc_field(init=False, default=())
    reqs: tuple
    requests: tuple
    shared: tuple
    claims: dict
    speers: dict
    dependencies: dict
    duration_models: dict
    fair_share: dict
    policy: dict
    prev_place: dict = dc_field(init=False, default_factory=_FrozenDict)
    events: dict
    live_ram: dict
    overrides: tuple
    previous: Optional[dict]
    anchors: Optional[dict]
    published_at: float
    peer_versions: tuple
    expand: InitVar[Callable]
    key: dict = dc_field(init=False)
    next_anchors: dict = dc_field(init=False)
    reuse: str = dc_field(init=False)
    sim_base: dict = dc_field(init=False, default_factory=_FrozenDict)
    views: dict = dc_field(init=False, default_factory=_FrozenDict)

    def __post_init__(self, expand):
        # 先比较本轮必采字段。仅重算时展开清单、历史曲线和旧位置，采集器不留在快照里。
        key, anchors = _forecast_plan_key(self)
        reuse = ""
        if not self.fresh:
            if key == self.previous:
                reuse = "hit"
            elif self.previous is not None and self.as_of - self.published_at < FORECAST_SOFT_MIN_S and all(
                    _hard_part(k, v) == _hard_part(k, self.previous[k]) for k, v in key.items() if v != self.previous[k]):
                reuse = "soft_throttled"
        if not reuse:
            lanes, sim, views, prev = expand(self, key)
            object.__setattr__(self, "queues", lanes)
            object.__setattr__(self, "sim_base", sim)
            object.__setattr__(self, "views", views)
            object.__setattr__(self, "prev_place", prev)
            pending = _pending_specs(self)
            # 清单变动已触发重算，首个声明加入或最后一个移除时同步切换容量锚点。
            if _needs_scratch(self, pending) != anchors["needs_scratch"]:
                updated, anchors = _forecast_plan_key(self, pending)
                key.update(updated)
            else:
                _pending_fit(self, key, anchors, pending)
        object.__setattr__(self, "key", _FrozenDict(key))
        object.__setattr__(self, "next_anchors", _freeze(anchors, {}))
        object.__setattr__(self, "reuse", reuse)

    @property
    def fresh(self):
        return self.previous is None or self.as_of - self.published_at >= _C.FORECAST_EVERY


def _isolate_share(worker):
    """累加器只在采集阶段推进。堆元素与记账行是元组，沿用原行。"""
    worker._fair_finished = dict(getattr(worker, "_fair_finished", {}))
    for name in ("hacc", "hcacc"):
        acc = getattr(worker, name, None)
        if acc is not None:
            local = copy(acc)
            local.s, local.cnt, local.raw_h = acc.s.copy(), acc.cnt.copy(), acc.raw_h.copy()
            local.late, local.q = acc.late.copy(), acc.q.copy()
            setattr(worker, name, local)


def _freeze_lanes(lanes, sim, views, prev):
    memo = {}
    if _F.FORECAST_FRONTIER:
        qs, shl = lanes[:2]
        for q in list(qs) + list(shl.values()):
            jobs = q["jobs"]
            if len(jobs) > _F.PAGE:
                memo[id(jobs)] = _F.LazyLaneView.capture(jobs, _freeze, memo)
    return _freeze((lanes, sim, views, prev), memo)


def _expand_forecast(w, fc, queues, wait, ctx, resume):
    now, pol = fc.as_of, fc.policy
    base = fc.hosts[fc.host]
    reg = base["reg"]
    held = {_C.lane_key(r) for r in wait if r["held"] for h in [w.override_hit(r, lasting=True, now=now, pol=pol)]
            if h and not (h[0] == "deadline" and (resume or ((r.get("q") or {}).get("par") or 1) > 1))}
    ctx = dict(ctx, bindings=fc.events["bindings"], claims=fc.claims, runs=w.run_tot(with_model=True), requests={r["key"]: r for r in fc.requests}, missing_files=fc.events["missing_files"])
    lanes = w._forecast_collect_queues(queues, wait, now, pol, held, ctx, bool(ctx["g_whole"] and reg and reg[4]))
    if ctx.get("metrics") is not None:
        _input_counts(lanes, ctx["metrics"])
    qs, shl = lanes[:2]
    for k, lane in shl.items():
        if lane.get("joint"):
            lane["host_pref"] = k in fc.events["host_pref"]
    sim = w._sim_base(base, now, pol, resume)
    views = {}
    if shl:
        for h in dict.fromkeys(h for ps in fc.speers.values() for h in ps if h != w.host):
            views[h] = w._peer_room_fallback(h, fc.hosts[h].get("shared_room"), now, pol)
    model = w.model()
    local = tuple(dict.fromkeys((None, model)))
    curves = {}
    _capture_curves(sim["jobs"], local, curves)
    for q in qs:
        _capture_curves(q["jobs"], local, curves)
    for k, q in shl.items():
        models = local + tuple((views[h] or {}).get("model") for h in fc.speers[k] if h != w.host)
        _capture_curves(q["jobs"], tuple(dict.fromkeys(models)), curves)
    return _freeze_lanes(lanes, sim, views, _prev_place(w.plan, now, qs))


def build_forecast_input(worker, queues, reqs, limits, now, pol, *, samples=None, marks=None):
    """采集时隔离增量缓存，成功后由 forecast 与计划一起发布。"""
    w = copy(worker)
    w._shared_paths = {}  # 仅供本轮采集，不能随增量样本写回。
    original = vars(w).copy()
    w.durk, w.envc = worker.durk.copy(), worker.envc.copy()
    _isolate_share(w)
    w.load_eta()
    dd = w._dead_deps_at(now)
    wait = [r for r in reqs if r["key"] not in w.running]
    events, ctx, shared, share = _forecast_samples(w, queues, wait, now, pol)
    base = w.snapshot(limits, gp=w.gp, now=now)
    base["pol"] = _P.limit_view(pol)
    base["par_t"] = {k: w.par_t[k] for k in ctx["lvl"] if k in w.par_t and w.par_t[k] + _C.PAR_STEP_S > now}
    events["par_step"] = tuple(sorted(base["par_t"].items()))
    requests = tuple(w.as_job(r, now) for r in sorted(wait, key=lambda x: x["key"]) if r.get("est"))
    resume = _P.renew_resume(w.ovr, pol.get("renew_window"))
    reg = _build_ext_reg(base, now, ctx["ext_prof"], g_whole=bool(ctx["g_whole"]), cut=w.cutoff(),
                         keep=w.keep(), other=w.other, owner_extra=ctx["g_gpus"])
    peers = {h: dict({k: st[k] for k in ("pool_holds", "disk_gate", "gate", "overrides", "t", "job_limit_revision", "job_limit_error") if k in st},
                     shared_room=peer_room(st)) for h, st in w.peer_st.items()}
    epoch = (getattr(w, "plan_meta", None) or {}).get("planner_epoch", getattr(w, "_prev_plan_epoch", 0))
    for h in set(ctx["members"]).union(*ctx["speers"].values()):
        if h != w.host:
            meta = w.peer_st[h].get("plan_meta") or {}
            peers[h]["version"] = meta.get("plan_version")
            if type(meta.get("planner_epoch")) is int:
                epoch = max(epoch, meta["planner_epoch"])
    caps = w._forecast_card_caps(base, ctx["cards"], ctx["shut"], ctx["throttled"], ctx["stale_cap_cards"], now)
    # 满载标记仅供共享房间编码。本机模拟由 caps 控制宽限期。
    peers[w.host] = dict(base, epoch=epoch, model=w.model(), room_full=w.ufull, pool_holds=w.pool_holds,
                         reg=reg, caps=caps, spare=w.spare_cards(ctx["cards"], now))
    ends = w.dep_base_ends()
    matches, syncing = _claim_samples(w, ctx["shared_queues"], ctx["claims"], ctx["speers"], now, ends, dd)
    ctx.update(matches=matches, syncing=syncing)
    deps = dict(ends=ends, claim_ends={k: end for k, (job, end) in matches.items() if job}, syncing=syncing,
                index=w.dep_idx, dead=w.dead, blocked=dd,
                stale=frozenset(getattr(w, "dep_board_stale", None) or ()),
                running={(k, j["name"]): _DP.dep_keys(j) for k, j in w.running.items()},
                lanes=getattr(w, "dep_lanes", None) or w.peer_todo)
    models = dict(key=w.durs_key, eta=(w.eta, w.eta_prog, w.eta_verified, w.eta_t))
    # 单元申请不在清单的 durs_key 里。截止下界单独变化时，等卡后的放行时刻也要重算。
    deadline = w.cutoff()
    rows = tuple(dict({k: r[k] for k in ("key", "name", "project", "held", "wait_pool", "dur", "est", "dep", "ngpu", "scratch", "scratch_error", "excl", "share_gpu", "tag")
                       if k in r}, lane=_C.lane_key(r), joint=bool((r.get("q") or {}).get("joint")),
                      slot_cut=r.get("cut") if deadline and r.get("kind") == "slot" else None) for r in wait)
    data = dict(as_of=now, host=w.host, hosts=peers, reqs=rows, requests=requests,
                shared=shared, claims=ctx["claims"], speers=ctx["speers"], dependencies=deps,
                duration_models=models, fair_share=share, policy=pol,
                events=events, live_ram=w.live_ram_peaks(pol, now=now), overrides=tuple(w.ovr),
                previous=w.plan_key, anchors=w._plan_anchors, published_at=w.plan["t"],
                peer_versions=tuple(st["t"] for st in w.peer_st.values() if st.get("t")))

    def expand(fc, key):
        if marks is not None:
            marks.update(key=key, main=_time.monotonic(), retry_key=dict(key))
            previous = getattr(worker, "_forecast_retry", None)
            if previous:
                prior, count, end, delay = previous
                # 到期重算展开前尚未重测 fit，额外核对卡的可用显存桶。
                if key["capacity"][-1] == prior["capacity"][-1] and all(
                        v == prior[k] or _hard_part(k, v) == _hard_part(k, prior[k]) for k, v in key.items()):
                    marks["timeouts"] = count
                    elapsed = marks["start"] - end
                    if 0 <= elapsed < delay:
                        marks["backoff"] = delay - elapsed
                        raise _ForecastBackoff
            ctx["metrics"] = marks
        return _expand_forecast(w, fc, queues, wait, ctx, resume)

    frozen = _freeze(data, {})
    if marks is not None:
        marks["sample"] = _time.monotonic()
    fc = ForecastInput(expand=expand, **frozen)
    if samples is not None:
        samples.update({k: v for k, v in vars(w).items() if v is not original.get(k, _UNSET)})
    return fc
