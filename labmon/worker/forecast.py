"""worker 推演（sim_snapshot / simulate / forecast；算力池共享清单的积压 shared_room / backlog_sched）。"""
import bisect
from collections import Counter
from contextvars import ContextVar
from copy import copy
from dataclasses import InitVar, dataclass, field as dc_field
from typing import Any, Callable, Optional
import json
import math
import re
import time as _time

from . import common as _C
from . import crash as _CR
from . import keepalive as _K
from . import measure as _M
from . import pure as _P
from .pure import _fin, _norm_cr_spec
from . import queue as _Q
from . import deps as _DP
from . import sched as _S

RESERVE_REUSE = True    # 推演里屏障的预约在只有回填时沿用（simulate 的 shadow，#598）；测试关掉它与每步重推的结果比
FLUID_ENABLED = True    # 远景批聚合/流体混合推演开关（#920 P2c）；测试关掉它与纯精确 DES 对比精度与速度

# 推演 vs 真放行刻意简化白名单（② 类合理差异，#922；与 docs/worker.md、docs/scheduler.md 边界表 1:1 同步，由 test_sim_admit_parity.py 守卫）
SIM_ADMIT_SIMPLIFICATIONS = (
    ("needs_staging", "本地依赖拷贝（needs= / stage_bg 实时共享盘异步拷贝进度与瞬时失败）"),
    ("par_step_cooldown", "并行清单 60 秒逐步爬坡观察窗（PAR_STEP_S），推演直接按显存/利用率/card_cap 推进"),
    ("mem_gate_transient", "容器匿名页瞬时内存闸门（gate）对私有长时排期的阻塞（共享 take 已同步置 False）"),
    ("disk_gate_local_plan", "独立主机本地盘闸门（disk_gate）对私有长时排期的阻塞（共享 take 已同步置 False）"),
    ("guest_short_jitter", "借用机未满 GUEST_STUCK_S 的瞬态超出预留抖动（sim_snapshot 与长时 forecast 默认仅留 ka 与 owner_extra=g_gpus 防误标 stuck；shadow 与 assign_pool_holds 经 keep_owner=True 在 t=now 严格拦截 S['owner']）"),
    ("anti_frag_grace", "异构混池多机异步认领的 30 秒反碎片宽限（ANTI_FRAG_WAIT_S）；推演在全局同步视角直接按 card_fit_rank 优先分配少卡机"),
    ("fallback_run_end_isolation", "无估时在跑任务的统计释放时刻 est_t1 仅用于推演释放层，真放行准入侧严格保持 t1=None 不乐观回填"),
    ("future_ext_regression", "基于历史分布的未来外部占用统计退潮外推（_ext_reg）与 eta_hi 上界估算"),
    ("fluid_far_horizon", "大积压远景在事件数超阈值后切入同质批量流体聚合近似（FLUID_ENABLED）以满足 30 秒预算"),
    ("previous_placement", "离散事件推演在近似等价的合法位置间优先沿用上一版落机和落卡"),
    ("io_throttle_advisory", "共享盘 IO 慢告警（io_suspect）仅记录不阻断准入"),
)


_SIM_EPHEMERAL_KEYS = ("_out", "_book", "_row_i", "_ea_i", "_run_ref", "_asim", "_cc_init", "_live_i", "_charge_t")


# 只约束 Worker.forecast 这一轮，嵌套的 shadow、backlog_next 和提示重推共用起点。
# 独立调用的真准入、fit 与其他线程不继承这一轮预算。
_forecast_start = ContextVar("forecast_start", default=math.inf)


class _ForecastTimeout(Exception):
    pass


def _check_budget():
    start = _forecast_start.get()
    if start != math.inf and 0 <= _C.FORECAST_BUDGET_S <= _time.monotonic() - start:
        raise _ForecastTimeout


FORECAST_SOFT_MIN_S = 60         # 连续估计变化距上次发布至少等一分钟
STICKY_NEAR_S = 30               # 近景与远景沿用原位置的开跑时间容差
STICKY_FAR_S = 90
ETA_PLAN_STEP_S = 300.0          # 在跑任务/同伴任务预计结束入 plan_key 的死区步长（秒，5 分钟，#1595）
RUN_TOT_PLAN_STEP_M = 5.0        # run_tot 按进度估总时长入 plan_key 的死区步长（分钟，#1595）
RAM_PLAN_STEP_GB = 2.0           # live_ram 与在跑 acct.ram 入 plan_key 的死区步长（GiB，#1595）
CPU_PLAN_STEP = 0.5              # 可用核数
VRAM_PLAN_STEP_MB = 64           # 卡上空闲显存
HIST_SHARE_PLAN_STEP_H = 0.1     # 历史份额累计卡·时入 plan_key 的死区步长（卡·时，6 卡·分，#1595）


def _deadband_item(prev, key, val, step, fresh=False, omit_zero=False):
    """按步长 step 做防边界抖动量化：无锚点或 fresh=True 时落 floor 粗桶，有锚点且漂移 < step 时复用旧 token。"""
    v = float(val)
    if not fresh and prev is not None:
        if key in prev:
            p_val, p_tok = prev[key]
            if abs(v - p_val) < step - 1e-9:
                return p_tok, (p_val, p_tok)
        elif omit_zero and abs(v) < step - 1e-9:
            return 0, (0.0, 0)
    tok = int(math.floor(v / step))
    return tok, (v, tok)


def _plan_sample(prev, anchors, key, val, step):
    """无状态调用按最近档取值。推演用上次发布的样本作锚。"""
    if val is None:
        return None
    if anchors is None:
        return round(val / step)
    token, anchors[key] = _deadband_item(prev, key, val, step)
    return token


def _capacity_key(base, prev, anchors):
    return (_plan_sample(prev, anchors, "mem", base["room"], RAM_PLAN_STEP_GB),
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
            for field in ("mem", "cpu", "mem_hi", "cards", "jobs", "job_util", "live_cards", "priv", "plan_runs", "ram_hint"):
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
    v = json.loads(raw)
    for field in ("job_util", "live_cards", "plan_runs", "reclaim", "ps_d0", "ps_cr", "ps_k", "ram_hint", "est_t1", "cu"):
        v.pop(field, None)
    if v.get("mem"):
        v["mem"][0] = None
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
            job[10] = {k: val for k, val in (job[10] or {}).items() if k in ("g", "d", "da", "nm")}
    if v.get("ext_reg"):
        v["ext_reg"] = v["ext_reg"][4:]
    return v


def _share_members(rows):
    return Counter((p, t) for p, _, t in rows)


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
    if name == "backlog_share" and value:
        return value[0], _share_members(value[1]), value[-1]
    if name == "shared":
        return _shared_events(value)
    return value


def _pending_specs(lanes):
    """沿用已展开的待排清单，按资源规格去重。命中路径不重读清单、不保留估时闭包。"""
    specs = {}
    for lane in lanes:
        if lane["kind"] != "queue":
            continue
        for job in lane["jobs"]:
            _check_budget()
            x = dict(job, key=lane["key"], project=lane["project"], allowed=lane["allowed"], shared=lane.get("shared"))
            for field in SPEC_ID[1:]:
                x.pop(field, None)
            specs.setdefault(spec_key(x), x)
    return list(specs.values())


def _fit_key(fc, specs):
    """只比较能否放下。每次探测独占预约副本，绝不写回真实留卡表。"""
    base, speers, now = fc.hosts[fc.host], fc.speers, fc.as_of

    def fits(x, snap):
        probe = dict(snap, holds=dict(snap["holds"]), gholds=dict(snap["gholds"]), gfirst={}, brief=True)
        cards, _, _ = _S.place(x, probe, now)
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


def _future_jobs(plan):
    for lane in plan["lanes"]:
        for j in lane["jobs"]:
            if not j.get("run"):
                yield (lane["project"], j["name"]), j


def _prev_place(plan, now, qs=()):
    """只读上一版未来行。无 host 的是本机私有行，联合推演匿名化后按本轮原下标找回。"""
    if not plan["t"] or not 0 <= now - plan["t"] <= 2 * _C.FORECAST_EVERY:
        return {}
    prev = {key: (j.get("host"), tuple(sorted(j["gpus"])), j["t0"])
            for key, j in _future_jobs(plan) if j["gpus"] and None not in j["gpus"]}
    if prev:
        for pi, q in enumerate(_priv_lanes(qs)):
            for i, x in enumerate(q["jobs"]):
                old = prev.get((q["project"], x["name"]))
                if old and old[0] is None:
                    prev[pi, i] = old
    return prev


def _near_place(old, x, now, t):
    """只认同一开跑窗口，重试不能把窗口随事件向后滚动。"""
    if old and not x.get("gang") and len(old[1]) == x.get("ngpu"):
        window = STICKY_NEAR_S if t - now < _C.FLUID_NEAR_S else STICKY_FAR_S
        if abs(old[2] - t) <= window:
            return old[0], old[1], min(t, old[2]) + window
    return None


def _prefer_cards(x, indices, S, cache, model=None):
    """以本轮快照比较拼卡耗时，重试选卡时仍与当次常规候选比较。"""
    def no_slower(old, picked):
        if old == picked:
            return True
        before = dur_on(x, S, picked, model=model, cache=cache)
        after = dur_on(x, S, old, model=model, cache=cache)
        return after == before or (after is not None and before is not None and after < before)

    return dict(x, _sim_prefer=(indices, VRAM_PLAN_STEP_MB, no_slower))


def _sticky_release(S, indices, t, limit):
    """只看本轮已知的原卡释放事件。旧计划的 t0 本身不能触发等待。"""
    uuids = {c["uuid"] for c in S["cards"] if c["i"] in indices}
    return min((end for y in S["jobs"] if not uuids.isdisjoint(y["gpus"])
                for end in (_rel_t1(y),) if end is not None and t < end <= limit), default=None)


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


def _forecast_diag(old, key, plan, now, marks, aborted, result, host, versions, jobs):
    age = now - plan["t"] if plan["t"] else None
    periodic = marks.get("periodic", False)
    # 命中直接返回，定时重算即使值相等也会换成新键。
    if old is None:
        reason = "cold"
    elif marks.get("soft"):
        reason = "soft_throttled"
    elif periodic:
        reason = "periodic"
    else:
        reason = "hit" if old is key else "changed"
    if reason in ("hit", "soft_throttled") or aborted:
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
    end = marks["end"]
    for phase, following in (("main", "eta_hi"), ("eta_hi", "par_hints"), ("par_hints", "done")):
        diag[phase + "_ms"] = round(1000 * (marks.get(following, end) - marks.get(phase, end)), 3)
    diag["elapsed_ms"] = round(1000 * (end - marks["start"]), 3)
    return diag


def status_plan(worker):
    """超时只给本轮状态附记耗时，保留发布计划的内容、身份与时间戳。"""
    diag = worker.forecast_diag
    if diag and diag["aborted"]:
        return dict(worker.plan, over=round(diag["elapsed_ms"] / 1000),
                    **({"reuse": "budget"} if worker.plan["t"] else {}))
    return worker.plan


def _live_runs(snap, now):
    return [_S.run_row(y, y["cards"], _rel_t1(y), now) for y in snap["jobs"] if not y["hold"]]


def sim_snapshot(S, cut, gangs=None, first=None, owner_extra=None, *, keep_owner=False):
    """真放行快照 → 推演快照（保留物理 hw_total、keep、ext、cpu、ext_theirs 与幂等递归；
    c['total'] 反映 vram_cap 与停不掉保活 ka_stuck_mb 上限、不因瞬态 other 缩水；
    默认按 #25/#45 仅保留 ka 与 owner_extra，shadow/assign_pool_holds 传 keep_owner=True 在 t=now 严格拦截 S['owner']，#922）。"""
    unacct = set(S.get("unacct") or ())
    jobs = []
    for j in S["jobs"]:
        jd = {k: v for k, v in j.items() if k not in _SIM_EPHEMERAL_KEYS}
        if j.get("vram"):
            jd["vram"] = dict(j["vram"])
        if j.get("reclaim"):
            jd["reclaim"] = [list(ev) for ev in j["reclaim"]]
        if j.get("_ps"):
            jd["_ps"] = list(j["_ps"])
        if isinstance(j.get("_ps_cr"), dict):
            jd["_ps_cr"] = dict(j["_ps_cr"])
        jobs.append(jd)
    cards = []
    for c in S["cards"]:
        keep_v = max(0.0, float(c.get("keep") or 0.0))
        tot_hw = float(c.get("hw_total") if c.get("hw_total") is not None else (c.get("total") or 0.0))
        ka_st_mb = max(0.0, float(c.get("ka_stuck_mb") or 0.0))
        cap = max(0.0, tot_hw - float(c.get("other") or 0.0) - keep_v)
        vq = c.get("vram_cap")
        if vq is not None and vq > 0:
            cap = min(cap, float(vq))
        fr_raw = c.get("sim_free") if c.get("sim_free") is not None else c.get("free")
        free_cap = cap if fr_raw is None else max(0.0, min(cap, float(fr_raw)))
        # 未测任务与实测占用已在 snapshot 合账，按任务结束事件释放。
        # total 仅反映持久/软配额上限（vram_cap、ka_stuck_mb），不扣瞬态 other 与 keep（物理总显存留存 hw_total，
        # card_need / _place_pick_excl_gpu 经唯一 _card_avail_cap 防 vram_cap+keep 双扣并防历史估幽灵放行，#922）
        tot_sim = max(0.0, tot_hw - ka_st_mb)
        if vq is not None and vq > 0:
            tot_sim = min(tot_sim, float(vq))
        cd = dict(c, total=tot_sim, free=free_cap, keep=keep_v, other=0.0, hw_total=tot_hw)
        cd.pop("sim_free", None)
        cards.append(cd)
    ka_owner = {c["uuid"] for c in S["cards"] if c["ka"]}
    owner = (set(S.get("owner") or ()) if keep_owner else set()) | ka_owner
    if owner_extra:
        owner |= set(owner_extra)
    ext_busy = _P.ext_busy_cards(S)
    ext_jobs = [{"name": ex.get("name") or "旧任务", "gpus": list(ex.get("gpus") or ()),
                 "hold": bool(ex["hold"] if "hold" in ex else _P.is_hold(ex.get("name")))}
                for ex in S.get("ext") or () if isinstance(ex, dict)]
    ext_theirs = (
        set(S.get("ext_theirs") or ())
        | set(S.get("_ka_stuck_u") or ())
        | {g["uuid"] for g in S.get("gp") or () if isinstance(g, dict) and g.get("uuid") and g.get("owner") == "other"}
    )
    ext_n = sum(1 for c in S["cards"] if c["uuid"] in owner or c["uuid"] in unacct or (c.get("other") or 0.0) + (c.get("keep") or 0.0) >= 1024.0)
    return dict(S, cards=cards,
                jobs=jobs, ext=ext_jobs, gp=[], cpu=S.get("cpu"), holds={k: h for k, h in (S.get("holds") or {}).items() if h.get("crash")}, owner=owner,
                unacct=unacct, unacct_info=dict(S.get("unacct_info") or {}),
                ext_busy=ext_busy, ext_theirs=ext_theirs,
                **({"_ka_stuck_u": set(S["_ka_stuck_u"])} if S.get("_ka_stuck_u") else {}),
                ext_n=S.get("ext_n", ext_n),
                **({"_ext_reg": list(S["_ext_reg"])} if isinstance(S.get("_ext_reg"), list) else {}),
                cut=cut, brief=True, gholds={}, gangs=gangs or {}, gfirst={} if first is None else first)


def _norm_ext_reg(er, keep_gw=True):
    if not isinstance(er, (list, tuple)) or len(er) < 5 or not _fin(er[0]):
        return None
    cs = []
    for r in er[1] or ():
        if isinstance(r, (list, tuple)) and len(r) >= 4 and type(r[0]) is int and _fin(r[1]) and _fin(r[2]):
            u = int(bool(r[3]))
            ct = int(bool(r[4])) if len(r) >= 5 else u
            row = [r[0], max(0.0, float(r[1])), max(0.0, float(r[2])), u]
            if ct != u:
                row.append(ct)
            cs.append(row)
    dr, dc = (round(float(x), 2) if (_fin(x) and float(x) >= 0.2) else 0.0 for x in (er[2], er[3]))
    gw = int(bool(keep_gw and er[4]))
    oc = round(max(0.0, float(er[5])), 2) if (len(er) >= 6 and _fin(er[5])) else None
    if not (cs or dr or dc or gw or oc is not None):
        return None
    res = [int(round(float(er[0]))), cs, dr, dc, gw]
    if oc is not None:
        res.append(oc)
    return res


def _build_ext_reg(S, now, prof, *, g_whole=False, cut=None, keep=None, other=None, owner_extra=None):
    if not isinstance(prof, dict) or not _fin(prof.get("dwell")):
        return None
    tr = float(now) + max(_C.EXT_DWELL_MIN_S, min(_C.EXT_DWELL_MAX_S, float(prof["dwell"])))
    if (cut and cut[0] is not None and tr >= float(cut[0])) or (g_whole and prof.get("w")):
        return None
    kb, sv = set(prof.get("b") or ()), prof.get("v") or {}
    bl = set(S.get("unacct") or ()) | set(S.get("owner") or ()) | set(owner_extra or ())
    cards, ov, kept, rc = S.get("cards") or (), ((other or {}).get("vram") if isinstance(other, dict) else None), bool(S.get("kept")), []
    ka_st = set(S.get("_ka_stuck_u") or ()) | {c["uuid"] for c in cards if float(c.get("ka_stuck_mb") or 0.0) > 0.0}
    ext_th_u = (
        set(S.get("ext_theirs") or ())
        | {g["uuid"] for g in S.get("gp") or () if isinstance(g, dict) and g.get("uuid") and g.get("owner") == "other"}
    ) - ka_st
    nc, kv_mb = len(cards), (float((keep or {}).get("vram") or 0.0) * 1024.0 if kept else 0.0)
    for c in cards:
        if c.get("ka"):
            continue
        ci, u, hw, km, vq, co = c["i"], c["uuid"], float(c.get("hw_total") or c.get("total") or 0.0), float(c.get("keep") or 0.0), c.get("vram_cap"), float(c.get("other") or 0.0)
        ov_cap = max(0.0, co - max(0.0, float(c.get("ka_stuck_mb") or 0.0)))
        ov_u = min(ov_cap, float(ov.get(u, 0.0))) if ov is not None else ov_cap
        sv_ci = max(0.0, float(sv.get(str(ci), 0.0)))
        bv = min(ov_u, sv_ci)
        kv_b = kv_mb if (kv_mb > 0.0 and (nc <= 1 or ci == 0 or bv > 0.0)) else 0.0
        c0, c1 = max(0.0, hw - co - km), max(0.0, hw - max(0.0, co - ov_u) - max(bv, kv_b))
        if vq and vq > 0:
            c0, c1 = min(c0, float(vq)), min(c1, float(vq))
        df = max(0.0, c1 - c0)
        unb = int(ci not in kb and (u in bl or bool(c.get("unacct_busy"))))
        # 独立判定是否清除可见外部占卡（ext_theirs/ext_busy）：须非常驻封卡、非停不了的保活且历史基线为零，避免部分回落误清或自用机残留（#922）
        clr_th = int(ci not in kb and u not in ka_st and sv_ci <= 0.0 and (u in ext_th_u or bool(unb) or df >= 64.0))
        if df >= 64.0 or unb or clr_th:
            row = [ci, round(c1, 1), round(df, 1), unb]
            if clr_th != unb:
                row.append(clr_th)
            rc.append(row)
    vals = []
    for sk, pk, ok, ek, lks in (("room", "r", "ram", "ext_ram", ("limit", "mem_cap")), ("cpu_room", "c", "cpu", "cpu", ("cpu_cap",))):
        v = 0.0
        if S.get(sk) is not None:
            kv = float((keep or {}).get(ok) or 0.0) if kept else 0.0
            cv = (float(S["cpu"]) if S.get("cpu") is not None else 0.0) if ok == "cpu" else (
                float((other or {}).get(ok) or 0.0) if isinstance(other, dict) else float(S.get(ek) or 0.0))
            v = max(0.0, max(0.0, cv - kv) - max(0.0, min(cv, max(0.0, float(prof.get(pk) or 0.0))) - kv))
            ls = [float(S[k]) for k in lks if _fin(S.get(k)) and float(S[k]) > 0]
            if ls:
                v = max(0.0, min(min(ls), float(S[sk]) + v) - float(S[sk]))
        vals.append(round(v, 2) if v >= 0.2 else 0.0)
    # 独立记录外部 CPU 实际稳态目标（reg[5]），与按 keep["cpu"] 封底的 cpu_room 增量（reg[3]）解耦，防残留虚假 S["cpu"] 永久拦死 excl="host"（#922）
    ocpu_tgt = None
    if _fin(S.get("cpu")):
        cv_c = max(0.0, float(S["cpu"]))
        c_tgt = min(cv_c, max(0.0, float(prof.get("c") or 0.0)))
        if cv_c - c_tgt >= 0.05 and (vals[1] > 0.0 or (cv_c > _C.VOID_CPU and c_tgt <= _C.VOID_CPU + 1e-6)):
            ocpu_tgt = round(c_tgt, 2)
    gw = int(bool(g_whole))
    if not (rc or vals[0] or vals[1] or gw or ocpu_tgt is not None):
        return None
    res = [int(round(tr)), rc, vals[0], vals[1], gw]
    if ocpu_tgt is not None:
        res.append(ocpu_tgt)
    return res


def _apply_ext_reg(S, reg):
    if not reg:
        return False
    cards = S.get("cards") or ()
    cm = {c["i"]: c for c in cards}
    ka_st = set(S.get("_ka_stuck_u") or ()) | {c["uuid"] for c in cards if float(c.get("ka_stuck_mb") or 0.0) > 0.0}
    for row in reg[1]:
        ci, nt, df, unb = row[0], row[1], row[2], row[3]
        cth = int(bool(row[4])) if len(row) >= 5 else int(bool(unb))
        c = cm.get(ci)
        if c is None or c.get("ka"):
            continue
        u = c["uuid"]
        if unb:
            for k in ("owner", "unacct"):
                if isinstance(S.get(k), set):
                    S[k].discard(u)
            (S.get("unacct_info") or {}).pop(u, None)
            c["unacct_busy"], c["unacct_mb"] = False, 0.0
        if cth and u not in ka_st:
            for k in ("ext_busy", "ext_theirs"):
                if isinstance(S.get(k), set):
                    S[k].discard(u)
        vq = c.get("vram_cap")
        nt_c = min(float(nt), float(vq)) if (_fin(vq) and float(vq) > 0) else float(nt)
        hw = float(c.get("hw_total") if c.get("hw_total") is not None else (c.get("total") or 0.0))
        if float(c.get("keep") or 0.0) > 0.0 and hw > 0.0:
            c["keep"] = max(0.0, min(float(c["keep"]), hw - float(nt)))
        if df > 0:
            lim_f = _S._card_cap(c)
            hi_f = min(lim_f, nt_c) if lim_f > 0 else nt_c
            c["free"] = min(hi_f, float(c.get("free") or 0.0) + float(df))
    for dv, sk, lks in ((reg[2], "room", ("limit", "mem_cap")), (reg[3], "cpu_room", ("cpu_cap",))):
        if dv > 0 and S.get(sk) is not None:
            nv = float(S[sk]) + dv
            ls = [float(S[k]) for k in lks if _fin(S.get(k)) and float(S[k]) > 0]
            S[sk] = min(min(ls), nv) if ls else nv
    if S.get("cpu") is not None:
        if len(reg) >= 6 and _fin(reg[5]):
            S["cpu"] = min(float(S["cpu"]), max(0.0, float(reg[5])))
        elif reg[3] > 0:
            S["cpu"] = max(0.0, float(S["cpu"]) - float(reg[3]))
    S["ext_n"] = sum(1 for c in S.get("cards") or () if c["uuid"] in S["owner"] or c["uuid"] in S["unacct"])
    S.pop("_ext_reg", None)
    return True


def _hi_ext_reg(sv, reg, now, cut=None, *, is_view=False):
    if not reg:
        return None
    if not reg[4]:
        if (any(c[1] > 0 and not (set(c[3]) & {"o", "u", "k"}) for c in sv.get("cards") or ()) if is_view
                else any(not c.get("ka") and c["uuid"] not in (set(sv.get("owner") or ()) | set(sv.get("unacct") or ()))
                         and max(0.0, c["total"] - c["other"] - c["keep"]) > 0 for c in sv.get("cards") or ())):
            return None
    th = int(round(now + min(_C.FORECAST_S * 0.5, 2.0 * max(_C.EXT_DWELL_MIN_S, float(reg[0]) - now))))
    if cut and cut[0] is not None and th >= float(cut[0]):
        return [int(round(float(cut[0]))) + 60] + reg[1:] if reg[4] else None
    return [th] + reg[1:]


def _init_ufull(S, jobs, uf_cards, limit=None):
    """记录 t0 实测满载卡的初始占卡任务数并标记初始任务（simulate 与 _RoomHost 共用，#920）。"""
    uf_set, cnt = set(uf_cards or ()), {}
    if not uf_set:
        S["ufull_init"] = {}
        return
    for j in (jobs if limit is None else jobs[:limit]):
        if j.get("hold") or j.get("vrel"):
            continue
        hit = uf_set & set(j.get("gpus") or ())
        if hit:
            j["_uf_init"] = True
            for u in hit:
                cnt[u] = cnt.get(u, 0) + 1
    S["ufull_init"] = cnt


def _dyn_wpar_allowed(cand, S_probe, cur_n=None):
    """CFS 限流空卡豁免核验（#889/#920）。"""
    wl = cand.get("wpar_lim")
    if wl is None:
        return cand["allowed"], True
    if cur_n is None:
        lane = cand.get("lane") or cand["key"]
        cur_n = sum(1 for y in S_probe["jobs"] if (y.get("lane") or y["key"]) == lane)
    if cur_n < wl:
        return cand["allowed"], True
    if not cand.get("gpar_empty") or cand.get("hold") or cand["ngpu"] <= 0:
        return None, False
    em = _P.idle_gpu_cards(S_probe, cand["allowed"], min_cards=2)
    return (em, True) if len(em) >= cand["ngpu"] else (None, False)


def _util_gate_mode(r, jobs):
    """与真放行 par_gate 同口径的推演 UTIL_FULL 门控模式：仅并行加行或 cap_new 启卡满拦截（#920）。"""
    if r.get("hold") or (r.get("ngpu") or 0) <= 0:
        return False
    if r.get("cap_new"):
        return True
    if (r.get("par") or 1) <= 1:
        return False
    lk = r.get("lane") or r.get("key")
    n = sum(1 for y in jobs if not y.get("hold") and not y.get("vrel") and (y.get("lane") or y.get("key")) == lk and y.get("gpus"))
    if n <= 0:
        return False
    return "prefer" if n < (r.get("par_lvl") or 0) else True


def _iint(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _rel_t1(y):
    """推演资源释放时刻：优先真实 t1，无真实 t1 时取有限的推演统计兜底 est_t1（#920）。"""
    t1 = y.get("t1")
    if t1 is not None:
        return t1
    et = y.get("est_t1")
    return float(et) if _fin(et) else None


def _call_durk(fn, k, model=None):
    """调用 durk 函数：支持目标机型号 model，兼容单参测试桩（#920）。"""
    return fn(k, model) if getattr(fn, "_has_model", False) else fn(k)


def _cap_sub(code):
    """将 place 受阻 code 映射为静态容量归因子类（#920）。"""
    if code in ("ram", "ram_est", "nofit_ram"):
        return "ram"
    if code in ("cpu", "cpu_est", "nofit_cpu"):
        return "cpu"
    if code in ("vram", "nofit_vram", "mps_busy"):
        return "vram"
    if code == "tag":
        return "tag"
    if code == "card_cap":
        return "card_cap"
    return None


def uwin_stale_card_cap(uwin_samples, init_jobs, now, recent_end=None):
    """判定处于 ufull 吃满态的卡是否属于「前任重任务刚退出的 uwin 滑窗残影」（#877）：
    卡上无在跑非占位 GPU 任务，或 uwin 近 UTIL_WIN_S 存在早于参考分界时刻 ref_t
    （当前在跑任务最早 t0 与该卡近 UTIL_WIN_S 内本机已结束非占位 GPU 任务最近 t1 的较大者）的前任样本，
    且 ref_t 之后样本不足 3 个或均值低于 UTIL_FULL_CLEAR 时，判定为滑窗残影（按 GPAR_TRANSIENT_S 解除）。"""
    if not init_jobs:
        return True
    t0s = [float(y["t0"]) for y in init_jobs if isinstance(y.get("t0"), (int, float)) and not isinstance(y.get("t0"), bool)]
    cut = now - _C.UTIL_WIN_S
    has_re = isinstance(recent_end, (int, float)) and not isinstance(recent_end, bool) and float(recent_end) > cut
    if not t0s and not has_re:
        return False
    ref_t = max(min(t0s), float(recent_end)) if (t0s and has_re) else (float(recent_end) if has_re else min(t0s))
    before = False
    after = []
    for ts, val in uwin_samples or ():
        if ts < cut:
            continue
        if ts < ref_t - 1e-6:
            before = True
        else:
            after.append(float(val))
    if not before:
        return False
    return len(after) < 3 or (sum(after) / len(after)) < _C.UTIL_FULL_CLEAR


def _init_card_cap(jobs, card_cap, card_cap_until, now, limit=None):
    """初始化 card_cap 初始在跑标记与单车道归属（simulate 与 _RoomHost 唯一实现，#877/#920）。"""
    lanes, until = {}, dict(card_cap_until or {})
    if not card_cap:
        return lanes, until
    seen = set()
    for ci, y in enumerate(jobs if limit is None else jobs[:limit]):
        if y.get("hold") or y.get("vrel"):
            continue
        yl, hit = y.get("lane") or y["key"], False
        for u in y.get("gpus") or ():
            if u in card_cap:
                hit = True
                seen.add(u)
                lanes.setdefault(u, set()).add(yl)
        if hit:
            y["_cc_init"] = ci
    for u in card_cap:
        if u not in seen and u not in until:
            until[u] = now + _C.GPAR_TRANSIENT_S
    return lanes, until


def _eff_card_cap(jobs, card_cap, cap_until, cap_init_lanes, cur_t):
    """计算时刻 cur_t 生效的 card_cap 与单车道归属（simulate 与 _RoomHost 唯一实现，#877/#920）。"""
    if not card_cap:
        return None, None
    live_u = {u for y in jobs if "_cc_init" in y and not y.get("vrel") for u in (y.get("gpus") or ()) if u in card_cap}
    eff, clanes = {}, {}
    for u, v in card_cap.items():
        cu = cap_until.get(u)
        if cu is not None:
            if cur_t < cu:
                eff[u], clanes[u] = v, None
            continue
        if u in live_u:
            eff[u], clanes[u] = v, None
        else:
            il = cap_init_lanes.get(u)
            if il and len(il) == 1:
                eff[u], clanes[u] = v, il
    return (eff or None), (clanes or None)


def card_cap_allowed(r, S, card_cap, *, cap_lanes=None):
    """推演里按卡级满载并发容量（card_cap：{gpu_uuid: 满载基线任务数}）校验并行清单要卡加行与跨机新建独立车道请求 r（#308/#569/#877）。
    cap_lanes（可选，{gpu_uuid: 受限车道集合或 None}）：某张满载卡上初始吃满任务全部清空后，
    若仅单车道自吃满则只保留对该车道自身约束、对其余车道与 cap_new 自动解除；None 表示该卡对所有车道生效。
    返回 (生效的 allowed 卡号列表或 None, 是否放行 True/False)。"""
    if not card_cap or r.get("hold") or r["ngpu"] <= 0:
        return r["allowed"], True
    new_lane = bool(r.get("cap_new"))
    lane = r.get("lane") or r["key"]
    if cap_lanes:
        eff_cap = {u: v for u, v in card_cap.items()
                   if u not in cap_lanes or cap_lanes[u] is None or (not new_lane and lane in cap_lanes[u])}
    else:
        eff_cap = card_cap
    if not eff_cap:
        return r["allowed"], True
    cap_new_gpus = {u for y in S["jobs"] if not y["hold"] and not y.get("vrel") and y.get("cap_new") for u in y["gpus"]}
    lane_gpu_n = sum(1 for y in S["jobs"] if not y["hold"] and not y.get("vrel") and (y.get("lane") or y["key"]) == lane and y["gpus"])
    is_par_add = (r.get("par") or 1) > 1 and lane_gpu_n > 0
    if not new_lane and not is_par_add and not cap_new_gpus:
        return r["allowed"], True
    card_n = {}
    for y in S["jobs"]:
        if not y["hold"] and not y.get("vrel"):
            for u in y["gpus"]:
                card_n[u] = card_n.get(u, 0) + 1
    if new_lane or is_par_add:
        avail = [c["i"] for c in S["cards"]
                 if (r["allowed"] is None or c["i"] in r["allowed"])
                 and (c["uuid"] not in eff_cap or card_n.get(c["uuid"], 0) < eff_cap[c["uuid"]])]
    else:
        avail = [c["i"] for c in S["cards"]
                 if (r["allowed"] is None or c["i"] in r["allowed"])
                 and (c["uuid"] not in cap_new_gpus or c["uuid"] not in eff_cap or card_n.get(c["uuid"], 0) < eff_cap[c["uuid"]])]
    if len(avail) >= r["ngpu"]:
        return avail, True
    if is_par_add and not new_lane and lane_gpu_n < (r.get("par_lvl") or 0):
        return r["allowed"], True
    return None, False


def _stuck_reason(k, never, blocked, gang, on_dep, project, dep_keys, *,
                  ends=None, dead=(), dead_deps=(), horizon_end=None, ext_unk=False, gang_why=None, fallback=None):
    """推演（simulate 与 backlog_sched 共用）未排完车道的停滞原因归因与 on_dep 标记。"""
    if on_dep is not None and (never["hold"] if never else blocked or gang):
        on_dep[k] = (never or blocked or gang)["name"]
    if never:
        return "前面的占位任务不知道何时放行" if never["hold"] else "前面的 %s 不知道要跑多久（没估时也没有同类历史）" % never["name"]
    if blocked:
        if ends is not None or dead or dead_deps:
            failed, unknown, late = _DP.dep_blocked(dep_keys, ends, dead, dead_deps=dead_deps, horizon_end=horizon_end)
            if failed and unknown:
                return "%s 等的 %s 跑失败了，另有 %s 跑不成或不知道何时跑完" % (
                    blocked["name"], _DP.dep_names(failed, project), _DP.dep_names(unknown, project))
            if failed:
                return "%s 等的 %s 跑失败了" % (blocked["name"], _DP.dep_names(failed, project))
            if unknown:
                return "%s 等的 %s 跑不成或不知道何时跑完" % (blocked["name"], _DP.dep_names(unknown, project))
            if late:
                return "%s 等的 %s 推演视界内跑不完" % (blocked["name"], _DP.dep_names(late, project))
            if (project, blocked["name"]) in (dead_deps or ()):
                return "%s 陷入依赖成环，不会放行" % blocked["name"]
        if dep_keys:
            return "%s 等的 %s 跑不成或不知道何时跑完" % (blocked["name"], _DP.dep_names(dep_keys, project))
        return fallback or ("%s 前置依赖未就绪，跑不成或不知道何时跑完" % blocked["name"])
    if gang_why and gang:
        return gang_why
    if ext_unk:
        return "共享清单在池内别的主机上认领着的行不知道何时跑完（所在主机失联或推演不出），占满了全池并行数"
    if gang:
        return "%s 是成组 %s 的，同组还排不上（凑不齐、成环，或别的主机上的成员说不出何时能放行）" % (gang["name"], gang["gang"])
    return fallback


def _sim_dead_deps(queues, ends, dead, dead_deps):
    """推演（simulate 与 backlog_sched 共用）获取固有不可自愈死依赖任务集合（#870）：
    - 若调用方已显式传入 dead_deps（如 Worker.forecast 透传 self.dead_deps），直接复用、零重复计算；
    - 否则若存在 par > 1 队列且存在已失败集 dead 或依赖边，调用唯一 deps.dead_dep_closure() 推导传递闭包。"""
    if dead_deps is not None:
        return set(dead_deps)
    if not any((q.get("par") or 1) > 1 for q in queues or ()):
        return set()
    has_dep = bool(dead) or any(x.get("deps") or x.get("deps_any") for q in queues or () for x in q.get("jobs") or ())
    if not has_dep:
        return set()
    dep_idx = {k: "done" for k, v in (ends or {}).items() if v == 0}
    for k in dead or ():
        dep_idx[k] = "failed"
    lanes_in, active = [], set()
    for q in queues or ():
        proj = q.get("project")
        jnames, dmap, any_map = [], {}, {}
        for x in q.get("jobs") or ():
            nm = x["name"]
            jnames.append(nm)
            k = (proj, nm)
            active.add(k)
            dep_idx[k] = "pending"
            dk = _DP.dep_keys(x, proj)
            if dk:
                dmap[nm] = [[p, n] for p, n, _ in dk]
                hard_set = {(p, n) for p, n, a in dk if not a}
                any_only = [[p, n] for p, n, a in dk if a and (p, n) not in hard_set]
                if any_only:
                    any_map[nm] = any_only
        if jnames:
            lanes_in.append((proj, jnames, dmap, any_map, q.get("par") or 1))
    return set(_DP.dead_dep_closure(dep_idx, lanes_in, dep_where=active))


def _fluid_dep_targets(lanes):
    """收集所有待排车道显式依赖引用的目标 (project, name) 集合（防止流体跳过下游等待目标，#920）。"""
    out = set()
    for q in lanes or ():
        proj = q.get("project")
        for x in list(q.get("_priv_dep_rows") or ()) + list(q.get("jobs") or ()):
            for dp, dn, _ in _DP.dep_keys(x, proj):
                out.add((dp, dn))
    return out


def _fluid_job_ok(r, proj, dep_targets, live_ram=None, has_waiter=False):
    """单行是否满足远景流体推进全部安全护栏（非占位/非成组/无依赖/非依赖目标/有限正时长/无稳态回收，#920）。"""
    if has_waiter or r.get("hold") or r.get("gang") or r.get("deps") or r.get("deps_any") or r.get("v_tail"):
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
        round(float(r.get("cpus") or 0.0), 3), r.get("cpu_src"),
        r.get("excl"), bool(r.get("share_gpu")), r.get("tag"),
        round(float(r.get("dur") or 0.0), 4),
        None if r.get("cut") is None else round(float(r["cut"]), 4),
        None if r.get("util") is None else round(float(r["util"]), 2), cr_r,
        _fluid_dk_sig(r, models=models, cache=cache, sig_memo=sig_memo), al, bool(par_gate),
    )


def _apply_sim_gates(x, S, t, *, lane_n=None, card_cap=None, cap_until=None, cap_init_lanes=None,
                     check_gpar=False, check_wpar=False):
    """推演准入前门控唯一实现（gpar / wpar 空卡限流 / card_cap / UTIL_FULL 吃满门控，#922）：
    供 _SimRunner._check_dyn、_SimRunner._place、_RoomHost.place、_BacklogRunner._fit._chk_dyn、_fluid_probe_host 共用。
    通过返回 (已收窄 allowed 与标注 _util_gate 的请求, None, None)；被拦返回 (None, sub_code, why_text)。"""
    xr = x
    if check_gpar and xr.get("gpar") and (xr.get("ngpu") or 0) > 0:
        ln = sum(1 for y in S["jobs"] if (y.get("lane") or y["key"]) == (xr.get("lane") or xr["key"])) if lane_n is None else lane_n
        if ln >= xr["gpar"]:
            return None, "card_cap", "并行清单的门槛此刻不给加要卡的行（卡吃满）"
    if check_wpar:
        w_al, w_ok = _dyn_wpar_allowed(xr, S, lane_n)
        if not w_ok:
            return None, "cpu", "容器在限流：先减线程，不在这台多开车道"
        if w_al != xr.get("allowed"):
            xr = dict(xr, allowed=w_al)
    if card_cap:
        ec, cl = _eff_card_cap(S["jobs"], card_cap, cap_until or {}, cap_init_lanes or {}, t)
        eff_al, ok = card_cap_allowed(xr, S, ec, cap_lanes=cl)
        if not ok:
            why = ("各卡已吃满，暂不新建并发车道" if xr.get("cap_new") or (xr.get("par") or 1) <= 1
                   else "并行清单的门槛此刻不给加要卡的行（卡吃满）")
            return None, "card_cap", why
        if eff_al != xr.get("allowed"):
            xr = dict(xr, allowed=eff_al)
    ug = _util_gate_mode(xr, S["jobs"])
    if ug:
        xr = dict(xr, _util_gate=ug)
    return xr, None, None


def _cut_bar_retry(rx, S, t, cs, *, cut_u=None, bar_u=None, model=None, cache=None, clear_ghold=False):
    """推演选卡后 cut / 预约屏障的同卡拼入 PS 复核与逐卡剔除重放唯一实现（#922）：
    供 _SimRunner._place、_RoomHost.place 与 _RoomHost.ready_at 共用。
    返回 (cs, d_t, c_t, fail_code, fail_why, fail_res)；满足约束时 fail_code 为 None，失败时 fail_why 永不为 None。"""
    rx_t, hit_bar, last_why, last_res = rx, False, None, False
    while cs is not None:
        _check_budget()
        d_t, c_t = _dur_cut_on(rx_t, S, cs, model=model, cache=cache)
        bad_cut = bool(cut_u and not rx_t["hold"] and (
            _P.cut_block(t, cut_u, c_t)
            or _ps_would_exceed(rx_t, cs, S["jobs"], t, cut_u[0], model=model, cache=cache)
        ))
        limit = _CR.backfill_limit(S["holds"], rx_t, cs, t, bar_u)
        bad_bar = bool(not bad_cut and limit is not None and (
            not _S.fits_before(t, d_t, limit)
            or _ps_would_exceed(rx_t, cs, S["jobs"], t, limit, model=model, cache=cache)
        ))
        if not bad_cut and not bad_bar:
            return cs, d_t, c_t, None, None, False
        hit_bar = hit_bar or bad_bar
        if clear_ghold:
            S["gholds"].pop(rx["key"], None)
        rem_al = _exclude_cards(rx_t, S, cs)
        if rem_al is None:
            if hit_bar:
                break
            why = _S.why_of(S, "cut")
            S["code"] = "cut"
            return None, None, None, "cut", why, False
        rx_t = dict(rx_t, allowed=rem_al)
        cs, last_why, last_res = _S.place(rx_t, S, t)
    if hit_bar and (cs is not None or bar_u is not None):
        S["code"] = "bar_ps"
        return None, None, None, "bar_ps", "让位：同卡拼入会拖过预约屏障", False
    fcode = S.get("code")
    fwhy = last_why or (_S.why_of(S, fcode) if fcode else "原因不明")
    return None, None, None, fcode, fwhy, bool(last_res)


def _fluid_probe_host(S_base, persist_jobs, sample_x, t, max_par, *, model=None, card_cap=None,
                      cap_until=None, cap_init_lanes=None, ps_cache=None, hw_vram=None):
    """复用唯一 place / _apply_sim_gates / _ps_factor 探针测算单机稳态物理槽位与 PS 耗时（#920/#922）。"""
    S_p = dict(S_base, jobs=list(persist_jobs), holds={}, gholds={}, gpu_cpu_dyn=0.0)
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
        d1, c1, _ = _ps_dur_info(sample_x["durk"], 1, model, sample_x.get("dur"), sample_x.get("cut"), ps_cache, fallback_cr=sample_x.get("c_ref", 1.0))
    else:
        d1, c1 = sample_x.get("dur"), _S.cut_min(sample_x)
    d_base_s = float(d1) * 60.0 if (_fin(d1) and float(d1) > 0.0) else float(sample_x["dur"]) * 60.0
    c_base_s = float(c1) * 60.0 if (_fin(c1) and float(c1) > 0.0) else d_base_s * _C.DUR_MARGIN
    slots, inv_sum, max_cut_s = [], 0.0, 0.0
    for yj, cs in placed:
        f_ps = _ps_factor(yj, S_p["jobs"], model=model, cache=ps_cache)
        dur_s = d_base_s * float(f_ps)
        cut_s = c_base_s * max(1.0, float(f_ps))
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


def _resume_at(snapshot, lane, now):
    """模拟时间轴上的解禁事件。无限期不产生可放行时刻，实际放行仍须重新准入。"""
    rules = snapshot.get("target_pause")
    if rules:
        hit = _P.target_pause_hit(rules, lane["project"], now, lane.get("shared"))
        if hit:
            # 状态按整数秒输出，不能四舍五入到实际解除之前。
            return math.ceil(hit["until"]) if hit.get("until") else float("inf")
    return now


class _SimRunner:
    """单机混合推演状态机（近景精确 DES + 远景流体批聚合，#920）。"""

    def __init__(self, now, snap, queues, focus, cut=None, horizon=None, pol=None, use=None, ends=None, dead=(),
                 on_dep=None, gangs=None, first=None, card_cap=None, owner_extra=None, book=None, cuse=None,
                 peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None,
                 card_cap_until=None, reasons=None, live_out=None, _ext_adj=None, ext_reg=None, keep_owner=False, prev_place=None):
        self.now, self.snap, self.queues, self.focus, self.cut = now, snap, queues, focus, cut
        self.prev_place = prev_place or {}
        self.resume = {q["key"]: _resume_at(snap, q, now) for q in queues} if snap.get("target_pause") else {}
        self.horizon = _C.FORECAST_S if horizon is None else horizon
        self.pol = pol or _C.POLICY
        self.use0, self.ends, self.dead = use or {}, dict(ends or {}), dead
        self.on_dep, self.gangs, self.first = on_dep, gangs or {}, first
        self.card_cap, self.owner_extra, self.keep_owner, self.book = card_cap, owner_extra, keep_owner, book
        self.cuse0 = None if cuse is None else dict(cuse)
        self.pruns, self.pwait = list(peer_runs or ()), set(peer_wait or ())
        self.reasons, self.live_out, self._ext_adj = reasons, live_out, _ext_adj
        S = self.S = sim_snapshot(snap, cut, self.gangs, first, owner_extra=owner_extra, keep_owner=keep_owner)
        if ext_reg is not None:
            nr = _norm_ext_reg(ext_reg)
            if nr:
                S["_ext_reg"] = nr
            else:
                S.pop("_ext_reg", None)
        S["sim_util_gate"] = True
        if not isinstance(S.get("ufull_init"), dict):
            _init_ufull(S, S["jobs"], S.get("ufull") or S.get("ufull_init"))
        self.cap_init_lanes, self.cap_until = _init_card_cap(S["jobs"], card_cap, card_cap_until, now)
        self.sim_live_ram = (dict(live_ram) if live_ram is not None
                             else _S.live_ram_peaks(S["jobs"], now=now,
                                                    mem={"oom_kill": S.get("oom_kill")} if S.get("oom_kill") is not None else None,
                                                    skip_local=bool(S.get("ram_oom_cool")) or _S.ram_in_oom_cool(S, now)))
        self.dset = _sim_dead_deps(queues, self.ends, dead, dead_deps)
        self.out, self.freed, self.last, self.blocked, self.dead_blocked, self.late_blocked = [], [], {}, {}, {}, {}
        self.gstuck, self.stuck_res = {}, {}
        self.put = {q["key"]: set() for q in queues}
        self.row_since = {q["key"]: {} for q in queues}
        self.base_rs_map = {q["key"]: dict(q["row_since"]) if isinstance(q.get("row_since"), dict) else None for q in queues}
        self.init_done = False
        self.dead_idx = {q["key"]: {i for i, x in enumerate(q["jobs"]) if (q.get("par") or 1) > 1 and (q["project"], x["name"]) in self.dset} for q in queues}
        self.init_unk_n = sum(1 for y in S["jobs"] if not y.get("hold") and y.get("est_end"))
        self.init_ext_n = max(int(S.get("ext_n") or 0), 1 if (S.get("_ext_reg") and S["_ext_reg"][4]) else 0)
        self.r_wait, self.r_caps, self.r_fair, self.r_cut = set(), {}, {}, set()
        self.ps_cache, self.ends_at, self.smemo = {}, [], {}
        self.sim_uacc = _S.DecayAcc(self.pol["hl"], now)
        self.sim_cacc = _S.DecayAcc(self.pol["hl"], now) if self.cuse0 is not None else None
        self.dep_targets = _fluid_dep_targets(queues)
        self.fl_sig_memo, self.fl_seg, self.fl_fail = {}, {}, None
        self.t, self.prev_t, self.prev_contended = now, now, False
        self.push_fn, self.rest, self.first_tick = None, (), True
        self._init_live_jobs()

    def _init_live_jobs(self):
        S, now, live_out, _ext_adj = self.S, self.now, self.live_out, self._ext_adj
        for y in S["jobs"]:
            if not y["hold"] and y.get("project") and "gpu_s" in (y.get("use") or {}) and now > y["t0"]:
                # 已跑段只结一次，后续推演按当前份额从 now 起算，不改用于估时的原开跑时刻。
                past = next(_S.run_parts(_S.run_row(y, y["cards"], now, now)))
                self.sim_uacc.add(*past, now)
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

    def _cur_active_runs(self):
        return [(y["project"], y["cards"]) for y in self.S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0] + self.pruns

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
        live_rows = [[y["project"], y["cards"], y.get("_charge_t", y["t0"]), _rel_t1(y)]
                     for y in self.S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0]
        if live_rows:
            for p, v in _S.usage(live_rows, t, pol["hl"], default_min=_C.DEFAULT_CHARGE_MIN).items():
                u[p] = u.get(p, 0.0) + v
        return u

    def _cused(self, cur_contended):
        t, pol = self.t, self.pol
        d = 0.5 ** ((t - self.now) / pol["hl"])
        cu = {p: v * d for p, v in self.cuse0.items()}
        for p, v in self.sim_cacc.value(t).items():
            cu[p] = cu.get(p, 0.0) + v
        if cur_contended:
            fut = [(y["project"], y["cards"], max(y["t0"], t), _rel_t1(y), [])
                   for y in self.S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0 and (_rel_t1(y) is None or _rel_t1(y) > t)]
            fut += [(row[0], row[1], max(row[2], t), row[3], [])
                    for row in self.pruns if len(row) >= 4 and row[0] and row[1] > 0 and (row[3] is None or row[3] > t)]
            if fut:
                cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
        return cu

    def _shadow(self, r):
        t = self.t
        c = self.smemo.get((r["key"], r["name"]))
        if RESERVE_REUSE and c is not None and (c[0] is None or (t <= c[0] and all(e is not None and e <= c[0] for e in self.ends_at[c[1]:]))):
            return c[0]
        q = {"key": r["key"], "kind": r["kind"], "project": r["project"], "allowed": r["allowed"], "since": r["since"],
             "jobs": [dict(r, gang=None, lane=None, wpar_lim=None, gpar_empty=False)]}
        o, _ = simulate(t, self.S, [q], self.focus, self.cut, self.now + self.horizon - t, self.pol,
                        ends=self.ends, dead=self.dead, owner_extra=self.owner_extra, keep_owner=self.keep_owner)
        u = o[0]["t0"] if o else None
        self.smemo[(r["key"], r["name"])] = (u, len(self.ends_at))
        return u

    def _sync_ps_sim(self, y, new_t1, new_vrel_t):
        _ps_apply_t1(y, new_t1, new_vrel_t, self.ends, ends_at=self.ends_at, live_out=self.live_out)
        self.smemo.clear()
        if self.push_fn is not None:
            for ts_p in (new_t1, new_vrel_t):
                if ts_p is not None and ts_p > self.t:
                    self.push_fn(ts_p)

    def _launch(self, r, cs):
        S, t, ends, dead, book = self.S, self.t, self.ends, self.dead, self.book
        d = dur_on(r, S, cs, cache=self.ps_cache)
        e = {"key": r["key"], "lane": r["lane"], "_i": r["_i"], "name": r["name"], "project": r["project"], "t0": t,
             "gpus": [c["uuid"] for c in cs],
             "t1": _DP.dep_end(_DP.dep_keys(r), t, ends, dead) if r["hold"] and _DP.dep_keys(r) else t + d * 60 if d is not None else None,
             "after": [f for f in self.freed][:3] if t > r["since"] else [], **({"gang": r["gang"]} if r.get("gang") else {})}
        ends[(r["project"], r["name"])] = e["t1"]
        yj = dict(e, **_S.acct_job(r, cs, t, e["t1"], S["cpu_cap"], _S.snap_ngpus(S)),
                  **({"cap_new": True} if r.get("cap_new") else {}),
                  **_ps_job_meta(r))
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
        self.put[r["lane"]].add(r["_i"])
        _ps_launch_hook(yj, r, cs, S["jobs"], t, e["t1"], None, self.ps_cache, self._sync_ps_sim)
        if book is not None and yj.get("_ps"):
            yj["_book"]["_ps_d0"] = float(yj["_ps"][2])
        adj = self._ext_adj.get((r["key"], r["name"])) if self._ext_adj else None
        if adj and adj[0] is not None and adj[0] > t and not r["hold"]:
            e["t1"] = yj["t1"] = self.ends_at[yj["_ea_i"]] = ends[(r["project"], r["name"])] = adj[0]
            if adj[1] is not None and yj.get("reclaim"):
                for ev in yj["reclaim"]:
                    if ev[1] == "vram":
                        ev[0] = adj[1]
                        break
            yj.pop("_ps", None)
        if self.push_fn is not None:
            for ts_p in ([e["t1"]] if e["t1"] is not None else []) + [ev[0] for ev in (yj.get("reclaim") or ())]:
                self.push_fn(ts_p)

    def _eff_card_cap(self, S_probe, cur_t):
        return _eff_card_cap(S_probe["jobs"], self.card_cap, self.cap_until, self.cap_init_lanes, cur_t)

    def _check_dyn(self, cand, S_probe):
        rp = S_probe.get("_ext_reg")
        if rp and rp[4] and self.t < rp[0]:
            return None
        xr, _, _ = _apply_sim_gates(cand, S_probe, self.t, card_cap=self.card_cap,
                                    cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes,
                                    check_gpar=True, check_wpar=True)
        return xr

    def _wait_for_cards(self, r, cs, pref):
        """无其他车道争用时，在副本上试放一次。到释放事件仍须重新走 admit。"""
        S, t = self.S, self.t
        if (len(self.queues) != 1 or self.gangs or S["holds"] or S["gholds"] or S.get("cut")
                or r.get("_bar_until") is not None or tuple(c["i"] for c in cs) == pref[1]):
            return False
        at = _sticky_release(S, pref[1], t, min(pref[2], self.now + self.horizon))
        if at is None or any(x["ngpu"] != r["ngpu"] or x["dur"] != r["dur"] for x in self.rest):
            return False
        duration = dur_on(r, S, cs, cache=self.ps_cache)
        if duration is None or at >= t + duration * 60:
            return False
        probe = dict(S, holds={}, gholds={}, jobs=[_S.reclaimed_job(y, at) for y in S["jobs"]
                                                 if (end := _rel_t1(y)) is None or end > at])
        rx, _, _ = _apply_sim_gates(r, probe, at, card_cap=self.card_cap, cap_until=self.cap_until,
                                    cap_init_lanes=self.cap_init_lanes, check_gpar=True, check_wpar=True)
        if rx is None:
            return False
        cards = _S.place(_prefer_cards(rx, pref[1], probe, self.ps_cache), probe, at)[0]
        if not cards or tuple(c["i"] for c in cards) != pref[1]:
            return False
        later = dur_on(r, probe, cards, cache=self.ps_cache)
        return later is not None and later <= duration

    def _place(self, r):
        _check_budget()
        if self.deferred:
            return _S.SKIP
        S, t, lk, reasons = self.S, self.t, r["lane"], self.reasons
        rp = S.get("_ext_reg")
        if rp and rp[4] and t < rp[0]:
            if reasons is not None:
                self.r_wait.add(lk)
            self.stuck_res[lk] = True
            return "借来的主机：对方超出预留，暂不放行", False
        rx, sub_g, why_g = _apply_sim_gates(r, S, t, card_cap=self.card_cap,
                                            cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes,
                                            check_gpar=True, check_wpar=True)
        if rx is None:
            if reasons is not None:
                self.r_wait.add(lk)
                if sub_g:
                    cc = self.r_caps.setdefault(lk, {})
                    cc[sub_g] = cc.get(sub_g, 0) + 1
            return why_g, False
        pref = _near_place(self.prev_place.get((r["project"], r["name"])), r, self.now, t) if self.prev_place else None
        if pref and pref[0] is None:
            rx = _prefer_cards(rx, pref[1], S, self.ps_cache)
        S["gpu_cpu_dyn"] = _S.gpu_dyn_reserve(S, self.rest, t, check=self._check_dyn) if _S.job_ngpu(r) == 0 else 0.0
        try:
            cs, why, res = _S.place(rx, S, t)
            cut_u, bar_u = S.get("cut"), r.get("_bar_until")
            if cs is not None and (cut_u or bar_u is not None or _CR.active(S["holds"], t)) and not rx["hold"]:
                cs, _, _, fcode, fwhy, fres = _cut_bar_retry(rx, S, t, cs, cut_u=cut_u, bar_u=bar_u,
                                                             cache=self.ps_cache, clear_ghold=True)
                if cs is None:
                    why, res = fwhy, fres
                    if fcode:
                        S["code"] = fcode
        finally:
            S["gpu_cpu_dyn"] = 0.0
        r["code"] = S["code"]
        self.gstuck.pop(lk, None)
        if cs is not None:
            if pref and pref[0] is None and self._wait_for_cards(r, cs, pref):
                self.deferred = True
                return _S.SKIP
            if reasons is not None and t > r["since"]:
                self.r_wait.add(lk)
            result = self._launch(r, cs)
            if result is None:
                _CR.take(S["holds"], r, t)
            return result
        if reasons is not None:
            self.r_wait.add(lk)
            if S["code"] == "cut":
                self.r_cut.add(lk)
            else:
                sub = _cap_sub(S["code"])
                if sub:
                    cc = self.r_caps.setdefault(lk, {})
                    cc[sub] = cc.get(sub, 0) + 1
        self.stuck_res[lk] = res
        if S["code"] == "gang_unk":
            self.gstuck[lk] = r
        return why, res

    def _release_done(self, cur_t):
        S = self.S
        self.freed = []
        ch_r, vrel_u = _S.apply_reclaims(S["jobs"], cur_t)
        if ch_r:
            self.smemo.clear()
        if vrel_u:
            for y in S["jobs"]:
                if y.get("vrel") and y["cards"] and y["project"]:
                    self.sim_uacc.add(y["project"], y["cards"], y.get("_charge_t", y["t0"]), y["vrel"], cur_t)
                    y["cards"] = 0.0
        dirty = set(vrel_u)
        while True:
            _check_budget()
            done = [y for y in S["jobs"] if _rel_t1(y) is not None and _rel_t1(y) <= cur_t]
            if done:
                for y in done:
                    rt1 = _rel_t1(y)
                    if not y["hold"] and y["project"] and y["cards"] > 0 and rt1 is not None and rt1 > y["t0"]:
                        self.sim_uacc.add(y["project"], y["cards"], y.get("_charge_t", y["t0"]), rt1, cur_t)
                S["jobs"] = [y for y in S["jobs"] if not (_rel_t1(y) is not None and _rel_t1(y) <= cur_t)]
                self.freed.extend([y["project"], y["name"]] for y in done if not y["hold"])
                dirty |= {u for y in done if not y["hold"] for u in y["gpus"]}
            if not dirty:
                break
            d_now, dirty = dirty, set()
            _ps_recalc(S["jobs"], cur_t, d_now, cache=self.ps_cache, on_update=self._sync_ps_sim)

    def _advance_clock(self, cur_t):
        self.t = cur_t
        if self.first_tick:
            self.first_tick = False
        else:
            if self.cuse0 is not None and self.prev_contended and cur_t > self.prev_t:
                pt = self.prev_t
                for y in self.S["jobs"]:
                    if y["hold"] or not y["project"] or y["cards"] <= 0:
                        continue
                    rt1 = _rel_t1(y)
                    e = cur_t if rt1 is None else min(cur_t, rt1)
                    if e > pt:
                        self.sim_cacc.add(y["project"], y["cards"], pt, e, cur_t)
                for row in self.pruns:
                    p, n, a, b = row[:4]
                    if not p or n <= 0:
                        continue
                    s0 = max(pt, a)
                    e = cur_t if b is None else min(cur_t, b)
                    if e > s0:
                        self.sim_cacc.add(p, n, s0, e, cur_t)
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
            has_live = len(self.put[k]) + len(self.dead_idx[k]) < len(q["jobs"])
            if gu is not None and t < gu and (q.get("wpar") or q.get("gpar") or q.get("gpar_empty")) and has_live:
                push(gu)
            xb = sum(1 for e in q.get("ext") or () if e is None or e > t)
            if has_live:
                for e in q.get("ext") or ():
                    if e is not None and e > t:
                        push(e)
            rem = [i for i in range(len(q["jobs"])) if i not in self.put[k]]
            win_par = par_q if (eff_gpar_empty and eff_wpar is not None) else (eff_wpar or par_q)
            win, first_dead = _Q.pick_window_indices(rem, q["jobs"], q["project"], par_q, win_par - busy.get(k, 0) - xb, self.dset)
            if first_dead is not None and k not in self.dead_blocked:
                self.dead_blocked[k] = dict(q["jobs"][first_dead], project=q["project"])
            if win:
                self.blocked.pop(k, None)
                self.late_blocked.pop(k, None)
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
                r = dict(r_job, key=_Q.run_key(q, r_job["name"]), lane=k, _i=i, kind=q["kind"], project=q["project"],
                         since=rs, allowed=eff_allowed, par=q.get("par") or 1, par_lvl=q.get("par_lvl") or 0, gpar=eff_gpar,
                         wpar_lim=eff_wpar if (eff_gpar_empty and eff_wpar is not None) else None,
                         gpar_empty=bool(eff_gpar_empty and eff_wpar is not None),
                         **({"cap_new": True} if q.get("cap_new") else {}))
                r["charge"] = _S.charge_hours(r["cards"], r["dur"])
                d = _DP.dep_end(_DP.dep_keys(r), rs, self.ends, self.dead) if _DP.dep_keys(r) else None
                if _DP.dep_keys(r) and d is None:
                    self.blocked.setdefault(k, r)
                elif d is not None and d > t:
                    if d > self.now + self.horizon:
                        self.late_blocked.setdefault(k, r)
                    push(d)
                else:
                    if d is not None:
                        self.row_since[k][i] = r["since"] = max(rs, d)
                    reqs.append(r)
        self.init_done = True
        return reqs

    def _tick(self, cur_t, push):
        self.push_fn = push
        self.deferred = False
        self._advance_clock(cur_t)
        S, t = self.S, self.t
        while True:
            _check_budget()
            reqs = self._collect_reqs(push)
            if S["holds"]:
                for k in S["holds"].keys() - {r["key"] for r in reqs if not r.get("no_hold")}:
                    h = S["holds"][k]
                    if not h.get("crash") or h["until"] <= t:
                        del S["holds"][k]
            if self.cuse0 is not None:
                cur_contended = self._is_contended_at(t, reqs)
                rej = _S.admit(reqs, self.focus, self.pol, self._used(), t, self._place, self._shadow,
                               before=lambda r, rest: setattr(self, "rest", rest),
                               cuse=self._cused(cur_contended), contended=cur_contended, holds=S["holds"])
            else:
                rej = _S.admit(reqs, self.focus, self.pol, self._used(), t, self._place, self._shadow,
                               before=lambda r, rest: setattr(self, "rest", rest), holds=S["holds"])
            self.last.update({r["lane"]: why for r, why, _ in rej})
            if self.reasons is not None and rej:
                cont_r = cur_contended if self.cuse0 is not None else self._is_contended_at(t, reqs)
                if cont_r:
                    for r, _, pos in rej:
                        if (pos or {}).get("n", 1) > 1 or (pos or {}).get("behind"):
                            self.r_fair[r["lane"]] = self.r_fair.get(r["lane"], 0) + 1
            S["gholds"] = {k: h for k, h in S["gholds"].items() if h["seen"] >= t}
            for _gk, g in sorted(self.gangs.items()):
                loc = sorted(g["local"])
                hs = [S["gholds"].get(k) for k, _ in loc]
                if not loc or any(h is None or h["name"] != n for h, (_, n) in zip(hs, loc)):
                    continue
                if g["at"] <= t:
                    for h in hs:
                        del S["gholds"][h["key"]]
                        self._launch(h["x"], h["cards"])
                else:
                    push(g["at"])
            if not any(len(self.put[q["key"]]) + len(self.dead_idx[q["key"]]) < len(q["jobs"]) for q in self.queues) and not _ps_needs_clock(S["jobs"], t):
                return False
            if self.cap_until:
                for cu in self.cap_until.values():
                    if cu > t:
                        push(cu)
            if not any(_rel_t1(y) is not None and _rel_t1(y) <= t for y in S["jobs"]):
                if self.cuse0 is not None:
                    self.prev_contended = self._is_contended_at(t, [r for r, _, _ in rej])
                tj = None if self.deferred else self._try_fluid_sim(rej, push)
                return tj if tj is not None else True
            self._release_done(t)

    def _fluid_collect_sim(self, rej_list):
        t, S, pol = self.t, self.S, self.pol
        if (not FLUID_ENABLED or t - self.now < _C.FLUID_NEAR_S or len(self.out) < _C.FLUID_NEAR_EV
                or self.gangs or S.get("holds") or S.get("gholds") or self._ext_adj):
            return None
        if any(y.get("hold") or _rel_t1(y) is None or y.get("_uf_init") or "_cc_init" in y for y in S["jobs"]):
            return None
        rp = S.get("_ext_reg")
        if rp and rp[4] and t < rp[0]:
            return None
        t_mile = min(float(self.now + self.horizon), S.get("renew_resume", float("inf")))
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
            rem = [i for i in range(len(q["jobs"])) if i not in self.put[k] and i not in self.dead_idx[k]]
            if not rem or k in self.blocked or k in self.dead_blocked or k in self.gstuck:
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
            dk0 = _DP.dep_keys(r0, q["project"])
            if dk0:
                d0 = _DP.dep_end(dk0, self.row_since[k].get(rem[0], q["since"]), self.ends, self.dead)
                if d0 is not None and d0 > t:
                    t_mile = min(t_mile, float(d0))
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
                        self.sim_cacc.add(y["project"], y["cards"], t, e_c, t_jump)
            _fluid_cacc_rows(self.sim_cacc, self.pruns, t, t_jump)
        keep_jobs = []
        for y in S["jobs"]:
            rt1 = _rel_t1(y)
            if rt1 is not None and rt1 <= t_jump:
                if not y["hold"] and y["project"] and y["cards"] > 0 and rt1 > y["t0"]:
                    self.sim_uacc.add(y["project"], y["cards"], y.get("_charge_t", y["t0"]), rt1, t_jump)
            else:
                keep_jobs.append(y)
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
                e = {"key": rk, "lane": lid, "_i": idx_j, "name": r["name"], "project": q["project"],
                     "t0": t0_j, "gpus": [c["uuid"] for c in cs], "t1": t1_j, "after": []}
                self.out.append(e)
                self.ends[(q["project"], r["name"])] = t1_j
                self.put[lid].add(idx_j)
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
                e = {"key": rk, "lane": lid, "_i": idx_j, "name": r["name"], "project": q["project"],
                     "t0": t0_j, "gpus": [c["uuid"] for c in cs], "t1": t1_j, "after": []}
                yj = dict(e, **_S.acct_job(dict(r, key=rk, lane=lid, project=q["project"], cards=pr_l["cards"]), cs, t0_j, t1_j, S["cpu_cap"], _S.snap_ngpus(S)),
                          **({"cap_new": True} if q.get("cap_new") else {}),
                          **_ps_job_meta(r))
                yj["_out"], yj["_ea_i"] = e, len(self.ends_at)
                _fluid_attach_ps(yj, r, t0_j, t1_j, t_jump, cache=self.ps_cache)
                if book is not None:
                    bk = dict(yj, **({"vram": dict(yj["vram"])} if yj.get("vram") else {}))
                    if yj.get("_ps"):
                        bk["_ps_d0"] = float(yj["_ps"][2])
                    yj["_book"] = bk
                    book.append(bk)
                S["jobs"].append(yj)
                self.out.append(e)
                self.ends_at.append(t1_j)
                self.ends[(q["project"], r["name"])] = t1_j
                self.put[lid].add(idx_j)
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

    def _initial_events(self):
        S, now, horizon = self.S, self.now, self.horizon
        ev0 = [_rel_t1(y) for y in S["jobs"] if _rel_t1(y) is not None]
        ev0.extend(h["until"] for h in _CR.active(S["holds"], now).values())
        ev0.extend(self.resume.values())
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
        for q in self.queues:
            if len(self.put[q["key"]]) >= len(q["jobs"]):
                continue
            k = q["key"]
            y, b, g = never.get(k), self.blocked.get(k) or self.dead_blocked.get(k) or self.late_blocked.get(k), self.gstuck.get(k)
            fallback = ("等 %s 腾出资源，它不知道要跑多久" % unknown if unknown and self.stuck_res.get(k)
                        else "推演到 %d 天后还没轮到" % (self.horizon / 86400) if hit_end
                        else "一直排不上，" + (self.last.get(k) or "原因不明"))
            stuck[k] = _stuck_reason(k, y, b, g, self.on_dep, b["project"] if b else q["project"], _DP.dep_keys(b) if b else (),
                                     ends=self.ends, dead=self.dead, dead_deps=self.dset, horizon_end=self.now + self.horizon,
                                     ext_unk=(None in (q.get("ext") or ()) and not self.put[k]), fallback=fallback)
        if self.reasons is not None:
            end_by = {}
            for e in self.out:
                if e.get("t1") is not None:
                    lk = e["lane"]
                    if e["t1"] > end_by.get(lk, 0):
                        end_by[lk] = e["t1"]
            for q in self.queues:
                k = q["key"]
                rs = []
                waited = k in self.r_wait or k in stuck
                if self.init_ext_n > 0 and waited:
                    rs.append({"k": "ext_busy", "n": self.init_ext_n})
                if self.init_unk_n > 0 and (waited or any((y.get("lane") or y["key"]) == k and y.get("est_end") for y in self.snap.get("jobs") or ())):
                    rs.append({"k": "unknown_run", "n": self.init_unk_n})
                if self.cut and not self.S.get("renew_resume") and self.cut[0] and (k in self.r_cut or end_by.get(k, 0) > self.cut[0]):
                    rs.append({"k": "host_cut", "n": 1, "at": int(round(self.cut[0]))})
                if self.r_fair.get(k):
                    rs.append({"k": "fair_share", "n": self.r_fair[k]})
                if self.r_caps.get(k) and waited:
                    sub, cnt = max(self.r_caps[k].items(), key=lambda kv: (kv[1], kv[0]))
                    rs.append({"k": "static_cap", "sub": sub, "n": cnt})
                cleaned = _P.clean_eta_reasons(rs)
                if cleaned:
                    self.reasons[k] = cleaned
        return self.out, stuck

    def run(self):
        hit_end = _P.event_clock(self.now, self._tick, self._initial_events(), self.now + self.horizon)
        return self._build_result(hit_end)


def simulate(now, snap, queues, focus, cut=None, horizon=None, pol=None, use=None, ends=None, dead=(), on_dep=None, gangs=None, first=None, card_cap=None, owner_extra=None, book=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None, card_cap_until=None, reasons=None, live_out=None, _ext_adj=None, ext_reg=None, keep_owner=False, prev_place=None):
    """单机离散事件推演：按 admit / place 规则从 now 推进至排完或 now+horizon（含 PS 拼卡动态加减速、UTIL_FULL 吃满门控、外部占用统计回归与稳态资源回收事件，详述见 docs/scheduler.md）。
    返回 (排上列表, 排不上原因字典)。"""
    return _SimRunner(now, snap, queues, focus, cut=cut, horizon=horizon, pol=pol, use=use, ends=ends, dead=dead,
                      on_dep=on_dep, gangs=gangs, first=first, card_cap=card_cap, owner_extra=owner_extra, book=book,
                      cuse=cuse, peer_runs=peer_runs, peer_wait=peer_wait, dead_deps=dead_deps,
                      live_ram=live_ram, card_cap_until=card_cap_until, reasons=reasons, live_out=live_out,
                      _ext_adj=_ext_adj, ext_reg=ext_reg, keep_owner=keep_owner, prev_place=prev_place).run()


def _resolve_model_dur_info(durk, k, model, fallback_dur=None, fallback_cut=None, fallback_cr=1.0):
    """按目标机型号 model 与并发数 k 解析 (dur, cut, c_ref)（唯一实现，spec_for、_ps_dur_info 与 _dur_cut_on 共用，#920/#962）：
    目标型号仅得纯清单兜底/它类比值/无解（dur_tier < 3）且推演机存在更高置信证据时，
    保留推演机真实历史估时并将 cut 保守抬升至 CUT_EST_MARGIN，绝不以纯清单覆盖真实历史。"""
    d_tgt = _call_durk(durk, k, model)
    t_tgt = _S.dur_tier(d_tgt)
    if model is not None and getattr(durk, "_has_model", False) and t_tgt < 3:
        d_base = _call_durk(durk, k)
        if _S.dur_tier(d_base) > t_tgt:
            dm = d_base["min"]
            return dm, max(d_base.get("cut") or 0.0, float(dm) * _C.CUT_EST_MARGIN), _S.dur_c_ref(d_base)
    if d_tgt is not None and d_tgt.get("min") is not None:
        dm = d_tgt["min"]
        return dm, d_tgt.get("cut", dm * _C.DUR_MARGIN), _S.dur_c_ref(d_tgt)
    cr_fb = _cr_at(fallback_cr, k)
    if fallback_dur is not None:
        if model is None:
            return fallback_dur, fallback_cut, cr_fb
        return fallback_dur, max(fallback_cut or 0.0, float(fallback_dur) * _C.CUT_EST_MARGIN), cr_fb
    return None, None, 1.0


def _resolve_model_dur(durk, k, model, fallback_dur=None, fallback_cut=None):
    """按目标机型号 model 与并发数 k 解析 (dur, cut)（保持 2 元组签名兼容，委托 _resolve_model_dur_info）。"""
    d, c, _ = _resolve_model_dur_info(durk, k, model, fallback_dur, fallback_cut)
    return d, c


def _exclude_cards(rx, S, cs):
    """仅当剩余候选卡严格减少且够用时才重试，空卡放置没有可剔除的卡。"""
    if not cs or rx["ngpu"] <= 0:
        return None
    cur = [c["i"] for c in S["cards"] if rx["allowed"] is None or c["i"] in rx["allowed"]]
    bad = {c["i"] for c in cs}
    rem = [i for i in cur if i not in bad]
    return rem if rx["ngpu"] <= len(rem) < len(cur) else None


def _ps_init_live(jobs, now, model=None, cache=None, active=None, limit=None):
    all_j = jobs if active is None else active
    for i, y in enumerate(jobs):
        if limit is not None and i >= limit:
            break
        t0_y, rt1 = y.get("t0"), _rel_t1(y)
        if (t0_y is not None and t0_y > now) or rt1 is None or rt1 <= now or y.get("hold") or not y.get("gpus") or y.get("vrel"):
            continue
        if y.get("_ps"):
            lt, rem, d0, of = y["_ps"]
            y["_ps"] = [float(now), max(0.0, rem - (now - lt) / (d0 * of)) if now > lt else rem, d0, of]
        elif y.get("durk") is not None or y.get("_ps_k") or y.get("util") is not None:
            f0 = _ps_factor(y, all_j, model, cache)
            rem_s = float(rt1 - now)
            if _fin(y.get("_ps_d0")) and float(y["_ps_d0"]) > 0:
                d0 = float(y["_ps_d0"])
                if f0 < 1.0 - 1e-9 and d0 * f0 < rem_s * 0.99:
                    # 经 shared_room 透传的无实时进度在跑任务：rt1 未按 f0<1 缩减，沿用与原机一致的保底速率防加速偏移（#962）
                    f0 = min(1.0, max(f0, rem_s / d0))
                    y["_ps_fmin"] = f0
            elif f0 < 1.0 - 1e-9 and not y.get("_eta_live"):
                # 无实时进度外推的 run_end/est_t1 未按 f0<1 提速缩减：禁止 (rt1-now)/f0 反推虚大 d0 导致后续拼卡二次放大（#962）
                d0, f0 = rem_s, 1.0
                y["_ps_fmin"] = 1.0
            else:
                d0 = rem_s / f0
            _ps_init_job(y, now, d0, f0)


def _ps_needs_clock(jobs, cur_t, peers=None):
    """是否存在活跃（或待入卡）PS 任务在完工前还可能因同卡任务退出/离卡/未来入卡改变速率（simulate 与 backlog_sched 共用，#920）。"""
    all_j = jobs if peers is None else (jobs + peers)
    for y in jobs:
        if y.get("hold") or y.get("vrel") or not y.get("gpus"):
            continue
        t0_y, t1_y = y.get("t0"), _rel_t1(y)
        if t1_y is not None and t1_y <= cur_t:
            continue
        is_fut = t0_y is not None and t0_y > cur_t
        if is_fut:
            if peers is None or (y.get("durk") is None and not y.get("_ps_k") and y.get("util") is None):
                continue
        elif not y.get("_ps"):
            continue
        ys = set(y["gpus"])
        for o in (peers if is_fut else all_j):
            if o is y or o.get("hold") or o.get("vrel") or not o.get("gpus") or not (ys & set(o["gpus"])):
                continue
            t0_o, t1_o = o.get("t0"), _rel_t1(o)
            if is_fut:
                if (t0_o is None or t0_o <= t0_y) and (t1_o is None or t1_o > t0_y):
                    return True
                continue
            if t0_o is not None and cur_t < t0_o and (t1_y is None or t0_o < t1_y):
                return True
            if t1_o is not None and cur_t < t1_o and (t1_y is None or t1_o < t1_y):
                return True
            for ev in o.get("reclaim") or ():
                if ev[1] == "vram" and cur_t < ev[0] and (t1_y is None or ev[0] < t1_y):
                    return True
    return False


def _ps_launch_hook(yj, r, cs, active_jobs, t, t1, model, cache, on_update):
    if r["hold"] or not cs:
        return
    if t1 is not None:
        d1 = _ps_base_dur(r, model=model, cache=cache)
        if d1 is not None and d1 > 0 and (r.get("durk") is not None or yj.get("util") is not None):
            _ps_init_job(yj, t, d1 * 60.0, _ps_factor(yj, active_jobs, model=model, cache=cache))
    _ps_recalc(active_jobs, t, {c["uuid"] for c in cs}, model=model, cache=cache, skip=yj, on_update=on_update)


def _ps_apply_t1(y, new_t1, new_vrel_t, ends, rows=None, ends_at=None, live_out=None):
    """PS 速率重算后同步写回任务结束时刻及关联索引（simulate 与 backlog_sched 共用，#920）。"""
    has_real = y.get("t1") is not None
    if has_real:
        y["t1"] = new_t1
    elif y.get("est_t1") is not None:
        y["est_t1"] = new_t1
    eo = y.get("_out")
    if eo is not None:
        eo["t1"] = new_t1
    ly = live_out[y["_live_i"]] if (live_out is not None and y.get("_live_i") is not None) else None
    for dst in (y.get("_book"), ly):
        if dst is None:
            continue
        if has_real:
            dst["t1"] = new_t1
        elif dst.get("est_t1") is not None:
            dst["est_t1"] = new_t1
        if new_vrel_t is not None and dst.get("reclaim"):
            for ev in dst["reclaim"]:
                if ev[1] == "vram":
                    ev[0] = new_vrel_t
                    break
    if y.get("_run_ref") is not None:
        y["_run_ref"][2] = new_t1
    pr = eo["project"] if eo is not None else (y.get("project") or (y["_run_ref"][0] if y.get("_run_ref") is not None else None))
    nm = eo["name"] if eo is not None else y.get("name")
    if has_real and pr and nm and not y.get("hold"):
        ends[(pr, nm)] = new_t1
    if rows is not None and y.get("_row_i") is not None:
        rows[y["_row_i"]][3] = new_t1
    if ends_at is not None and y.get("_ea_i") is not None:
        ends_at[y["_ea_i"]] = new_t1
    if y.get("_asim") is not None:
        y["_asim"][3] = new_t1


def _cr_wire(cr_spec):
    """将规范化 c_ref 规格编码为 JSON 线格式（None / float / {str_k: float}，#962）。"""
    ns = _norm_cr_spec(cr_spec)
    if isinstance(ns, dict):
        return {str(k): v for k, v in sorted(ns.items())}
    return ns


def _cr_at(cr_spec, k=1):
    """按并发度 k 从标量或分档 c_ref 规格取参考并发度（唯一实现，缺省或 <=1.05 按 1.0，#962）。"""
    if isinstance(cr_spec, dict):
        kk = _S.conc_key(k)
        v = cr_spec.get(kk)
        if v is None:
            v = cr_spec.get(str(kk))
        if v is None:
            v = cr_spec.get(1)
            if v is None:
                v = cr_spec.get("1", 1.0)
    else:
        v = cr_spec
    return min(float(_C.CONC_MAX), float(v)) if (_fin(v) and float(v) > 1.05) else 1.0


def _cr_sig(cr_spec):
    """可哈希的规范 c_ref 签名（供 spec_key / _fluid_spec_id / _fluid_dk_sig 共用，#962）。"""
    ns = _norm_cr_spec(cr_spec)
    if ns is None:
        return 1.0
    if isinstance(ns, dict):
        return tuple(sorted(ns.items()))
    return ns


def _cr_coarse(val):
    """room_key 粗化 c_ref 规格（按 0.1 取粗防抖，兼容标量与分档 dict，#962）。"""
    if isinstance(val, dict):
        out = {str(ck): round(float(cv), 1) for ck, cv in val.items() if _fin(cv)}
        return out or None
    return round(float(val), 1) if (_fin(val) and float(val) > 1.05) else None


def _ps_dur_info(durk, k, model, fallback_dur=None, fallback_cut=None, cache=None, fallback_cr=1.0):
    """按目标型号与并发数查表并缓存 (dur, cut, c_ref)（唯一实现，#920/#962）。"""
    kk = _S.conc_key(k)
    cr_fb = round(_cr_at(fallback_cr, kk), 2)
    if cache is None:
        return _resolve_model_dur_info(durk, kk, model, fallback_dur, fallback_cut, cr_fb)
    ck = (id(durk), kk, model, fallback_dur, fallback_cut, cr_fb)
    if ck not in cache:
        cache[ck] = _resolve_model_dur_info(durk, kk, model, fallback_dur, fallback_cut, cr_fb)
    return cache[ck]


def _ps_dur_cached(durk, k, model, fallback_dur=None, fallback_cut=None, cache=None):
    d, c, _ = _ps_dur_info(durk, k, model, fallback_dur, fallback_cut, cache)
    return d, c


def _ps_base_dur(r, model=None, cache=None):
    return _ps_dur_info(r["durk"], 1, model, r.get("dur"), r.get("cut"), cache, fallback_cr=r.get("c_ref", 1.0))[0] if (r.get("durk") and not r.get("hold")) else r.get("dur")


def _ps_job_meta(r, *, c_ref=None):
    """打包推演记账行附带的 PS 元字段（durk / _dur1 / _ps_cr，唯一实现，#962）。"""
    out = {}
    if r.get("durk") is not None:
        out["durk"] = r["durk"]
    if r.get("dur") is not None:
        out["_dur1"] = r["dur"]
    cr = _norm_cr_spec(c_ref if c_ref is not None else r.get("c_ref"))
    if cr is not None:
        out["_ps_cr"] = cr
    return out


def _ps_util_factor(u_val, c_ref, jobs, gs, extra_u=0.0):
    """Processor-Sharing 利用率饱和分摊相对倍率唯一实现（#962）：
    当基准时长测自并发度 c_ref > 1 时，按 fac_cur / fac_ref 归一化（k == c_ref 时严格 1.0，杜绝双重惩罚）；
    若同卡存在无 util 同伴且准备提速（L_u < c_ref * u_self），在不超过 c_ref * u_self 范围内保守按 u_self 补齐，防误提速。"""
    u_self = float(u_val)
    cr = min(float(_C.CONC_MAX), float(c_ref)) if (_fin(c_ref) and float(c_ref) > 1.05) else 1.0
    ref_load = cr * u_self
    fac_ref = max(1.0, ref_load / 100.0)
    tot_fac = 0.0
    for u in gs:
        load_u = _S.card_util_load(jobs, u) + float(extra_u)
        if cr > 1.05 and load_u < ref_load - 1e-9:
            unk_n = sum(1 for o in jobs if not o.get("hold") and not o.get("vrel")
                        and u in (o.get("gpus") or ()) and not (_fin(o.get("util")) and float(o["util"]) > 0))
            if unk_n > 0:
                load_u = min(ref_load, load_u + unk_n * u_self)
        tot_fac += max(1.0, load_u / 100.0)
    fac_cur = tot_fac / len(gs)
    return max(0.25, min(12.0, fac_cur / fac_ref))


def _ps_factor(y, jobs, model=None, cache=None):
    """Processor-Sharing 相对时长倍率（优先实测 durk(k)/durk(1)，否则按 c_ref 归一化 util 分摊，#920/#962）。"""
    gs = y.get("gpus") or ()
    if y.get("hold") or y.get("vrel") or not gs:
        return 1.0
    k = sum(sum(1 for o in jobs if not o.get("hold") and not o.get("vrel") and u in (o.get("gpus") or ())) for u in gs) / len(gs)
    cr_raw = y.get("_ps_cr")
    c_ref = _cr_at(cr_raw, k)
    dk_fn = y.get("durk")
    if dk_fn is not None:
        d1, _, cr1 = _ps_dur_info(dk_fn, 1, model, y.get("_dur1"), None, cache, fallback_cr=cr_raw)
        dk, _, crk = _ps_dur_info(dk_fn, k, model, y.get("_dur1"), None, cache, fallback_cr=cr_raw)
        if k > 1.0 + 1e-9 and _fin(d1) and _fin(dk) and d1 > 0 and dk > 0 and abs(float(dk) - float(d1)) > 1e-6:
            return max(0.25, min(12.0, float(dk) / float(d1)))
        c_ref = crk if crk > 1.05 else cr1
    else:
        pk = y.get("_ps_k")
        if k > 1.0 + 1e-9 and pk:
            fv = pk.get(_S.conc_key(k))
            if _fin(fv) and fv > 0 and abs(float(fv) - 1.0) > 1e-6:
                return max(0.25, min(12.0, float(fv)))
    if k <= 1.0 + 1e-9 and c_ref <= 1.05:
        return 1.0
    u_val = y.get("util")
    if _fin(u_val) and float(u_val) > 0:
        return _ps_util_factor(float(u_val), c_ref, jobs, gs)
    return 1.0


def _ps_init_job(y, t, d0_s, cur_f):
    if _fin(d0_s) and d0_s > 0 and _fin(cur_f) and cur_f > 0:
        y["_ps"] = [float(t), 1.0, float(d0_s), float(cur_f)]


def _ps_recalc(jobs, t, dirty_cards, model=None, cache=None, skip=None, on_update=None):
    """离散事件点推进剩余工作量并重算同卡在跑任务 t1（#920/#962）。"""
    if not dirty_cards:
        return
    for y in jobs:
        if y is skip or y.get("vrel") or not y.get("_ps") or not (dirty_cards & set(y.get("gpus") or ())):
            continue
        lt, rem, d0, old_f = y["_ps"]
        if t > lt:
            rem = max(0.0, rem - (t - lt) / (d0 * old_f))
        new_f = _ps_factor(y, jobs, model, cache)
        if y.get("_ps_fmin") and new_f < y["_ps_fmin"]:
            new_f = float(y["_ps_fmin"])
        if abs(new_f - old_f) <= 1e-9:
            y["_ps"][0], y["_ps"][1] = float(t), rem
            continue
        y["_ps"] = [float(t), rem, d0, new_f]
        new_t1 = float(t) if rem <= 1e-9 else float(t) + rem * d0 * new_f
        new_vt = None
        if y.get("_vtail_s") and y.get("reclaim"):
            for ev in y["reclaim"]:
                if ev[1] == "vram":
                    ev[0] = new_vt = max(float(t) + 1e-3, new_t1 - y["_vtail_s"])
                    break
        if on_update is not None:
            on_update(y, new_t1, new_vt)


def _ps_would_exceed(x, cs, jobs, t, lim_t, model=None, cache=None):
    """预测 x 拼入 cs 是否会把同卡 PS 任务拖慢超 lim_t（#920/#962）。"""
    if lim_t is None or x.get("hold") or not cs:
        return False
    cset = {c["uuid"] for c in cs}
    peers = [y for y in jobs if y.get("_ps") and not y.get("vrel") and (cset & set(y.get("gpus") or ()))
             and _rel_t1(y) is not None and _rel_t1(y) <= lim_t + 1e-6]
    if not peers:
        return False
    probe = list(jobs) + [{"hold": False, "vrel": None, "gpus": list(cset),
                           **({"util": float(x["util"])} if _fin(x.get("util")) and x["util"] > 0 else {})}]
    for y in peers:
        lt, rem, d0, old_f = y["_ps"]
        rem_t = max(0.0, rem - (t - lt) / (d0 * old_f)) if t > lt else rem
        nf = _ps_factor(y, probe, model, cache)
        if y.get("_ps_fmin") and nf < y["_ps_fmin"]:
            nf = float(y["_ps_fmin"])
        if nf > old_f + 1e-9 and (float(t) + rem_t * d0 * nf) > lim_t + 1e-6:
            return True
    return False


def _dur_cut_on(r, S, cs, model=None, cache=None):
    """一行开跑时按选中那几张卡上活跃 labmon 任务数 k（含自己，排除已 vrel 离卡）与 PS 饱和度取 (dur, cut)（#67/#920/#962）；
    复用 _ps_dur_info 与 _ps_util_factor，推演时长 d 按 c_ref 归一化（k < c_ref 允许提速），cut 严格按 max(1.0, fac) 保守守卫。"""
    d, c = r["dur"], _S.cut_min(r)
    if not cs or r["hold"]:
        return d, c
    gs = [c0["uuid"] for c0 in cs]
    k = sum(1 + sum(1 for y in S["jobs"] if not y["hold"] and not y.get("vrel") and u in y["gpus"]) for u in gs) / len(gs)
    cr_raw = r.get("c_ref")
    c_ref = _cr_at(cr_raw, k)
    has_dk_diff = False
    if r.get("durk"):
        d1, _, cr1 = _ps_dur_info(r["durk"], 1, model, d, c, cache, fallback_cr=cr_raw)
        d, c, crk = _ps_dur_info(r["durk"], k, model, d, c, cache, fallback_cr=cr_raw)
        has_dk_diff = k > 1.0 + 1e-9 and _fin(d1) and _fin(d) and d1 > 0 and abs(float(d) - float(d1)) > 1e-6
        c_ref = crk if crk > 1.05 else cr1
    u_val = r.get("util")
    if not has_dk_diff and (k > 1.0 + 1e-9 or c_ref > 1.05) and _fin(u_val) and float(u_val) > 0 and _fin(d):
        fac = _ps_util_factor(float(u_val), c_ref, S["jobs"], gs, extra_u=float(u_val))
        if abs(fac - 1.0) > 1e-9:
            d = float(d) * fac
            if _fin(c) and fac > 1.0 + 1e-9:
                c = float(c) * fac
    return d, c


def dur_on(r, S, cs, model=None, cache=None):
    """一行开跑时的预计时长（分钟，不知道为 None）：复用 _dur_cut_on（#67/#920）。
    simulate 的 launch 与积压推演（backlog_sched）共用。"""
    return _dur_cut_on(r, S, cs, model=model, cache=cache)[0]


ROOM_JOB = _P.ROOM_JOB


def _ps_k_of(durk, dur1, model, dkc):
    d1 = _ps_dur_cached(durk, 1, model, dur1, None, dkc)[0]
    if not (_fin(d1) and d1 > 0):
        return None
    km = {}
    for kk in range(2, _C.CONC_MAX + 1):
        dv = _ps_dur_cached(durk, kk, model, dur1, None, dkc)[0]
        if _fin(dv) and dv > 0 and abs(float(dv) - float(d1)) > 1e-6:
            km[str(kk)] = round(max(0.25, min(12.0, float(dv) / float(d1))), 4)
    return km or None


def _ps_cr_of(durk, dur1, model, dkc, fallback_cr=1.0):
    """提取 durk 全并发档（1..CONC_MAX）的规范化参考并发度规格（复用 dkc 缓存，#962）：
    全档 1.0 返回 None；全档恒定 >1.05 返回标量；存在分档差异（如 conc=2 与 conc=4 等时长）返回紧凑 {int_k: float}。"""
    cr_map = {kk: _ps_dur_info(durk, kk, model, dur1, None, dkc, fallback_cr=fallback_cr)[2]
              for kk in range(1, _C.CONC_MAX + 1)}
    return _norm_cr_spec(cr_map)


def _make_pk_durk(du, cu, pk, c_ref=1.0):
    km = {int(k): float(v) for k, v in pk.items() if str(k).isdigit() and _fin(v) and float(v) > 0}
    cr_n = _norm_cr_spec(c_ref)
    def f(k):
        kk = _S.conc_key(k)
        mv = km.get(kk, 1.0)
        cr_k = _cr_at(cr_n, kk)
        out = {"min": du * mv, "cut": (cu if cu is not None else du * _C.DUR_MARGIN) * mv}
        if cr_k > 1.05:
            out["c_ref"] = cr_k
        return out
    f._fluid_ck = ("pk", round(float(du), 4), None if cu is None else round(float(cu), 4), _cr_sig(cr_n), tuple(sorted(km.items())))
    return f


_PRIV_NOFOLD = frozenset(("d", "da", "nm", "rs", "g"))


def _priv_lanes(qs):
    return [q for q in (qs or ()) if q.get("jobs") and not any(x.get("gang") for x in q["jobs"])]


def _pack_priv(qs, run_by_lane=None, model=None, ref_names=None, dkc=None, dead_deps=None, live_ram=None):
    """压缩本机私有队列为 shared_room['priv']（#920）。"""
    out, dkc, refs = [], ({} if dkc is None else dkc), set(ref_names or ()) | set(dead_deps or ())
    for q in _priv_lanes(qs):
        js = q["jobs"]
        p, rsm, rows, s0, is_par = q.get("project"), q.get("row_since") or {}, [], float(q.get("since") or 0), (q.get("par") or 1) > 1
        for x in js:
            hd, opt = bool(x.get("hold")), {}
            fl = (("h" if hd else "") + ("s" if x.get("share_gpu") else "") + ("V" if _S.is_hint_src(x.get("src")) else "")
                  + ("G" if _S.is_ram_hint_guard(x.get("ram_src")) else "R" if _S.is_hint_src(x.get("ram_src")) else "")
                  + ("C" if _S.is_hint_src(x.get("cpu_src")) else ""))
            du_s, cu_s = x.get("dur"), x.get("cut")
            if not hd:
                for ok, xk, rd in (("u", "util", 0), ("vt", "v_tail", 1)):
                    if _fin(x.get(xk)) and float(x[xk]) > 0:
                        opt[ok] = round(float(x[xk]), rd) if rd else round(float(x[xk]))
                cr_s = _norm_cr_spec(x.get("c_ref"))
                if (x.get("ngpu") or 0) > 0 and x.get("durk") is not None:
                    d1, c1, _ = _ps_dur_info(x["durk"], 1, model, du_s, cu_s, dkc, fallback_cr=cr_s)
                    if _fin(d1) and d1 > 0:
                        du_s = float(d1)
                        if _fin(c1) and c1 > 0:
                            cu_s = float(c1)
                    km = _ps_k_of(x["durk"], du_s, model, dkc)
                    if km:
                        opt["pk"] = km
                    cr_s = _ps_cr_of(x["durk"], du_s, model, dkc, fallback_cr=cr_s)
                if (x.get("ngpu") or 0) > 0:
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
            if nm and ((p, nm) in refs or (is_par and ds)):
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
        for fk, qk in (("par", "par"), ("wp", "wpar"), ("gp", "gpar"), ("pl", "par_lvl")):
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


def _priv_ri(ri, valid):
    """只认有效原行号，按首次出现顺序去重。"""
    if not isinstance(ri, (list, tuple)):
        return []
    return list(dict.fromkeys(i for i in ri if _iint(i) and i in valid))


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
            base = {"ngpu": 0 if hd else ng, "vram": vr, "src": "提示值" if "V" in fl else "历史",
                    "ram": rm, "ram_src": "提示值（保守）" if "G" in fl else ("提示值" if "R" in fl else "历史"),
                    "excl": None if hd else ex, "share_gpu": "s" in fl, "cpus": 0.0 if hd else cp,
                    "cpu_src": "提示值" if "C" in fl else "历史", "tag": tg, "dur": du_f,
                    "durk": _make_pk_durk(du_f, cu_f, opt["pk"], c_ref=cr_f) if (not hd and du_f is not None and isinstance(opt.get("pk"), dict)) else None,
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
                    "allowed": al, "wpar": pi_ok(pl.get("wp")), "gpar": pi_ok(pl.get("gp")), "par_lvl": pi_ok(pl.get("pl")) or 0,
                    "gpar_until": float(pl["gu"]) if _fin(pl.get("gu")) else None, "gpar_empty": bool(pl.get("ge")), "cap_new": bool(pl.get("cn")),
                    "jobs": [], "_chunks": chunks, "_priv_nms": p_nms, "_priv_dep_rows": p_deps,
                    "run": run, "run_hosts": [h_id] * len(run), "_priv": True, "_priv_pi": pi, "_priv_ri": rip})
    return out


_PRIV_SYN_RE = re.compile(r"(?<![A-Za-z0-9_])_p(\d+)_(\d+)(?![A-Za-z0-9_])")


def _apply_priv_out(out, stuck, pne, po, i_to_u):
    """将统一堆本机私有排期写回 out 与 stuck（#920）。"""
    pl = _priv_lanes(pne) if (po and pne) else []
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
        oi = next((k for k, r in enumerate(qp["jobs"]) if r["name"] == e["name"] and (pi, k) not in seen), None)
        pe = None if oi is None else gpe(pi, oi)
        if pe is None:
            continue
        seen.add((pi, oi))
        ne = dict(e, t0=pe["t0"], t1=pe["t1"], gpus=gu(pe))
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
                    kept.append({"key": _Q.run_key(qp, r["name"]), "lane": lk, "name": r["name"], "project": qp["project"],
                                 "t0": pe["t0"], "t1": pe["t1"], "gpus": gu(pe), **({"after": faf(pe["after"])} if pe.get("after") else {})})
        if ("stuck", pi) in po:
            stuck[lk] = rnm(po[("stuck", pi)])
        else:
            stuck.pop(lk, None)
    return kept


def shared_room(S, done, now, cut=None, wait=None, nrun=None, model=None, _live_map=None, ext_reg=None, priv=None, keep_lanes=None, card_cap=None, card_cap_until=None):
    """本机供积压推演的容量快照（#671/#920）。"""
    idx = {c["uuid"]: c["i"] for c in S["cards"]}
    owner, unacct, busy, ufull = set(S.get("owner") or ()), set(S.get("unacct") or ()), set(S.get("unacct_info") or ()), set(S.get("ufull") or ())
    ext_b = set(S.get("ext_busy") or ()) - owner - unacct - busy
    ext_th = set(S.get("ext_theirs") or ())
    ext_ours = [
        [str(ex.get("name") or "旧任务"), [idx[u] for u in (ex.get("gpus") or ()) if u in idx]]
        for ex in S.get("ext") or ()
        if isinstance(ex, dict)
        and not (ex["hold"] if "hold" in ex else _C.is_hold(ex.get("name") or ""))
        and not _C.idle_job(ex)
    ]
    flag = lambda c: (("m" if c.get("backend") == "mps" else "") + ("o" if c["uuid"] in owner else "") + ("k" if c["uuid"] in owner and c.get("ka") else "")
                      + ("u" if c["uuid"] in unacct else "") + ("x" if c["uuid"] in busy else "") + ("f" if c["uuid"] in ufull else "")
                      + ("v" if _S._vram_release_blocked(c.get("unacct_kind"), c.get("unacct_mb")) else "") + ("e" if c["uuid"] in ext_b else "")
                      + ("t" if c["uuid"] in ext_th else ""))
    mem_s = {"oom_kill": S.get("oom_kill")} if S.get("oom_kill") is not None else None
    items = list(enumerate(done))
    kset = set(keep_lanes or ())
    if nrun is not None:
        kset |= {y.get("lane") or y.get("key") for y in done[nrun:] if y.get("gang")}
        if kset:
            items = items[:nrun] + [p for p in items[nrun:] if (p[1].get("lane") or p[1].get("key")) in kset] + [p for p in items[nrun:] if (p[1].get("lane") or p[1].get("key")) not in kset]
    jobs, kept_run, kept_b, ram_hint, est_t1, job_util, rec_map, vrel_idx, ps_d0_map, ps_k_map, ps_cr_map, proj_map, dk_cache = [], 0, 0, {}, {}, {}, {}, [], {}, {}, {}, {}, {}
    live_cards = {}
    for pos_i, y in items:
        g = [u for u in y.get("gpus") or () if u in idx]
        vr = [(y.get("vram") or {}).get(u, 0.0) for u in g]
        rt1 = _rel_t1(y)
        if (rt1 is not None and rt1 <= now) or (y.get("hold") and not any(vr) and not y.get("ram") and not y.get("cpu")):
            continue
        jidx = len(jobs)
        jobs.append(_P.encode_room_job(dict(
            t0=y.get("t0"), t1=y.get("t1"), name=y["name"], gpus=[idx[u] for u in g], vram=vr,
            ram=y.get("ram") or 0.0, cpu=y.get("cpu") or 0.0, ngpu=_S.job_ngpu(y), excl=y.get("excl"), tag=y.get("tag"),
            hold=1 if y.get("hold") else 0, idle=1 if _C.idle_job(y) else 0, wait=(wait or {}).get((y.get("project"), y["name"])) or [])))
        if y.get("t1") is None and _fin(y.get("est_t1")):
            est_t1[str(jidx)] = int(round(float(y["est_t1"])))
        if y.get("vrel"):
            vrel_idx.append(jidx)
        if not y.get("hold") and not y.get("vrel") and _fin(y.get("util")) and float(y["util"]) > 0:
            job_util[str(jidx)] = round(float(y["util"]))
        vt_s = int(round(float(y["_vtail_s"]))) if (_fin(y.get("_vtail_s")) and float(y["_vtail_s"]) > 0) else None
        recs = [[int(round(float(ev[0]))), ev[1], round(float(ev[2]), 2)] + ([vt_s] if ev[1] == "vram" and vt_s else [])
                for ev in (y.get("reclaim") or ()) if len(ev) >= 3 and _fin(ev[0]) and float(ev[0]) > now]
        if recs:
            rec_map[str(jidx)] = recs
        if not y.get("ram_shrunk") and _S.ram_job_can_shrink(y, mem_s):
            rsrc = y.get("ram_src") if "ram_src" in y else (y.get("est") or {}).get("ram_src")
            u_j = y.get("use") or {}
            if u_j.get("ram_peak") is not None or u_j.get("ram") is not None:
                ram_hint[str(jidx)] = [rsrc, max(float(u_j.get("ram_peak") or 0.0), float(u_j.get("ram") or 0.0))]
        if not y.get("hold") and not y.get("vrel") and _fin(y.get("_ps_d0")) and float(y["_ps_d0"]) > 0:
            ps_d0_map[str(jidx)] = int(round(float(y["_ps_d0"])))
        if not y.get("hold") and not y.get("vrel") and g:
            cr_y = _norm_cr_spec(y.get("_ps_cr"))
            if y.get("durk") is not None:
                km = _ps_k_of(y["durk"], y.get("_dur1"), model, dk_cache)
                if km:
                    ps_k_map[str(jidx)] = km
                cr_y = _ps_cr_of(y["durk"], y.get("_dur1"), model, dk_cache, fallback_cr=cr_y)
            cr_w = _cr_wire(cr_y)
            if cr_w is not None:
                ps_cr_map[str(jidx)] = cr_w
        if isinstance(y.get("project"), str) and y["project"]:
            proj_map[str(jidx)] = y["project"]
        if _live_map is not None:
            _live_map.append(pos_i)
        if nrun is None or pos_i < nrun:
            kept_run += 1
            if _fin(y.get("cards")):
                live_cards[str(jidx)] = y["cards"]
        elif kset and (y.get("lane") or y.get("key")) in kset:
            kept_b += 1
    hw_vram = (min((c.get("hw_total") or c.get("total") or 0.0) for c in S["cards"]) / 1024.0) if S["cards"] else None
    plan_runs = ([[y["project"], float(y["cards"]), y.get("t0"), y.get("t1")]
                  for y in done[nrun:]
                  if not y.get("hold") and y.get("project") and _S._is_gpu_req(y)
                  and (y.get("t1") is None or y["t1"] > now)]
                 if nrun is not None else [])
    er_pub = _norm_ext_reg(ext_reg)
    ext_n = max(int(S.get("ext_n") or 0), 1 if (er_pub and er_pub[4]) else 0)
    cc_map = {str(idx[u]): int(v) for u, v in (card_cap or {}).items() if u in idx and _iint(v) and v > 0}
    cu_map = {str(idx[u]): float(v) for u, v in (card_cap_until or {}).items() if u in idx and _fin(v)}
    keep_map = {str(c["i"]): round(float(c["keep"]), 1) for c in S["cards"] if _fin(c.get("keep")) and float(c["keep"]) > 0}
    hw_map = {str(c["i"]): round(float(c.get("hw_total") or c.get("total") or 0.0), 1)
              for c in S["cards"]
              if float(c.get("hw_total") or c.get("total") or 0.0) > _S._card_cap(c) + 1e-6}
    ocpu = float(S["cpu"]) if (_fin(S.get("cpu")) and float(S["cpu"]) > _C.VOID_CPU) else None
    repairs = {k: dict(_CR.room_entry(h), cards=["*" if u == "*" else "c%d" % idx[u] for u in h["cards"] if u == "*" or u in idx])
               for k, h in _CR.active(S.get("holds"), now).items()}
    return {**({"repairs": repairs} if repairs else {}), "cards": [[c["i"], _S._card_cap(c), c["free"], flag(c)] for c in S["cards"]], "ng": _S.snap_ngpus(S),
            **({"hw_vram": hw_vram} if hw_vram else {}),
            **({"model": model} if model else {}),
            **({"ext_n": ext_n} if ext_n else {}),
            **({"ext_reg": er_pub} if er_pub else {}),
            **({"renew_resume": S["renew_resume"]} if S.get("renew_resume") else {}),
            **({"target_pause": S["target_pause"]} if S.get("target_pause") else {}),
            **({"cc": cc_map} if cc_map else {}),
            **({"cu": cu_map} if cu_map else {}),
            **({"keep": keep_map} if keep_map else {}),
            **({"hw": hw_map} if hw_map else {}),
            **({"ocpu": round(ocpu, 2)} if ocpu is not None else {}),
            **({"ext_ours": ext_ours} if ext_ours else {}),
            "cap": S.get("cpu_cap"), "cpu": S.get("cpu_room"), "mem": None if S.get("room") is None else [S["room"], S["margin"], S.get("limit")],
            **({"mem_anon": S["mem_anon"]} if S.get("mem_anon") is not None else {}),
            **({"ram_shrink_off": S["ram_shrink_off"]} if S.get("ram_shrink_off") else {}),
            **({"kept": True} if S.get("kept") or S.get("guest") else {}),
            **({"ram_hint": ram_hint} if ram_hint else {}),
            **({"est_t1": est_t1} if est_t1 else {}),
            **({"job_util": job_util} if job_util else {}),
            **({"reclaim": rec_map} if rec_map else {}),
            **({"vrel": vrel_idx} if vrel_idx else {}),
            **({"live_cards": live_cards} if live_cards else {}),
            **({"ps_d0": ps_d0_map} if ps_d0_map else {}),
            **({"ps_k": ps_k_map} if ps_k_map else {}),
            **({"ps_cr": ps_cr_map} if ps_cr_map else {}),
            **({"proj": proj_map} if proj_map else {}),
            "tags": dict(S.get("tags") or {}), "os": S.get("os"), "jobs": jobs, "nrun": kept_run,
            **({"nkeep": kept_run + kept_b} if kept_b else {}),
            **({"priv": priv} if priv else {}),
            **({"plan_runs": plan_runs} if plan_runs else {}), **({"cut": [cut[0], bool(cut[1])]} if cut else {})}


def _room_count(v, key):
    n = v.get(key)
    return n if _iint(n) and n >= 0 else None


def room_key(v, prev=None, anchors=None):
    """容量和时间相对上次发布的锚点防抖。截止和门控保留原值。"""
    if not v:
        return None

    def stable(k, val, step):
        return _plan_sample(prev, anchors, k, val, step)

    m = lambda t: None if t is None else round(t / 60)
    rows = []
    for n, y in _P.decode_room_jobs(v.get("jobs")):
        y.update(t0=stable(("start", n), y["t0"], 60), t1=stable(("end", n), y["t1"], 60),
                 vram=[round(x / 256) for x in y["vram"]], ram=round(y["ram"]), cpu=round(y["cpu"]))
        rows.append((n, _P.encode_room_job(y)))
    pr = [(r[0], round(r[1], 3), m(r[2]), m(r[3])) for r in v.get("plan_runs") or ()]
    cards = [[c[0], c[1], stable(("free", c[0]), c[2], VRAM_PLAN_STEP_MB), c[3]] for c in v.get("cards") or ()]
    base = {k: val for k, val in v.items() if k not in ("mem_anon", "est_t1", "cards", "job_util", "reclaim", "ps_d0", "ps_cr", "ext_reg", "priv", "cu", "keep", "hw", "ocpu")}
    extra = {}
    if v.get("mem"):
        base["mem"] = [stable("mem", v["mem"][0], RAM_PLAN_STEP_GB)] + list(v["mem"][1:])
    if "cpu" in v:
        base["cpu"] = stable("cpu", v["cpu"], CPU_PLAN_STEP)
    if isinstance(v.get("live_cards"), dict):
        base["live_cards"] = {k: stable(("share", k), n, _S.PEER_SHARE_PLAN_STEP) for k, n in v["live_cards"].items() if _fin(n)}
    if isinstance(v.get("cu"), dict):
        extra["cu"] = {k: m(val) for k, val in v["cu"].items() if _fin(val)}
    if isinstance(v.get("keep"), dict):
        extra["keep"] = {k: round(float(val) / 64) for k, val in v["keep"].items() if _fin(val) and float(val) > 0}
    if isinstance(v.get("hw"), dict):
        extra["hw"] = {k: round(float(val) / 64) for k, val in v["hw"].items() if _fin(val) and float(val) > 0}
    if _fin(v.get("ocpu")) and float(v["ocpu"]) > _C.VOID_CPU:
        extra["ocpu"] = True
    if isinstance(v.get("priv"), list):
        limit = _room_count(v, "nrun")
        if limit is None:
            limit = _room_count(v, "nkeep")
        live = {n for n, _ in rows if limit is None or n < limit}
        extra["priv"] = [
            [pl.get("p"), pl.get("par") or 1, m(pl.get("s")), pl.get("al"), _priv_ri(pl.get("ri"), live),
             pl.get("wp"), m(pl.get("gu")), bool(pl.get("ge")), pl.get("gp"), pl.get("pl") or 0, bool(pl.get("cn")),
             [[r[0], r[1], round(r[2]), round(r[3]), round(r[4]), r[5], r[6], None if r[7] is None else round(r[7]),
               None if r[8] is None else round(r[8]), r[9],
               ({ok: (round(ov / 5) if ok == "u" and _fin(ov) else _cr_coarse(ov) if ok == "cr" else m(ov) if ok == "rs" and _fin(ov) else ov)
                 for ok, ov in r[10].items()} if len(r) > 10 and isinstance(r[10], dict) else None)]
              for r in pl.get("j") or () if isinstance(r, (list, tuple)) and len(r) >= 10]]
            for pl in v["priv"] if isinstance(pl, dict)]
    er = _norm_ext_reg(v.get("ext_reg"))
    if er:
        extra["ext_reg"] = ([round(er[0] / 600), [[c[0], round(c[1] / 256), round(c[2] / 256), c[3]] + ([c[4]] if len(c) >= 5 else []) for c in er[1]], round(er[2]), round(er[3]), er[4]]
                            + ([er[5] <= _C.VOID_CPU] if len(er) >= 6 else []))
    if "plan_runs" in v:
        extra["plan_runs"] = pr
    if isinstance(v.get("est_t1"), dict):
        extra["est_t1"] = {k: m(val) for k, val in v["est_t1"].items() if _fin(val)}
    if isinstance(v.get("ps_d0"), dict):
        extra["ps_d0"] = {k: m(val) for k, val in v["ps_d0"].items() if _fin(val)}
    if isinstance(v.get("ps_cr"), dict):
        pcr = {k: cv for k, val in v["ps_cr"].items() for cv in [_cr_coarse(val)] if cv is not None}
        if pcr:
            extra["ps_cr"] = pcr
    if isinstance(v.get("job_util"), dict):
        extra["job_util"] = {k: stable(("util", k), val, 10) for k, val in v["job_util"].items() if _fin(val)}
    if isinstance(v.get("reclaim"), dict):
        extra["reclaim"] = {k: [[m(e[0]), e[1], round(float(e[2]))] + ([m(e[3])] if len(e) >= 4 and _fin(e[3]) else [])
                                for e in evs if isinstance(e, (list, tuple)) and len(e) >= 3 and _fin(e[0]) and _fin(e[2])]
                            for k, evs in v["reclaim"].items()}
    mem = v.get("mem")
    anon = v.get("mem_anon")
    lim = mem[2] if isinstance(mem, (list, tuple)) and len(mem) >= 3 else None
    if isinstance(lim, (int, float)) and not isinstance(lim, bool) and lim > 0 and isinstance(anon, (int, float)) and not isinstance(anon, bool):
        extra["mem_hi"] = float(anon) / float(lim) >= _C.RAM_SHRINK_STOP - 1e-9
    if "ram_hint" in v and isinstance(v["ram_hint"], dict):
        extra["ram_hint"] = {k: [x[0], round(x[1] / 2)] for k, x in v["ram_hint"].items()}
    return json.dumps(dict(base, cards=cards, jobs=rows, **extra), sort_keys=True)


class _RoomHost:
    """积压推演里的一台消费者：shared_room 拼回的快照（形状同 Worker.snapshot，字段见 sched._place）。本机 plan 的各行原样当在跑的，
    积压排上的按 acct_job 记账加进来；放不放得下全由 place 判（place 方法），支持按目标机型号 model 查表估时（#920）。"""

    def __init__(self, v, drop_book=False):
        cards = v.get("cards") or ()
        mem = v.get("mem")
        km = v.get("keep") if isinstance(v.get("keep"), dict) else {}
        hm = v.get("hw") if isinstance(v.get("hw"), dict) else {}
        ocpu_v = float(v["ocpu"]) if (_fin(v.get("ocpu")) and float(v["ocpu"]) > 0) else None
        card_rows = []
        for i, tot, fr, f in cards:
            tot_f = float(tot)
            hv = hm.get(str(i))
            has_vq = _fin(hv) and float(hv) > tot_f + 1e-6
            hw_f = float(hv) if has_vq else tot_f
            card_rows.append({
                "i": i, "uuid": "c%d" % i, "total": hw_f, "hw_total": hw_f, "free": float(fr),
                "keep": float(km[str(i)]) if (_fin(km.get(str(i))) and float(km[str(i)]) > 0) else 0.0,
                **({"vram_cap": tot_f} if has_vq else {}),
                "other": 0.0, "ka": "k" in f,
                "backend": "mps" if "m" in f else None, "unacct_busy": "x" in f,
                "unacct_mb": _C.UNACCT_VRAM_MB if "v" in f else 0.0,
            })
        ext_ours = [
            {"name": str(ex[0] or "旧任务"), "gpus": ["c%d" % i for i in ex[1] if _iint(i)], "hold": False}
            for ex in v.get("ext_ours") or ()
            if isinstance(ex, (list, tuple)) and len(ex) >= 2 and isinstance(ex[1], (list, tuple))
        ]
        self.repairs = dict(v.get("repairs") or {})  # 已发布的预约。at 每次探测只复制届时仍有效的部分
        self.S: dict = {"cards": card_rows,
                  "ngpus": v.get("ng"), "os": v.get("os"), "room": mem and mem[0], "margin": mem[1] if mem else 0.0, "limit": mem and mem[2],
                  "mem_anon": v.get("mem_anon"), "ram_shrink_off": v.get("ram_shrink_off"),
                  "cpu_cap": v.get("cap"), "cpu_room": v.get("cpu"), "jobs": [], "ext": ext_ours, "gp": [], "cpu": ocpu_v, "tags": dict(v.get("tags") or {}),
                  "holds": {}, "owner": {"c%d" % i for i, _, _, f in cards if "o" in f}, "unacct": {"c%d" % i for i, _, _, f in cards if "u" in f},
                  "unacct_info": {"c%d" % i: {"busy": True} for i, _, _, f in cards if "x" in f},
                  "ext_busy": {"c%d" % i for i, _, _, f in cards if "e" in f},
                  "ext_theirs": {"c%d" % i for i, _, _, f in cards if "t" in f}, "who": "对方",
                  "kept": bool(v.get("kept")), "guest": bool(v.get("kept") or v.get("guest")),
                  "ufull_init": {}, "sim_util_gate": True,
                  "cut": tuple(v["cut"]) if v.get("cut") else None, "brief": True, "gangs": {}, "gfirst": {}, "gholds": {}}
        self.renew_resume = v.get("renew_resume")
        self.model = v.get("model")
        self.ext_reg = _norm_ext_reg(v.get("ext_reg"))
        self.ext_t = float(self.ext_reg[0]) if self.ext_reg else None
        self._S_reg = None
        uf_cards = {"c%d" % i for i, _, _, f in cards if "f" in f}
        self.ext_n = max(int(v.get("ext_n") or 0) or len(self.S["owner"] | self.S["unacct"]), 1 if (self.ext_reg and self.ext_reg[4]) else 0)
        self.own, self.waiters = [], {}      # waiters {(项目, 积压任务): (在等它的本机行下标…)}
        hw = v.get("hw_vram")
        self.hw_vram = (float(hw) if isinstance(hw, (int, float)) and not isinstance(hw, bool) and hw > 0
                        else (min((c.get("total") or 0.0) for c in self.S["cards"]) / 1024.0 if self.S["cards"] else None))
        self.nrun = _room_count(v, "nrun")
        rh_map = v.get("ram_hint") if isinstance(v.get("ram_hint"), dict) else {}
        et_map = v.get("est_t1") if isinstance(v.get("est_t1"), dict) else {}
        ju_map = v.get("job_util") if isinstance(v.get("job_util"), dict) else {}
        rc_map = v.get("reclaim") if isinstance(v.get("reclaim"), dict) else {}
        vr_set = set(v.get("vrel") or ()) if isinstance(v.get("vrel"), list) else set()
        d0_map = v.get("ps_d0") if isinstance(v.get("ps_d0"), dict) else {}
        pk_map = v.get("ps_k") if isinstance(v.get("ps_k"), dict) else {}
        cr_map = v.get("ps_cr") if isinstance(v.get("ps_cr"), dict) else {}
        pr_map = v.get("proj") if isinstance(v.get("proj"), dict) else {}
        live_cards = v.get("live_cards") if isinstance(v.get("live_cards"), dict) else {}
        self.unk_n = 0
        self.own_index = {}  # 原行号 → 过滤坏行后的下标；旁表按原行号读取，推演按 own 下标访问
        nkeep = _room_count(v, "nkeep")
        cut_n = nkeep if nkeep is not None and nkeep >= (self.nrun or 0) else self.nrun
        for n, y in _P.decode_room_jobs(v.get("jobs"), cut_n if drop_book else None):
            self.own_index[n] = len(self.own)
            gs = ["c%d" % i for i in y["gpus"]]
            rh = rh_map.get(str(n))
            u_y = {"cores": 0.0} if y["idle"] else {}
            if isinstance(rh, (list, tuple)) and len(rh) >= 2:
                u_y = dict(u_y, ram_peak=float(rh[1]))
                y["ram_src"] = rh[0]
            et = et_map.get(str(n))
            extra_y = {}
            if y["t1"] is None and _fin(et):
                extra_y["est_t1"], extra_y["est_end"] = float(et), True
                if not y["hold"]:
                    self.unk_n += 1
            jv = ju_map.get(str(n))
            if _fin(jv) and float(jv) > 0:
                extra_y["util"] = float(jv)
            rvs = rc_map.get(str(n))
            if isinstance(rvs, list):
                cleaned_r = []
                for e in rvs:
                    if isinstance(e, (list, tuple)) and len(e) >= 3 and _fin(e[0]) and _fin(e[2]):
                        cleaned_r.append([float(e[0]), e[1], float(e[2])])
                        if e[1] == "vram" and len(e) >= 4 and _fin(e[3]) and float(e[3]) > 0:
                            extra_y["_vtail_s"] = float(e[3])
                if cleaned_r:
                    extra_y["reclaim"] = cleaned_r
            if n in vr_set:
                extra_y["vrel"] = True
            d0_v = d0_map.get(str(n))
            if _fin(d0_v) and float(d0_v) > 0:
                extra_y["_ps_d0"] = float(d0_v)
            pk_v = pk_map.get(str(n))
            if isinstance(pk_v, dict):
                km = {int(k): float(fv) for k, fv in pk_v.items() if str(k).isdigit() and _fin(fv) and float(fv) > 0}
                if km:
                    extra_y["_ps_k"] = km
            cr_n = _norm_cr_spec(cr_map.get(str(n)))
            if cr_n is not None:
                extra_y["_ps_cr"] = cr_n
            pr_y = pr_map.get(str(n))
            n_cards = live_cards.get(str(n))
            if y["hold"] or n in vr_set:
                n_cards = 0.0
            elif not _fin(n_cards):
                vr_l = y["vram"]
                vr = sum(vr_l) / (1024.0 * len(gs)) if gs and isinstance(vr_l, list) else 0.0
                n_cards = _S.card_share(y["ngpu"], vr, y.get("excl"), self.hw_vram, _S.snap_ngpus(self.S), jv)
            self.own.append(dict(y, key="_room%d" % n, lane=None, project=pr_y if isinstance(pr_y, str) and pr_y else None,
                                 gpus=gs, vram=dict(zip(gs, y["vram"])), hold=bool(y["hold"]),
                                 use=u_y, cards=n_cards, **extra_y))
            for p, w in y.get("wait") or ():
                self.waiters[(p, w)] = self.waiters.get((p, w), ()) + (self.own_index[n],)
        if self.nrun is not None:
            self.nrun = sum(i < self.nrun for i in self.own_index)
        _init_ufull(self.S, self.own, uf_cards, limit=self.nrun)
        self.card_cap = {"c%s" % k: int(val) for k, val in v["cc"].items() if str(k).isdigit() and _iint(val) and val > 0} if isinstance(v.get("cc"), dict) else None
        self._cu_raw = {"c%s" % k: float(val) for k, val in v["cu"].items() if str(k).isdigit() and _fin(val)} if isinstance(v.get("cu"), dict) else {}
        self.cap_init_lanes, self.cap_until, self.cap_self_lanes, self._cc_ready = {}, dict(self._cu_raw), set(), False
        self.jobs, self.ends_at, self.ver, self.memo, self.why, self.code, self.firm, self.res = [], [], 0, {}, None, None, True, False

    def init_cc(self, now):
        self.cap_init_lanes, self.cap_until = _init_card_cap(self.own, self.card_cap, self._cu_raw, now, limit=self.nrun)
        self.cap_self_lanes = {next(iter(ls)) for ls in self.cap_init_lanes.values() if len(ls) == 1}
        self._cc_ready = True

    def _base_snap(self, t):
        if self.ext_reg and t >= self.ext_t:
            if self._S_reg is None:
                s0 = self.S
                s2 = dict(s0, cards=[dict(c) for c in s0["cards"]], owner=set(s0["owner"]), unacct=set(s0["unacct"]),
                          unacct_info=dict(s0.get("unacct_info") or {}))
                for sk in ("ext_busy", "ext_theirs"):
                    if isinstance(s0.get(sk), set):
                        s2[sk] = set(s0[sk])
                _apply_ext_reg(s2, self.ext_reg)
                self._S_reg = s2
            return self._S_reg
        return self.S

    def apply_ext_reg(self, t):
        if not self.ext_reg or t < self.ext_t:
            return False
        self.S = self._base_snap(t)
        self._S_reg = self.ext_reg = self.ext_t = None
        self.ver += 1
        self.memo.clear()
        return True

    def times(self):
        """本机 plan 的各行释放、稳态回收与外部占用回归事件时刻：积压推演的事件。"""
        ts = [_rel_t1(y) for y in self.own if _rel_t1(y) is not None]
        if self.renew_resume:
            ts.append(self.renew_resume)
        ts.extend(h["until"] for h in self.repairs.values())
        ts += [ev[0] for y in self.own for ev in (y.get("reclaim") or ())]
        if self.ext_t is not None:
            ts.append(self.ext_t)
        ts += [u for u in self.cap_until.values() if _fin(u)]
        return ts

    def skip(self, x):
        """放积压行 x 时不算占用的本机 plan 行（下标）：它们（直接或隔几层 after=）在等 x，本来就要 x 跑完才开跑；
        算进去就成了依赖反馈，几遍推演越推越晚（Codex 审查 P2）。对别的积压行它们照常占着（第四次复盘）。"""
        return self.waiters.get((x.get("project"), x.get("name")), ())

    def active_at(self, t):
        return [_S.reclaimed_job(y, t) for y in self.own if (y["t0"] is None or y["t0"] <= t) and (_rel_t1(y) is None or _rel_t1(y) > t)]

    def at(self, t, end=None, x=None):
        """t 起跑、end 前跑完的一行眼里的快照（#920/#921）。"""
        S, sk = self._base_snap(t), set(self.skip(x)) if x is not None else ()
        S["jobs"] = [_S.reclaimed_job(y, t) for y in [y for n, y in enumerate(self.own) if n not in sk] + self.jobs
                     if (_rel_t1(y) is None or _rel_t1(y) > t) and (end is None or y["t0"] is None or y["t0"] < end)]
        S["holds"], S["gholds"] = _CR.active(self.repairs, t), {}
        return S

    def spec_for(self, x, cache=None):
        """按目标物理机型号 self.model 适配任务 x 的 dur / cut / c_ref（#920/#962）。"""
        if not x.get("hold") and self.model and x.get("durk") and getattr(x["durk"], "_has_model", False):
            dm, dc, _ = _ps_dur_info(x["durk"], 1, self.model, x.get("dur"), x.get("cut"), cache, fallback_cr=x.get("c_ref", 1.0))
            cr = _ps_cr_of(x["durk"], dm, self.model, cache, fallback_cr=x.get("c_ref", 1.0))
            if dm != x.get("dur") or dc != x.get("cut") or _cr_sig(cr) != _cr_sig(x.get("c_ref")):
                nx = dict(x, dur=dm, cut=dc)
                if cr is not None:
                    nx["c_ref"] = cr
                else:
                    nx.pop("c_ref", None)
                return nx
        return x

    def place(self, x, t, end=None, _spec_done=False, cache=None, gpu_cpu_dyn=0.0, bar_u=None, indices=None):
        """x 此刻在这台放不放得下（准入核心 place 判）：返回 (快照, 卡, 预计结束) 或 None（原因记在 why）。"""
        if self.ext_reg and self.ext_reg[4] and t < self.ext_t:
            self.why, self.code, self.firm, self.res = "借来的主机：对方超出预留，暂不放行", "ext_gpu", True, True
            return None
        xh = x if _spec_done else self.spec_for(x, cache=cache)
        if (xh["dur"] is not None and not _fin(xh["dur"])) or (end is not None and not _fin(end)):
            self.why, self.code, self.firm, self.res = "预计时长无效", None, False, False
            return None
        e = end if end is not None else None if xh["dur"] is None else t + xh["dur"] * 60
        self.firm = True
        if self.card_cap and not self._cc_ready:
            self.init_cc(t)
        while True:
            _check_budget()
            S = self.at(t, e, xh)
            xh_c, _, why_g = _apply_sim_gates(xh, S, t, card_cap=self.card_cap,
                                              cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes)
            if xh_c is None:
                self.why, self.code, self.res = why_g, "card_cap", False
                return None
            if indices:
                xh_c = _prefer_cards(xh_c, indices, S, cache, self.model)
            S["gpu_cpu_dyn"] = float(gpu_cpu_dyn) if gpu_cpu_dyn else 0.0
            try:
                cs, why, res = _S.place(xh_c, S, t)
            finally:
                S["gpu_cpu_dyn"] = 0.0
            if cs is None:
                self.why, self.code, self.res = why, S.get("code"), bool(res)
                return None
            self.firm, self.res = False, False
            if end is not None:
                return S, cs, end
            cut_u = S.get("cut")
            # 空卡沿用 _fit 的首次屏障判定。拼卡直接复核有效分钟数，避免从绝对时刻反算丢精度。
            limit = bar_u if cs else None
            if cut_u or S["holds"] or limit is not None:
                cs, d, _, fcode, fwhy, fres = _cut_bar_retry(xh_c, S, t, cs, cut_u=cut_u, bar_u=limit,
                                                             model=self.model, cache=cache)
                if cs is None:
                    self.why, self.code, self.res = fwhy, fcode or "cut", bool(fres)
                    return None
            else:
                d, _ = _dur_cut_on(xh_c, S, cs, model=self.model, cache=cache)
            t1 = None if d is None else t + d * 60
            if t1 is not None and not _fin(t1):
                self.why, self.code = "预计时长无效", None
                return None
            if e is None or (t1 is not None and t1 <= e):
                return S, cs, t1
            e = t1

    def ready_at(self, x, t, end_lim, cache=None):
        """沿本机未结束任务释放点与稳态回收事件前瞻最早可满足等待，返回 (0, wait_s)/(1, unk_n)/None（#920/#921）。"""
        sv = (self.why, self.code, self.firm, self.res)
        try:
            xh = self.spec_for(x, cache=cache)
            if xh["dur"] is not None and not _fin(xh["dur"]):
                return None
            sk = set(self.skip(xh))
            live = [y for n, y in enumerate(self.own) if n not in sk and (_rel_t1(y) is None or _rel_t1(y) > t)]
            live += [y for y in self.jobs if _rel_t1(y) is None or _rel_t1(y) > t]
            evs_set = {_rel_t1(y) for y in live if _rel_t1(y) is not None and t < _rel_t1(y) <= end_lim}
            evs_set.update(ev[0] for y in live for ev in (y.get("reclaim") or ()) if t < ev[0] <= end_lim)
            if self.ext_t is not None and t < self.ext_t <= end_lim:
                evs_set.add(self.ext_t)
            evs_set.update(h["until"] for h in self.repairs.values() if t < h["until"] <= end_lim)
            evs_set.update(u for u in self.cap_until.values() if _fin(u) and t < u <= end_lim)
            # 这里只裁去已经到点的事件，实际时长留给选卡时复核。
            cut_u = None if xh["hold"] else self.S.get("cut")
            if cut_u and _P.cut_block(t, cut_u, 0):
                return None
            evs = sorted(ev for ev in evs_set if not cut_u or not _P.cut_block(ev, cut_u, 0))
            for ev_t in evs:
                if self.place(xh, ev_t, _spec_done=True, cache=cache) is not None:
                    return (0, float(ev_t - t))
            unk = [y for y in live if _rel_t1(y) is None and not y.get("hold") and not _C.idle_job(y)]
            unk_ext = [ex for ex in (self.S.get("ext") or ()) if isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex)]
            if unk or unk_ext:
                known = [y for y in live if _rel_t1(y) is not None]
                hold_ext = [ex for ex in (self.S.get("ext") or ()) if not (isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex))]
                unk_n = len(unk) + len(unk_ext)
                for ev_t in [t] + evs:
                    if self.ext_reg and self.ext_reg[4] and ev_t < self.ext_t:
                        continue
                    S0 = dict(self._base_snap(ev_t), ext=hold_ext)
                    xh_u = xh
                    e = None if xh_u["dur"] is None else ev_t + xh_u["dur"] * 60
                    while True:
                        _check_budget()
                        S0["jobs"] = [_S.reclaimed_job(y, ev_t) for y in known if _rel_t1(y) > ev_t and (e is None or y["t0"] is None or y["t0"] < e)]
                        S0["holds"], S0["gholds"] = {}, {}
                        ug_u = _util_gate_mode(xh_u, S0["jobs"])
                        cs_u = _S.place(dict(xh_u, _util_gate=ug_u) if ug_u else xh_u, S0, ev_t)[0]
                        if cs_u is None:
                            break
                        if not cut_u:
                            return (1, unk_n)
                        cs_u, d_u, _, _, _, _ = _cut_bar_retry(dict(xh_u, _util_gate=ug_u) if ug_u else xh_u, S0, ev_t, cs_u,
                                                               cut_u=cut_u, model=self.model, cache=cache)
                        if cs_u is None:
                            break
                        t1_u = None if d_u is None else ev_t + d_u * 60
                        if t1_u is not None and not _fin(t1_u):
                            break
                        if e is None or (t1_u is not None and t1_u <= e):
                            return (1, unk_n)
                        e = t1_u
            return None
        finally:
            self.why, self.code, self.firm, self.res = sv

    def until(self, t):
        """t 之后这台第一次腾出资源或触发稳态回收的时刻（没有为无穷）：放不下的行到那时再试。"""
        ts = self.times() + [_rel_t1(y) for y in self.jobs if _rel_t1(y) is not None]
        ts += [ev[0] for y in self.jobs for ev in (y.get("reclaim") or ())]
        return min((u for u in ts if u > t), default=float("inf"))


_UNSET = object()


def host_can_hold(st, pid, project, list_pk=None, name=None, *, now=None, dur_min=_UNSET):
    """共有算力池/域单点预约排空（#798/#908）的候选主机资格唯一判定：
    主机状态 st 健康且正在消费来源 pid 下项目 project 的共享清单、已报 shared_room，无满盘闸门（disk_gate）、
    内存闸门（gate）、借用整机退让（guest.block）或挡住该项目的持久临时指令（drain / pause / guest target / 已过或不足以跑完的 deadline），
    且该清单与该行在 st 上未被整条阻塞或行级前置条件挡住（shared_lists.drain / !take、waiting 的 miss / held / dep / elsewhere）时返回 True。"""
    if not isinstance(st, dict) or not st.get("shared_room"):
        return False
    if not _P.consumes(st, pid, project) or _C.SHARED_CAP not in (st.get("caps") or ()):
        return False
    if (st.get("disk_gate") or {}).get("on") or (st.get("gate") or {}).get("on"):
        return False
    if (st.get("guest") or {}).get("block"):
        return False
    raw_t = now if now is not None else st.get("t")
    t_ref = float(raw_t) if _fin(raw_t) and raw_t > 0 else 0.0
    overrides = [o for o in st.get("overrides") or () if isinstance(o, dict)]
    if _P.override_hit(overrides, project, t_ref, shared=pid, skip_deadline=True):
        return False
    cut = _P.cutoff(o for o in overrides if _fin(o.get("at")) and o["at"] > 0)
    if cut:
        # 未传时长只核截止是否已到；明确传 None 表示无估时，须看所有截止的许可。
        if dur_min is not _UNSET and dur_min is not None and not _fin(dur_min):
            return False
        if dur_min is _UNSET or (not t_ref and dur_min is not None):
            dur_min = 0
        if _P.cut_block(t_ref, cut, dur_min):
            return False
    if list_pk:
        for sl in st.get("shared_lists") or ():
            if isinstance(sl, dict) and sl.get("pool") == pid and _P.path_key(_P.list_path(sl.get("root"), sl.get("jobs"))) == list_pk:
                if sl.get("drain") or (not sl.get("take") and not sl.get("empty")):
                    return False
                break
        for w in st.get("waiting") or ():
            if not isinstance(w, dict) or w.get("kind", "queue") != "queue":
                continue
            if not (w.get("root") and w.get("queue")):
                continue
            if _P.path_key(_P.list_path(w.get("root"), w.get("queue"))) != list_pk:
                continue
            wn = w.get("name")
            if wn is None:
                return False
            if name is not None and wn == name and (w.get("miss") or w.get("held") or w.get("dep") or w.get("elsewhere")):
                return False
    return True


def room_run_snap(st, t_ref):
    """将 peer 状态 st 还原为仅含此刻在跑任务与外部实况的 place 快照（#798）：
    复用 _RoomHost(shared_room)，按 nrun（旧版 worker 缺 nrun 时按 t0 <= t_ref + 1）剔除私有队列未来 plan 行，
    并补入 st.gpu_procs（外部进程与停不了的保活）、st.room.other_cpu 与 st.external，使 intruders 判定与真放行 100% 等价。"""
    view = st.get("shared_room")
    if not isinstance(view, dict):
        return None
    H = _RoomHost(view)
    if H.nrun is not None:
        raw_jobs = H.own[:H.nrun]
    else:
        raw_jobs = [y for y in H.own if y["t0"] is None or y["t0"] <= t_ref + 1.0]
    jobs = [y for y in raw_jobs if y["t1"] is None or y["t1"] > t_ref]
    uid_to_c = {}
    uid_to_i = {}
    for g in _P.admission_info(st.get("info") or {}).get("gpus") or ():
        if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None:
            uid_to_c[g["uuid"]] = "c%d" % g["i"]
            uid_to_i[g["uuid"]] = g["i"]
    ka_stuck = (st.get("keepalive") or {}).get("stuck")
    gp = []
    for g in st.get("gpu_procs") or ():
        if not isinstance(g, dict):
            continue
        ow = g.get("owner")
        if ow == "other" or (ow == "keepalive" and _K.ka_card_stuck(ka_stuck, uid_to_i.get(g.get("uuid")))):
            gp.append(dict(g, uuid=uid_to_c.get(g.get("uuid"), g.get("uuid")), _j=None))
    if "external" in st:
        ext = []
        for e in st.get("external") or ():
            if not isinstance(e, dict):
                continue
            ext.append(dict(e, gpus=[uid_to_c.get(u, u) for u in (e.get("gpus") or ())], hold=bool(e.get("hold"))))
    else:
        ext = list(H.S.get("ext") or ())
    other_cpu = (st.get("room") or {}).get("other_cpu")
    return dict(H.S, jobs=jobs, ext=ext, gp=gp, cpu=other_cpu, holds=dict(H.repairs), gholds={}, brief=True, sim_util_gate=False, ufull_init={})


def host_ready_wait(S_run, x, t_ref):
    """计算一台主机在仅含此刻在跑任务的快照 S_run 下，自其自身时钟参考时刻 t_ref 起预计最早何时能满足任务 x（#798）：
    完全复用唯一准入核心 sched._place，仅遍历当前在跑任务的已知结束事件点（至多 J+1 步）。
    返回：
    - (0, wait_s)：已知预计等待秒数（wait_s >= 0.0，0.0 表示此刻立即可放行）；
    - (1, unk_n)：硬件、外部条件与已知任务截止约束（cut）均满足、仅被 unk_n 个未知时长（t1 is None）在跑任务挡住；
    - None：本机硬件放不下（nofit_*）、外部进程占着（*_theirs / ext_gpu）、无卡、超推演视界或腾空前已过截止（cut）。"""
    if not S_run:
        return None
    x_probe = dict(x, allowed=None, no_hold=None, hold_eta=None)
    cur_jobs = [y for y in (S_run.get("jobs") or ()) if y["t1"] is None or y["t1"] > t_ref]
    repairs = _CR.active(S_run.get("holds"), t_ref)
    S0 = dict(S_run, jobs=list(cur_jobs), holds=dict(repairs), gholds={}, brief=True)
    cs, _, res = _S.place(x_probe, S0, t_ref)
    if cs is not None:
        return (0, 0.0)
    if not res and S0.get("code") not in ("tag", "crash_hold"):
        return None
    unk = [y for y in cur_jobs if y["t1"] is None and not y.get("hold") and not _C.idle_job(y)]
    unk_ext = [ex for ex in (S_run.get("ext") or ()) if isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex)]
    hold_ext = [ex for ex in (S_run.get("ext") or ()) if not (isinstance(ex, dict) and not ex.get("hold") and not _C.idle_job(ex))]
    unk_n = len(unk) + len(unk_ext)
    if x_probe.get("excl") == "host" and not repairs:
        active = [y for y in cur_jobs if not y.get("hold") and not _C.idle_job(y)]
        if active or unk_ext:
            t_known = max((y["t1"] for y in active if y["t1"] is not None), default=t_ref)
            if t_known < t_ref:
                t_known = t_ref
            if t_known - t_ref > _C.FORECAST_S:
                return None
            if not unk_n:
                rem = [y for y in cur_jobs if y["t1"] is None or y["t1"] > t_known]
                Si = dict(S_run, jobs=rem, holds=dict(repairs), gholds={}, brief=True)
                cs, _, _ = _S.place(x_probe, Si, t_known)
                if cs is not None:
                    return (0, float(t_known - t_ref))
                if Si.get("code") == "cut" or not rem:
                    return None
            else:
                # 未知与已知混跑（含未知时长旧队列 S_run["ext"]）：保留已知活跃任务最早腾空时刻 t_known 校验截止与外部约束，避免过截止主机误入未知档
                rem_k = [y for y in cur_jobs if y["t1"] is not None and y["t1"] > t_known]
                Se = dict(S_run, jobs=rem_k, ext=hold_ext, holds=dict(repairs), gholds={}, brief=True)
                cs, _, _ = _S.place(x_probe, Se, t_known)
                if cs is not None:
                    return (1, unk_n)
                if Se.get("code") == "cut" or not rem_k:
                    return None
    times = sorted({y["t1"] for y in cur_jobs if y["t1"] is not None and y["t1"] > t_ref}
                   | {h["until"] for h in repairs.values()})
    for ev_t in times:
        if ev_t - t_ref > _C.FORECAST_S:
            break
        rem = [y for y in cur_jobs if y["t1"] is None or y["t1"] > ev_t]
        Si = dict(S_run, jobs=rem, holds=dict(repairs), gholds={}, brief=True)
        cs, _, _ = _S.place(x_probe, Si, ev_t)
        if cs is not None:
            return (0, float(ev_t - t_ref))
        if Si.get("code") == "cut":
            break
    if unk_n:
        # 乐观假设未知时长任务（含本方旧队列 S_run["ext"]）先结束，但保留全部已知在跑任务及其最早腾空时刻与截止约束（cut）
        known_only = [y for y in cur_jobs if y["t1"] is not None]
        for ev_t in [t_ref] + [u for u in times if u - t_ref <= _C.FORECAST_S]:
            rem_k = [y for y in known_only if y["t1"] > ev_t]
            Se = dict(S_run, jobs=rem_k, ext=hold_ext, holds=dict(repairs), gholds={}, brief=True)
            cs, _, _ = _S.place(x_probe, Se, ev_t)
            if cs is not None:
                return (1, unk_n)
            if Se.get("code") == "cut":
                break
    return None


SPEC_ID = ("name", "deps", "deps_any", "durk")   # job_spec 里不进 spec_key 的：身份、依赖（积压推演另判）与开跑后才用的时长函数（dur_on）


def spec_key(r):
    """积压推演里“同一类行”的键（job_spec 的一行）：除 SPEC_ID 外 job_spec 的全部字段，job_spec 加了字段自动跟上，不手列 place 看哪些。
    backlog_sched 的放不下缓存（同一类的在一台放不下，到那台下一次变之前不再问 place）与 backlog_next 的去重都按它。"""
    return tuple((f, tuple(sorted(v.items())) if isinstance(v, dict) else tuple(v) if isinstance(v, list) else v)
                 for f, v in sorted(r.items()) if f not in SPEC_ID)


class _BacklogRunner:
    """算力池共享清单与私有队列统一堆多机推演状态机（backlog_sched 的纯结构拆分，行为严格等价，#920）。"""

    def __init__(self, now, lists, views, ends=None, dead=(), horizon=None, on_dep=None, pol=None, focus=None,
                 use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None,
                 reasons=None, init_holds=None, live_out=None, use_priv=True, priv_out=None, priv_host=None, prev_place=None):
        self.now, self.lists, self.views, self.dead = now, lists, views, dead
        self.prev_place = prev_place or {}
        self.horizon = _C.FORECAST_S if horizon is None else horizon
        self.on_dep, self.pol = on_dep, pol or _C.POLICY
        self.focus, self.use0 = set(focus or ()), dict(use or {})
        self.cuse0 = None if cuse is None else dict(cuse)
        self.sim_uacc = _S.DecayAcc(self.pol["hl"], now)
        self.sim_cacc = _S.DecayAcc(self.pol["hl"], now) if self.cuse0 is not None else None
        self.pwait = set(peer_wait or ())
        self.live_ram, self.reasons, self.live_out = live_ram, reasons, live_out
        self.use_priv, self.priv_out, self.priv_host = use_priv, priv_out, priv_host
        self.ends, self.out = dict(ends or {}), []
        self.active_peer = []
        self.active_sim = []
        self.first_tick, self.init_done = True, False
        self.prev_t, self.prev_contended = now, False
        self.launched_n, self.fluid_from = 0, None
        self.prev_hold, self.rmemo, self.ps_cache = {}, {}, {}
        self.fl_sig_memo, self.fl_fail = {}, None
        self.ev = []
        all_lists = self._init_peers_and_priv(peer_runs)
        self.dep_targets = _fluid_dep_targets(all_lists)
        self.dset = _sim_dead_deps([dict(L, jobs=L["_priv_dep_rows"]) if L.get("_priv_dep_rows") else L for L in all_lists], self.ends, dead, dead_deps)
        self.has_repairs = any(v.repairs for v in self.H.values())
        self._init_lanes(all_lists, init_holds)
        self._bind_own_runs()
        # 先绑定在跑任务，再按车道逐机恢复候选资格，单机暂停不能拖慢同池其他主机。
        self.resume = []
        if any(v and v.get("target_pause") for v in views.values()):
            for s in self.st:
                times = {h: _resume_at(views[h], s["L"], now) for h in s["hosts"]}
                if any(at > now for at in times.values()):
                    self.resume.append((s, times))
                    self.ev.extend(times.values())

    @staticmethod
    def _pgate(L, cur_t):
        if not L.get("_priv"):
            return None, None, None, False
        gu = L.get("gpar_until")
        if gu is not None and cur_t >= gu:
            return gu, None, None, False
        return gu, L.get("wpar"), L.get("gpar"), bool(L.get("gpar_empty"))

    def _init_peers_and_priv(self, peer_runs):
        now, views, pol = self.now, self.views, self.pol
        sc = pol.get("pool_hosts")
        sc_set = None if sc is None else set(sc)
        all_peer = list(peer_runs or ())
        has_priv = {h for h, v in views.items() if self.use_priv and isinstance(v, dict) and isinstance(v.get("priv"), list)}
        for h, v in views.items():
            if not v or h in has_priv or (sc_set is not None and h not in sc_set):
                continue
            for row in v.get("plan_runs") or ():
                if isinstance(row, (list, tuple)) and len(row) >= 4 and row[0] and row[1] and row[1] > 0:
                    all_peer.append((row[0], row[1], row[2], row[3], []))
        for row in all_peer:
            if not (isinstance(row, (list, tuple)) and len(row) >= 4 and row[0]):
                continue
            for part in _S.run_parts(row):
                if part[1] <= 0:
                    continue
                if part[3] is not None and part[3] <= now:
                    self.sim_uacc.add(*part, now)
                else:
                    self.active_peer.append(part)
        self.H = {h: _RoomHost(v, drop_book=h in has_priv) for h, v in views.items() if v}
        all_lists, priv_lists = list(self.lists), []
        for h in sorted(has_priv):
            if h not in self.H:
                continue
            Vh = self.H[h]
            priv_lists.extend(_unpack_priv(h, views[h]["priv"], Vh, now))
            if Vh.nrun is not None and len(Vh.own) > Vh.nrun and (sc_set is None or h in sc_set):
                for y in Vh.own[Vh.nrun:]:
                    t1_y = _rel_t1(y)
                    if y.get("hold") or not y.get("project") or not _S._is_gpu_req(y) or (t1_y is not None and t1_y <= now):
                        continue
                    rc = y["cards"]
                    if rc > 0:
                        self.active_peer.append((y["project"], rc, now if y.get("t0") is None else y["t0"], t1_y, []))
        for L in priv_lists:
            for nm in L.get("_priv_nms") or ():
                self.ends.pop((L["project"], nm), None)
            for r in L["jobs"]:
                self.ends.pop((L["project"], r["name"]), None)
        all_lists.extend(priv_lists)
        return all_lists

    def _init_lanes(self, all_lists, init_holds):
        now, horizon, H = self.now, self.horizon, self.H
        ev = self.ev
        ev += [u for x in H.values() for u in x.times()]
        ev += [y["t0"] for x in H.values() for y in x.own if y.get("t0") is not None and now < y["t0"] < now + horizon]
        ev += [row[2] for row in self.active_peer if row[2] is not None and now < row[2] < now + horizon]
        ev += [row[3] for row in self.active_peer if row[3] is not None and now < row[3] < now + horizon]
        self.st = []
        for L in sorted(all_lists, key=lambda L: (L["since"], L["key"])):
            j_sample = L["jobs"] or [b[1] for b in (L.get("_chunks") or ())]
            def_cards = next(
                (float(x["cards"]) if isinstance(x.get("cards"), (int, float)) and not isinstance(x.get("cards"), bool) and x["cards"] > 0
                 else float(x["ngpu"])
                 for x in j_sample
                 if not x.get("hold") and ((isinstance(x.get("cards"), (int, float)) and not isinstance(x.get("cards"), bool) and x["cards"] > 0)
                                           or (isinstance(x.get("ngpu"), (int, float)) and not isinstance(x.get("ngpu"), bool) and x["ngpu"] > 0))),
                0.0 if any(not x.get("hold") for x in j_sample) else 1.0,
            )
            run, vuse0, r_hosts = [], 0.0, L.get("run_hosts") or ()
            for ri, x in enumerate(L.get("run") or ()):
                if len(x) >= 4 and isinstance(x[3], (int, float)) and not isinstance(x[3], bool):
                    rc = float(x[3])
                else:
                    rc = 0.0 if _C.is_hold(x[1]) else def_cards
                est_f = bool(len(x) >= 5 and x[4])
                hr0 = r_hosts[ri] if ri < len(r_hosts) else (x[5] if len(x) >= 6 else None)
                h_r = hr0 if isinstance(hr0, str) and hr0 else None
                run.append([x[0], x[1], x[2], rc, est_f, h_r])
                if not _C.is_hold(x[1]) and (x[2] is None or x[2] > now):
                    dm = _C.DEFAULT_CHARGE_MIN if x[2] is None else max(0.0, (x[2] - now) / 60.0)
                    vuse0 += _S.charge_hours(rc, dm) if rc > 0 else (dm / 60.0)
            ev += [x[2] for x in run]
            gu0, ew0, eg0, ege0 = self._pgate(L, now)
            if gu0 is not None and now < gu0 < now + horizon and (ew0 or eg0 or ege0):
                ev.append(gu0)
            par_l = L.get("par") or 1
            dead_i = {i for i, x in enumerate(L["jobs"]) if par_l > 1 and (L["project"], x["name"]) in self.dset}
            self.st.append({"L": L, "hosts": [h for h in sorted(L.get("hosts") or ()) if h in H], "run": run, "left": list(range(len(L["jobs"]))),
                            "chunks": L.get("_chunks"), "cpos": 0, "dead_i": dead_i, "dead_blocked": None, "vuse": vuse0,
                            "vseen": any(not _C.is_hold(x[1]) and (x[2] is None or x[2] > now) for x in run),
                            "since": L["since"], "row_since": {},
                            "base_rs": dict(L["row_since"]) if isinstance(L.get("row_since"), dict) else None,
                            "blocked": None, "late_blocked": None, "gang": None, "never": None, "why": None,
                            "r_wait": False, "r_caps": {}, "r_cut": set(), "r_fair": 0, "r_est": sum(1 for x in run if x[4]),
                            "dk": [_DP.dep_keys(x, L["project"]) for x in L["jobs"]], "sk": [spec_key(x) for x in L["jobs"]]})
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
                nm, ent, h_r = rn[1], (lk_s, rn), rn[5]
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
                if y.get("_run_ref") is not None or (V.nrun is not None and jidx >= V.nrun):
                    continue
                pr_y, nm = y.get("project"), y.get("name")
                if pr_y is not None:
                    ent = run_host_id.get((h_id, pr_y, nm)) or run_any_id.get((pr_y, nm))
                else:
                    ent = ((run_host_nm.get((h_id, nm)) if hc.get(nm) == 1 else None)
                           or (run_any_nm.get(nm) if all_nm_cnt.get(nm) == 1 else None))
                if ent:
                    y["lane"], y["_run_ref"] = ent
                    if pr_y is None:
                        y["project"] = ent[1][0]
                elif pr_y is None and all_nm_cnt.get(nm) == 1:
                    ep = ends_by_name.get(nm)
                    if ep:
                        y["project"] = ep
            if V.card_cap:
                V.init_cc(now)
                self.ev += [u for u in V.cap_until.values() if _fin(u) and now < u < now + horizon]
            _S.apply_reclaims([y for y in V.own if (y["t0"] is None or y["t0"] <= now) and (_rel_t1(y) is None or _rel_t1(y) > now)], now)
            _ps_init_live(V.own, now, model=V.model, cache=self.ps_cache, active=V.active_at(now))

    def _make_ps_updater(self, h_id, V, push):
        def _upd(y, new_t1, new_vrel_t):
            _ps_apply_t1(y, new_t1, new_vrel_t, self.ends, ends_at=V.ends_at)
            if self.live_out is not None and y.get("_own_i") is not None:
                lk_o = y["_own_i"]
                prev_l = self.live_out.get(lk_o)
                self.live_out[lk_o] = (new_t1, new_vrel_t if new_vrel_t is not None else (prev_l[1] if prev_l else None))
            V.ver += 1
            for rk in [rk for rk in self.rmemo if rk[0] == h_id]:
                del self.rmemo[rk]
            for ts_p in (new_t1, new_vrel_t):
                if ts_p is not None and ts_p > self.prev_t:
                    push(ts_p)
        return _upd

    def _cur_active_runs(self, cur_t):
        return ([(p, n) for p, n, a, b in self.active_sim if a <= cur_t and (b is None or b > cur_t)]
                + [(row[0], row[1]) for row in self.active_peer if row[2] <= cur_t and (row[3] is None or row[3] > cur_t)])

    def _is_contended_at(self, cur_t, cur_cands):
        wp = _S.wait_gpu_projs(cur_cands)
        if cur_t <= self.now + 1e-6 and self.pwait:
            wp |= self.pwait
        return _S.contended_from(self.pol, self._cur_active_runs(cur_t), wp, now=cur_t)

    def _cand_job(self, s_c, r_c, cur_t):
        L_c = s_c["L"]
        _, ew_c, eg_c, ege_c = self._pgate(L_c, cur_t)
        return dict(r_c, key=_Q.run_key(L_c, r_c["name"]), lane=L_c["key"], project=L_c["project"],
                    allowed=L_c.get("allowed"), par=L_c.get("par") or 1, par_lvl=L_c.get("par_lvl") or 0,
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
        pref = _near_place(self.prev_place.get(key), x, self.now, t)
        if pref:
            h = self.priv_host if L.get("_priv") else pref[0]
            if h in s["hosts"]:
                return h, pref[1], pref[2]
        return None

    def _prefer_place(self, x, t, got, pref, can_wait):
        """以本轮首次可行为基准，原机不能降低装箱优先级或增加拼卡耗时。只在无竞争时短等。"""
        h, V, _, cs, end = got
        target, indices, limit = pref
        dest = self.H[target]
        if (self.has_repairs or x.get("wpar_lim") is not None
                or _P.card_fit_rank(len(dest.S["cards"]), x["ngpu"]) != _P.card_fit_rank(len(V.S["cards"]), x["ngpu"])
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

    def _fit(self, s, x, t, k, end=None, barriers=None, res_hosts=None, bar_hits=None, bar_own=None, dyn_cands=None, yielded=None, pref=None):
        """x 此刻在哪台、哪几张卡放得下（经 _RoomHost.place 问准入核心 place，带单点屏障回填与纯 CPU 动态让核校验，#921）。"""
        H, pol, reasons, ps_cache = self.H, self.pol, self.reasons, self.ps_cache
        ng_need = int(x.get("ngpu") or 0)
        need_dyn = bool(dyn_cands and not x.get("hold") and _S.job_ngpu(x) == 0)
        hosts = s["hosts"] if ng_need <= 0 or len(s["hosts"]) <= 1 else sorted(
            s["hosts"], key=lambda h: (_P.card_fit_rank(len(H[h].S["cards"]), ng_need), h))
        if self.has_repairs:
            hosts = sorted(hosts, key=lambda h: not _CR.match(H[h].repairs, x, t))
        try_cut, try_caps = set(), {}
        has_md = bool(x.get("durk") and getattr(x["durk"], "_has_model", False))
        chk_bar = barriers and not x.get("hold")
        ug_k = x.get("lane") if (x.get("par") or 1) > 1 or x.get("cap_new") else None
        al_k = None if x.get("allowed") is None else tuple(x["allowed"])
        nrun_l = sum(1 for rx in s["run"] if rx[2] is None or rx[2] > t) if (x.get("gpar") or x.get("wpar_lim") is not None) else 0
        if x.get("gpar") and ng_need > 0 and nrun_l >= x["gpar"]:
            s["why"] = "并行清单的门槛此刻不给加要卡的行（卡吃满）"
            if reasons is not None:
                s["r_caps"]["card_cap"] = s["r_caps"].get("card_cap", 0) + 1
            return None
        for h in hosts:
            V = H[h]
            xh, al_h = (V.spec_for(x, cache=ps_cache) if (V.model and has_md) else x), al_k
            if x.get("wpar_lim") is not None:
                w_al, w_ok = _dyn_wpar_allowed(xh, V.at(t, None, xh), nrun_l)
                if not w_ok:
                    s["why"] = "容器在限流：先减线程，不在这台多开车道"
                    if reasons is not None:
                        try_caps["cpu"] = try_caps.get("cpu", 0) + 1
                    continue
                if w_al != xh.get("allowed"):
                    xh, al_h = dict(xh, allowed=w_al), tuple(w_al)
            dyn = 0.0
            if need_dyn:
                h_reqs = [c_d for c_d in dyn_cands if h in c_d["s"]["hosts"]]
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
            b = barriers.get(h) if chk_bar else None
            ug_h = ug_k or (x.get("lane") if x.get("lane") in V.cap_self_lanes else None)
            al_m = (al_h, round(dyn, 2)) if dyn > 0 else al_h
            mk = (k, V.skip(x), ug_h, al_m) if xh is x else (k, V.skip(x), ug_h, al_m, xh.get("dur"), xh.get("cut"))
            m = V.memo.get(mk) if not V.repairs else None
            memo_hit = bool(m and m[0] == V.ver and t < m[1])
            if b is not None and not _S.fits_before(t, xh["dur"], b[0]):
                if memo_hit:
                    if yielded is not None and dyn > 0 and not m[2] and m[3] in _C.CPU_CODES:
                        yielded[0] = True
                    if res_hosts is not None and (m[2] or m[3] == "tag"):
                        res_hosts.append(h)
                    continue
                if bar_hits is not None and b[1] and bar_own is not None and _S.reason_owner(pol, b[1]) != bar_own:
                    if V.place(xh, t, end, _spec_done=True, cache=ps_cache, gpu_cpu_dyn=dyn) is not None:
                        bar_hits.add(b[1])
                        if res_hosts is not None:
                            res_hosts.append(h)
                    else:
                        if V.firm:
                            V.memo[mk] = (V.ver, V.until(t), V.res, V.code)
                        if yielded is not None and dyn > 0 and not V.res and V.code in _C.CPU_CODES:
                            yielded[0] = True
                        if res_hosts is not None and (V.res or V.code == "tag"):
                            res_hosts.append(h)
                        if reasons is not None:
                            if V.code == "cut":
                                try_cut.add(h)
                            else:
                                sub = _cap_sub(V.code)
                                if sub:
                                    try_caps[sub] = try_caps.get(sub, 0) + 1
                    continue
                if res_hosts is not None:
                    res_hosts.append(h)
                continue
            if memo_hit:
                if yielded is not None and dyn > 0 and not m[2] and m[3] in _C.CPU_CODES:
                    yielded[0] = True
                if res_hosts is not None and (m[2] or m[3] == "tag"):
                    res_hosts.append(h)
                continue
            got = V.place(xh, t, end, _spec_done=True, cache=ps_cache, gpu_cpu_dyn=dyn,
                          bar_u=b[0] if b is not None else None, indices=pref[1] if pref and h == pref[0] else None)
            if got is not None:
                return (h, V) + got
            if b is not None and V.code == "bar_ps":
                if bar_hits is not None:
                    bar_hits.add(b[1])
                if res_hosts is not None:
                    res_hosts.append(h)
                continue
            if V.firm:
                V.memo[mk] = (V.ver, V.until(t), V.res, V.code)
            if yielded is not None and dyn > 0 and not V.res and V.code in _C.CPU_CODES:
                yielded[0] = True
            if res_hosts is not None and (V.res or V.code == "tag"):
                res_hosts.append(h)
            s["why"] = V.why
            if reasons is not None:
                if V.code == "cut":
                    try_cut.add(h)
                else:
                    sub = _cap_sub(V.code)
                    if sub:
                        try_caps[sub] = try_caps.get(sub, 0) + 1
        if reasons is not None:
            s["r_cut"].update(try_cut)
            for sub, cnt in try_caps.items():
                s["r_caps"][sub] = s["r_caps"].get(sub, 0) + cnt
        return None

    def _pick_barrier(self, x, t, sk_i, res_hosts, bk, barriers):
        """单点预约屏障选举（复用 pool_hold_pick + RESERVE_REUSE，每机至多承接最高优屏障，#921）。"""
        has_md = bool(x.get("durk") and getattr(x["durk"], "_has_model", False))
        dk_id = id(x["durk"]) if x.get("durk") else None
        ug_k = x.get("lane") if (x.get("par") or 1) > 1 or x.get("cap_new") else None
        al_k = None if x.get("allowed") is None else tuple(x["allowed"])
        cands_h = {}
        for h in res_hosts:
            V = self.H[h]
            xh = V.spec_for(x, cache=self.ps_cache) if (V.model and has_md) else x
            ug_h = ug_k or (x.get("lane") if x.get("lane") in V.cap_self_lanes else None)
            rk = (h, sk_i, V.skip(x), xh.get("dur"), xh.get("cut"), dk_id, ug_h, al_k)
            c = self.rmemo.get(rk) if RESERVE_REUSE else None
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
                rt = V.ready_at(xh, t, self.now + self.horizon, cache=self.ps_cache)
                abs_u = (t + rt[1]) if (rt is not None and rt[0] == 0) else None
                if RESERVE_REUSE:
                    self.rmemo[rk] = (V.ver, len(V.ends_at), abs_u, rt, V.until(t), t)
            if rt is not None:
                cands_h[h] = rt
        if not cands_h:
            return
        h_hold = _P.pool_hold_pick(cands_h, self.prev_hold.get(bk) or (), _C.POOL_HOLD_HYST_S, _C.POOL_HOLD_BUCKET_S)
        if h_hold is None:
            return
        self.prev_hold[bk] = [h_hold]
        if h_hold not in barriers:
            rt = cands_h[h_hold]
            barriers[h_hold] = ((t + rt[1]) if rt[0] == 0 else None, x.get("project"), x.get("lane"), x.get("excl"), x.get("ngpu") or 0)

    def _refill_priv(self, s, need):
        ch = s.get("chunks")
        if not ch:
            return
        L, cpos, par_l = s["L"], s["cpos"], s["L"].get("par") or 1
        # 远端折叠计数可达上亿。只展开一个合法并行窗口，未消费的块留到后续事件。
        need = min(need, _C.PAR_MAX)
        while len(s["left"]) < need and cpos < len(ch):
            _check_budget()
            blk = ch[cpos]
            rem, base, oi, nm_o, rs_o, zsp = blk
            idx = len(L["jobs"])
            nm = nm_o if nm_o else "_p%d_%d" % (L["_priv_pi"], oi + 1)
            r = dict(base, name=nm, _orig_i=oi, **({"_zsp": zsp} if zsp > 1 else {}))
            L["jobs"].append(r)
            s["dk"].append(_DP.dep_keys(r, L["project"]))
            s["sk"].append(spec_key(r))
            if par_l > 1 and (L["project"], nm) in self.dset:
                s["dead_i"].add(idx)
                if s["dead_blocked"] is None:
                    s["dead_blocked"] = idx
            else:
                s["left"].append(idx)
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
        return bool(s.get("chunks") or any(i not in s["dead_i"] for i in s["left"]))

    def _keep_going(self, cur_t):
        if any(any(i not in s["dead_i"] for i in s["left"]) for s in self.st if not s["L"].get("_priv")):
            return True
        if self.priv_out is not None and self.priv_host and any(self._hl(s) for s in self.st if s["L"].get("_priv") and s["L"]["hosts"] == [self.priv_host]):
            return True
        if any((x[2] is None or x[2] > cur_t) for s in self.st if not s["L"].get("_priv") for x in s["run"]) and any(self._hl(s) for s in self.st if s["L"].get("_priv")):
            return True
        return any(_ps_needs_clock(V.jobs, cur_t, V.own) or _ps_needs_clock(V.own, cur_t, V.jobs) for V in self.H.values())

    def _collect_cands(self, t, push):
        cands = []
        for s in self.st:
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
            nrun = sum(1 for x in s["run"] if x[2] is None or x[2] > t)
            win, first_dead = _Q.pick_window_indices(s["left"], L["jobs"], L["project"], par_l, win_par - nrun, self.dset)
            if first_dead is not None and s["dead_blocked"] is None:
                s["dead_blocked"] = first_dead
            if win:
                s["blocked"] = s["late_blocked"] = s["gang"] = None
            base_rs = s["base_rs"]
            for i in win:
                r, dk = L["jobs"][i], s["dk"][i]
                rs = s["row_since"].get(i)
                if rs is None:
                    if base_rs is not None:
                        rs = base_rs.pop(r["name"], t)
                    else:
                        rs = s["since"] if not self.init_done else t
                    s["row_since"][i] = rs
                d = _DP.dep_end(dk, rs, self.ends, self.dead) if dk else None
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
                cands.append({"s": s, "i": i, "r": r, "d": d, "dk": dk, "project": L["project"], "name": r["name"],
                              "hold": r["hold"], "ngpu": r["ngpu"], "excl": r["excl"], "since": eff_since, "lkey": L["key"]})
        if cands:
            ready_l, vmin = {c["lkey"] for c in cands}, {}
            for s in self.st:
                if not s["vseen"]:
                    continue
                if s["L"]["key"] not in ready_l and not any((x[2] is None or x[2] > t) and not _C.is_hold(x[1]) for x in s["run"]):
                    continue
                p = s["L"]["project"]
                if p not in vmin or s["vuse"] < vmin[p]:
                    vmin[p] = s["vuse"]
            for c in cands:
                s = c["s"]
                if not s["vseen"]:
                    p = s["L"]["project"]
                    if t > self.now and p in vmin and s["vuse"] < vmin[p]:
                        s["vuse"] = vmin[p]
                    s["vseen"] = True
        self.init_done = True
        return cands

    def _tick_advance(self, t, push):
        if self.first_tick:
            self.first_tick = False
        else:
            pt = self.prev_t
            ff = self.fluid_from
            self.fluid_from = None
            pt_ev = pt if ff is None else ff
            if self.cuse0 is not None and self.prev_contended and t > pt:
                for p, n, a, b in self.active_sim:
                    s0 = max(pt, a)
                    e = t if b is None else min(t, b)
                    if e > s0:
                        self.sim_cacc.add(p, n, s0, e, t)
                for row in self.active_peer:
                    p, n, a, b = row[:4]
                    s0 = max(pt, a)
                    e = t if b is None else min(t, b)
                    if e > s0:
                        self.sim_cacc.add(p, n, s0, e, t)
            keep_sim = []
            for row in self.active_sim:
                p, n, a, b = row
                if b is not None and b <= t:
                    self.sim_uacc.add(p, n, a, b, t)
                else:
                    keep_sim.append(row)
            self.active_sim[:] = keep_sim
            keep_peer = []
            for row in self.active_peer:
                p, n, a, b = row[:4]
                if b is not None and b <= t:
                    self.sim_uacc.add(p, n, a, b, t)
                else:
                    keep_peer.append(row)
            self.active_peer[:] = keep_peer
            if t > pt_ev:
                for s in self.st:
                    s["run"] = [x for x in s["run"] if x[2] is None or x[2] >= t]
                for h_id, V in self.H.items():
                    done_v = [y for y in V.jobs if _rel_t1(y) is not None and _rel_t1(y) <= t]
                    V.jobs = [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t]
                    dirty = {u for y in done_v if not y.get("hold") for u in (y.get("gpus") or ())}
                    ch_j, vr_j = _S.apply_reclaims(V.jobs, t)
                    own_act = [y for y in V.own if (y["t0"] is None or y["t0"] <= t) and (_rel_t1(y) is None or _rel_t1(y) > t)]
                    ch_o, vr_o = _S.apply_reclaims(own_act, t)
                    dirty |= vr_j | vr_o
                    own_ch = ch_j or ch_o
                    for y in V.own:
                        rt1, t0_y = _rel_t1(y), y.get("t0")
                        if not y.get("hold") and ((rt1 is not None and pt_ev < rt1 <= t) or (t0_y is not None and pt_ev < t0_y <= t and (rt1 is None or rt1 > t))):
                            dirty.update(y.get("gpus") or ())
                    act_all = own_act + V.jobs
                    for y in own_act:
                        t0_y, rt1 = y.get("t0"), _rel_t1(y)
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
                        if abs(new_t1 - rt1) > 1e-6:
                            self.prev_t = t
                            new_vt = None
                            if y.get("_vtail_s") and y.get("reclaim"):
                                for ev in y["reclaim"]:
                                    if ev[1] == "vram":
                                        ev[0] = new_vt = max(float(t) + 1e-3, new_t1 - y["_vtail_s"])
                                        break
                            self._make_ps_updater(h_id, V, push)(y, new_t1, new_vt)
                    if own_ch:
                        V.ver += 1
                        for rk in [rk for rk in self.rmemo if rk[0] == h_id]:
                            del self.rmemo[rk]
                    while dirty:
                        _check_budget()
                        self.prev_t = t
                        d_now, dirty = dirty, set()
                        _ps_recalc(V.active_at(t) + V.jobs, t, d_now, model=V.model, cache=self.ps_cache, on_update=self._make_ps_updater(h_id, V, push))
                        done_e = [y for y in V.jobs if _rel_t1(y) is not None and _rel_t1(y) <= t]
                        if done_e:
                            V.jobs = [y for y in V.jobs if _rel_t1(y) is None or _rel_t1(y) > t]
                            dirty |= {u for y in done_e if not y.get("hold") for u in (y.get("gpus") or ())}
                        for y in own_act:
                            rt1 = _rel_t1(y)
                            if rt1 is not None and rt1 <= t and not y.get("hold"):
                                dirty.update(y.get("gpus") or ())
                        own_act = [y for y in own_act if _rel_t1(y) is None or _rel_t1(y) > t]
            self.prev_t = t
        for h_id, V in self.H.items():
            changed = V.ext_t is not None and t >= V.ext_t and V.apply_ext_reg(t)
            if V.renew_resume and t >= V.renew_resume:
                V.S["cut"] = None
                V.renew_resume = V._S_reg = None
                V.ver += 1
                V.memo.clear()
                changed = True
            if changed:
                for rk in [rk for rk in self.rmemo if rk[0] == h_id]:
                    del self.rmemo[rk]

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
        if self.cuse0 is not None:
            cu = {p: v * d_fac for p, v in self.cuse0.items()}
            for p, v in self.sim_cacc.value(t).items():
                cu[p] = cu.get(p, 0.0) + v
            if cur_contended:
                fut = [(p, n, t, b, []) for p, n, a, b in self.active_sim if a <= t and (b is None or b > t)]
                fut += [(row[0], row[1], t, row[3], []) for row in self.active_peer if row[2] <= t and (row[3] is None or row[3] > t)]
                if fut:
                    cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
        else:
            cu = None
        return u, cu, cur_contended

    def _commit_launch(self, t, push, best, x, got, act_load, u, cu, cur_contended):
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
        yj = dict(_S.acct_job(dict(x, cards=cards_on), cs, t, t1, S["cpu_cap"], _S.snap_ngpus(S)),
                  **({"cap_new": True} if x.get("cap_new") else {}),
                  **_ps_job_meta(r, c_ref=x.get("c_ref") if x.get("c_ref") is not None else r.get("c_ref")))
        yj_rc = dict(yj, name=r["_bn"]) if r.get("_bn") else yj
        rc = _S.job_reclaim_events(yj_rc, t, S, live_ram=self.live_ram, tail_min=r.get("v_tail"), end_t=t1, is_new=True)
        if yj_rc is not yj and yj_rc.get("_vtail_s"):
            yj["_vtail_s"] = yj_rc["_vtail_s"]
        if rc:
            yj["reclaim"] = rc
        yj["_ea_i"] = len(V.ends_at)
        V.jobs.append(yj)
        V.ends_at.append(t1)
        V.ver += 1
        for ts_p in [t1] + [ev[0] for ev in rc]:
            push(ts_p)
        if not L.get("_priv"):
            gone = [[rx[0], rx[1]] for rx in s["run"] if rx[2] == t] if t > L["since"] else []
            eo = {"key": x["key"], "lane": L["key"], "name": r["name"], "project": L["project"], "t0": t, "t1": t1,
                  "gpus": [c["i"] for c in cs], "host": h_id, "gpu_n": 0 if r["hold"] else r["ngpu"], "excl": r["excl"], "after": gone[:3]}
            yj["_out"] = eo
            self.out.append(eo)
        elif self.priv_out is not None and h_id == self.priv_host:
            gone = [[y["project"], y["name"]] for y in V.jobs + V.own if y.get("project") and not y.get("hold") and _rel_t1(y) == t] if t > best["since"] else []
            pe = {"project": L["project"], "name": r["name"], "t0": t, "t1": t1, "gpus": [c["i"] for c in cs], "after": gone[:3]}
            yj["_out"] = pe
            oi_p = r.get("_orig_i", i)
            self.priv_out[("z", L["_priv_pi"], oi_p, r["_zsp"]) if r.get("_zsp", 1) > 1 else (L["_priv_pi"], oi_p)] = pe
        self.ends[(L["project"], r["name"])] = t1
        if t1 is None and s["never"] is None:
            s["never"] = r
        rref = [L["project"], r["name"], t1, 0.0 if r["hold"] else cards_on, False, h_id]
        yj["_run_ref"] = rref
        s["run"].append(rref)
        if not r["hold"]:
            if t1 is None or t1 > t:
                ll_cur = act_load[L["key"]]
                ll_cur[0] += cards_on
                ll_cur[1] += 1
            dm_l = _C.DEFAULT_CHARGE_MIN if t1 is None else max(0.0, (t1 - t) / 60.0)
            s["vuse"] += _S.charge_hours(cards_on, dm_l) if cards_on > 0 else (dm_l / 60.0)
        s["left"].remove(i)
        tot_dirty = False
        if not r["hold"] and L["project"] and cards_on > 0:
            d_min = None if t1 is None else max(0.0, (t1 - t) / 60.0)
            ch = _S.charge_hours(cards_on, d_min)
            if t1 is None or t1 > t:
                yj["_asim"] = [L["project"], cards_on, t, t1]
                self.active_sim.append(yj["_asim"])
            if ch > 0:
                u[L["project"]] = u.get(L["project"], 0.0) + ch
                if cu is not None and cur_contended:
                    cu[L["project"]] = cu.get(L["project"], 0.0) + ch
                tot_dirty = True
        if not r["hold"] and cs:
            _ps_launch_hook(yj, r, cs, V.active_at(t) + V.jobs, t, t1, V.model, self.ps_cache, self._make_ps_updater(h_id, V, push))
        self.launched_n += 1
        return t1, tot_dirty

    def _tick_dispatch(self, t, cands, u, cu, cur_contended, push):
        pol, focus, reasons = self.pol, self.focus, self.reasons
        tried, cpu_yielded, barriers, bar_fair, placed_owners = set(), set(), {}, set(), set()
        cont_placed, tot, ckeys, act_load = False, None, None, {}
        for s in self.st:
            ac, ar = 0.0, 0
            for x in s["run"]:
                if (x[2] is None or x[2] > t) and not _C.is_hold(x[1]):
                    ac += x[3]
                    ar += 1
            act_load[s["L"]["key"]] = [ac, ar]
        while True:
            _check_budget()
            avail = [c for c in cands if (c["lkey"], c["i"]) not in tried]
            if not avail:
                break
            if tot is None or ckeys is None:
                if tot is None:
                    tot = _P.person_use(pol, cu if cu is not None else u)
                ckeys = {(c["lkey"], c["i"]): _S.fair_key(c, focus, pol, u, tot) for c in avail}
            w0 = min(avail, key=lambda c: (ckeys[(c["lkey"], c["i"])], c["lkey"], c["i"]))
            repair_cand = None
            if self.has_repairs:
                for c in avail:
                    x0 = self._cand_job(c["s"], c["r"], t)
                    if any(_CR.match(self.H[h].repairs, x0, t) for h in c["s"]["hosts"]):
                        repair_cand = c
                        break
            win_proj = w0["project"]
            if win_proj:
                same_p = [c for c in avail if c["project"] == win_proj]
                best = min(same_p, key=lambda c: (
                    (round(act_load[c["lkey"]][0], 4), act_load[c["lkey"]][1], round(c["s"]["vuse"], 4)),
                    ckeys[(c["lkey"], c["i"])][4], 0 if c["s"]["L"].get("_priv") else len(c["s"]["hosts"]), c["lkey"], c["i"],
                ))
            else:
                best = w0
            best = repair_cand or best
            s, i, r, d, dk = best["s"], best["i"], best["r"], best["d"], best["dk"]
            L = s["L"]
            x = self._cand_job(s, r, t)
            eff_excl_x = _P.effective_excl(x.get("ngpu"), x.get("excl"), x.get("share_gpu"))
            can_bar = not r["hold"] and (t - best["since"] >= pol["cap"] or eff_excl_x in ("gpu", "host"))
            res_hs = [] if can_bar else None
            own_c = _S.reason_owner(pol, L["project"]) if (reasons is not None and L["project"]) else None
            bhits = set() if (reasons is not None and barriers and cur_contended and own_c is not None and L["key"] not in bar_fair) else None
            dyn_cs = (sorted((c for c in avail if c is not best and not c["hold"] and c["ngpu"] > 0),
                             key=lambda c: (ckeys[(c["lkey"], c["i"])], c["lkey"], c["i"]))
                      if (not r["hold"] and _S.job_ngpu(x) == 0) else None)
            y_box = [False] if dyn_cs else None
            pref = self._preference(s, x, t) if self.prev_place else None
            got = self._fit(s, x, t, s["sk"][i], max(t, d) if r["hold"] and dk else None,
                            barriers=barriers or None, res_hosts=res_hs, bar_hits=bhits, bar_own=own_c, dyn_cands=dyn_cs, yielded=y_box, pref=pref)
            if got is None:
                if reasons is not None:
                    s["r_wait"] = True
                    if bhits and own_c is not None and any(_S.reason_owner(pol, bp) != own_c for bp in bhits if bp):
                        bar_fair.add(L["key"])
                if can_bar and res_hs:
                    self._pick_barrier(x, t, s["sk"][i], res_hs, (best["lkey"], i), barriers)
                tried.add((best["lkey"], i))
                if y_box and y_box[0]:
                    cpu_yielded.add((best["lkey"], i))
                continue
            if pref and not barriers:
                can_wait = not tried and len(self.st) == 1 and all(s["sk"][c["i"]] == s["sk"][i] for c in avail)
                got = self._prefer_place(x, t, got, pref, can_wait)
                if got is None:
                    self.deferred = True
                    break
            if cpu_yielded:
                tried -= cpu_yielded
                cpu_yielded.clear()
            if reasons is not None:
                if t > best["since"]:
                    s["r_wait"] = True
                if cur_contended and L["project"]:
                    own_p = _S.reason_owner(pol, L["project"])
                    if own_p is not None:
                        placed_owners.add(own_p)
                        cont_placed = True
            t1, tot_dirty = self._commit_launch(t, push, best, x, got, act_load, u, cu, cur_contended)
            if tot_dirty:
                tot = None
            ckeys = None
            if t1 is not None and t1 <= t:
                tried.clear()
                barriers.clear()
            cands = self._collect_cands(t, push)
            if not cur_contended and cands and self._is_contended_at(t, cands):
                cur_contended = True
                if cu is not None:
                    fut = [(p, n, t, b, []) for p, n, a, b in self.active_sim if a <= t and (b is None or b > t)]
                    fut += [(row[0], row[1], t, row[3], []) for row in self.active_peer if row[2] <= t and (row[3] is None or row[3] > t)]
                    if fut:
                        cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
                    tot = None
        if reasons is not None and (cont_placed or bar_fair) and tried:
            bumped = set()
            for c in cands:
                if (c["lkey"], c["i"]) not in tried or c["lkey"] in bumped or not c["project"]:
                    continue
                own_c = _S.reason_owner(pol, c["project"])
                if c["lkey"] in bar_fair or (cont_placed and own_c is not None and any(po != own_c for po in placed_owners)):
                    c["s"]["r_fair"] += 1
                    bumped.add(c["lkey"])
        return cands, barriers, u, cu, cur_contended

    def _tick(self, t, push):
        _check_budget()
        self._tick_advance(t, push)
        for s, times in self.resume:
            s["hosts"] = [h for h, at in times.items() if at <= t]
        if self.has_repairs:
            for v in self.H.values():
                v.repairs = _CR.active(v.repairs, t)
            self.has_repairs = any(v.repairs for v in self.H.values())
        cands = self._collect_cands(t, push)
        if not cands:
            if self.cuse0 is not None:
                self.prev_contended = self._is_contended_at(t, ())
            return self._keep_going(t)
        u, cu, cur_contended = self._compute_share(t, cands)
        self.deferred = False
        cands, barriers, u, cu, _cc = self._tick_dispatch(t, cands, u, cu, cur_contended, push)
        if self.cuse0 is not None:
            self.prev_contended = self._is_contended_at(t, cands)
        if not self._keep_going(t):
            return False
        tj = None if self.deferred else self._try_fluid_bl(t, barriers, cands, u, cu, push)
        return tj if tj is not None else True

    def _bl_peek_hom(self, s, rem_i=None):
        L = s["L"]
        if rem_i is None:
            rem_i = [i for i in s["left"] if i not in s["dead_i"]] if s["dead_i"] else s["left"]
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
        for pos_k, idx in enumerate(s["left"]):
            if idx not in s["dead_i"]:
                s["left"].pop(pos_k)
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
        if s["left"]:
            keep = []
            for idx in s["left"]:
                if left_n > 0 and idx not in s["dead_i"]:
                    left_n -= 1
                else:
                    keep.append(idx)
            s["left"] = keep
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
        t_mile = float(self.now + self.horizon)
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
        for row in self.active_peer:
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
            rem_i = [i for i in s["left"] if i not in s["dead_i"]] if s["dead_i"] else s["left"]
            if rem_i:
                dk0 = s["dk"][rem_i[0]]
                if dk0:
                    d0 = _DP.dep_end(dk0, s["row_since"].get(rem_i[0], s["since"]), self.ends, self.dead)
                    if d0 is not None and d0 > t:
                        t_mile = min(t_mile, float(d0))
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
        own_projs = set(self.pol.get("owner_projects") or ())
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
            ret_by_lane[lk] = [((x[5], dom_l) if (len(x) >= 6 and x[5] is not None) else None, float(x[2]))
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
        if self.cuse0 is not None and fl_cont:
            _fluid_cacc_rows(self.sim_cacc, self.active_sim, t, t_jump)
            _fluid_cacc_rows(self.sim_cacc, self.active_peer, t, t_jump)
        keep_sim = []
        for row in self.active_sim:
            p, n, a, b = row
            if b is not None and b <= t_jump:
                self.sim_uacc.add(p, n, a, b, t_jump)
            else:
                keep_sim.append(row)
        self.active_sim[:] = keep_sim
        keep_peer = []
        for row in self.active_peer:
            p, n, a, b = row[:4]
            if b is not None and b <= t_jump:
                self.sim_uacc.add(p, n, a, b, t_jump)
            else:
                keep_peer.append(row)
        self.active_peer[:] = keep_peer
        for s_all in self.st:
            s_all["run"] = [x for x in s_all["run"] if x[2] is None or x[2] > t_jump]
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
                s_l["vuse"] += (c_on * tot_ds / 3600.0) if c_on > 0 else (tot_ds / 3600.0)
                if s_l["L"]["project"] and c_on > 0 and tb > ta:
                    _fluid_agg_add(proj_agg, (s_l["L"]["project"], h_id), c_on * tot_ds, ta, tb)
            for lid, t0_j, t1_j, cs in di:
                s_l = st_by_k[lid]
                L_l = s_l["L"]
                nm, oi, r_j = self._bl_pop_done(s_l)
                if nm is None:
                    continue
                c_on = host_doms[h_id][fl_info[lid][1]][2]["cards"]
                if not L_l.get("_priv"):
                    self.out.append({"key": _Q.run_key(L_l, nm), "lane": lid, "name": nm, "project": L_l["project"],
                                     "t0": t0_j, "t1": t1_j, "gpus": [c["i"] for c in cs], "host": h_id, "gpu_n": r_j["ngpu"],
                                     "excl": r_j["excl"], "after": []})
                elif self.priv_out is not None and h_id == self.priv_host:
                    self.priv_out[(L_l["_priv_pi"], oi)] = {"project": L_l["project"], "name": nm, "t0": t0_j, "t1": t1_j,
                                                            "gpus": [c["i"] for c in cs], "after": []}
                self.ends[(L_l["project"], nm)] = t1_j
                dm_j = max(0.0, (t1_j - t0_j) / 60.0)
                s_l["vuse"] += _S.charge_hours(c_on, dm_j) if c_on > 0 else (dm_j / 60.0)
                if L_l["project"] and c_on > 0 and t1_j > t0_j:
                    _fluid_agg_add(proj_agg, (L_l["project"], h_id), c_on * (t1_j - t0_j), t0_j, t1_j)
                if self.reasons is not None and t0_j > s_l["since"]:
                    s_l["r_wait"] = True
            for lid, t0_j, t1_j, cs in bi:
                s_l = st_by_k[lid]
                L_l = s_l["L"]
                nm, oi, r_j = self._bl_pop_done(s_l)
                if nm is None:
                    continue
                c_on = host_doms[h_id][fl_info[lid][1]][2]["cards"]
                xh = V.spec_for(dict(r_j, name=nm), cache=self.ps_cache)
                x_b = self._cand_job(s_l, xh, t_jump)
                yj = dict(_S.acct_job(dict(x_b, cards=c_on), cs, t0_j, t1_j, S_h["cpu_cap"], _S.snap_ngpus(S_h)),
                          **({"cap_new": True} if x_b.get("cap_new") else {}),
                          **_ps_job_meta(r_j, c_ref=xh.get("c_ref")))
                yj["_ea_i"] = len(V.ends_at)
                _fluid_attach_ps(yj, xh, t0_j, t1_j, t_jump, model=V.model, cache=self.ps_cache)
                V.jobs.append(yj)
                V.ends_at.append(t1_j)
                push(t1_j)
                if not L_l.get("_priv"):
                    eo = {"key": x_b["key"], "lane": lid, "name": nm, "project": L_l["project"], "t0": t0_j, "t1": t1_j,
                          "gpus": [c["i"] for c in cs], "host": h_id, "gpu_n": r_j["ngpu"], "excl": r_j["excl"], "after": []}
                    yj["_out"] = eo
                    self.out.append(eo)
                elif self.priv_out is not None and h_id == self.priv_host:
                    pe = {"project": L_l["project"], "name": nm, "t0": t0_j, "t1": t1_j, "gpus": [c["i"] for c in cs], "after": []}
                    yj["_out"] = pe
                    self.priv_out[(L_l["_priv_pi"], oi)] = pe
                self.ends[(L_l["project"], nm)] = t1_j
                rref = [L_l["project"], nm, t1_j, c_on, False, h_id]
                yj["_run_ref"] = rref
                s_l["run"].append(rref)
                dm_j = max(0.0, (t1_j - t0_j) / 60.0)
                s_l["vuse"] += _S.charge_hours(c_on, dm_j) if c_on > 0 else (dm_j / 60.0)
                if L_l["project"] and c_on > 0:
                    yj["_asim"] = [L_l["project"], c_on, t0_j, t1_j]
                    self.active_sim.append(yj["_asim"])
                    if self.cuse0 is not None and fl_cont and t_jump > max(t, t0_j):
                        self.sim_cacc.add(L_l["project"], c_on, max(t, t0_j), t_jump, t_jump)
                if self.reasons is not None and t0_j > s_l["since"]:
                    s_l["r_wait"] = True
        for h_id in touched_h:
            V = self.H[h_id]
            V.ver += 1
            V.memo.clear()
            for rk in [rk for rk in self.rmemo if rk[0] == h_id]:
                del self.rmemo[rk]
        _fluid_agg_flush(proj_agg, self.sim_uacc, self.sim_cacc if self.cuse0 is not None else None, t, t_jump, fl_cont)
        if self.reasons is not None and fl_cont and len(fl_info) > 1:
            for lid in fl_info:
                st_by_k[lid]["r_fair"] += 1
        self.launched_n += tot_emitted
        self.fluid_from = t
        self.prev_t = t_jump
        if self.cuse0 is not None:
            self.prev_contended = fl_cont
        return t_jump

    def _try_fluid_bl(self, t, barriers, cands, cur_u, cur_cu, push):
        if self.has_repairs:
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
        fl_cont = _S.contended_from(self.pol, self._cur_active_runs(t) + [(L["project"], 1.0) for L in fl_lanes if L["project"]], (), now=t)
        plan = _P.fluid_plan(fl_lanes, host_t0, t, t_mile, self.pol, cur_u, cur_cu if self.cuse0 is not None else None)
        if not plan:
            return None
        t_jump = plan["t_jump"]
        init_pq_by_vh = {}
        for lid, pm_l in plan["permits"].items():
            for vh_a, rts_a in _P.fluid_assign_init_pq(pm_l, fl_par_map[lid], ret_by_lane.get(lid) or ()).items():
                init_pq_by_vh.setdefault(vh_a, {})[lid] = rts_a
        st_by_k = {s["L"]["key"]: s for s in self.st}
        remote_priv = {lk for lk in fl_info if st_by_k[lk]["L"].get("_priv") and not (self.priv_out is not None and st_by_k[lk]["L"]["hosts"] == [self.priv_host])}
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

    def _build_result(self):
        stuck = {}
        for s in self.st:
            is_p = bool(s["L"].get("_priv"))
            if is_p:
                if not (self.priv_out is not None and self.priv_host and s["L"]["hosts"] == [self.priv_host] and (self._hl(s) or s["dead_blocked"] is not None)):
                    continue
                self._refill_priv(s, 1)
            elif not s["left"]:
                continue
            L, never, k = s["L"], s["never"], s["L"]["key"]
            bi = s["blocked"] if s["blocked"] is not None else (s["dead_blocked"] if s["dead_blocked"] is not None else s["late_blocked"])
            b = None if bi is None else L["jobs"][bi]
            g = None if s["gang"] is None else L["jobs"][s["gang"]]
            g_why = ("%s 是成组 %s 的：共享清单的积压不排成组的行（交给算力池的清单不收 gang=，成组的放到固定主机上跑）" % (g["name"], g["gang"])) if g else None
            fallback = ("领这条共享清单的主机都没报能接多少（还是旧版 worker，或都被临时指令挡住）" if not s["hosts"]
                        else "推演到 %d 天后还没轮到%s" % (self.horizon / 86400, "（最后一次：%s）" % s["why"] if s["why"] else ""))
            sw = _stuck_reason(k, never, b, g, None if is_p else self.on_dep, L["project"], s["dk"][bi] if b else (),
                               ends=self.ends, dead=self.dead, dead_deps=self.dset, horizon_end=self.now + self.horizon,
                               ext_unk=(not is_p and any(x[2] is None for x in s["run"]) and len(s["left"]) == len(L["jobs"])),
                               gang_why=g_why, fallback=fallback)
            if is_p:
                self.priv_out[("stuck", L["_priv_pi"])] = sw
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

    def run(self):
        _P.event_clock(self.now, self._tick, self.ev, self.now + self.horizon)
        return self._build_result()


def backlog_sched(now, lists, views, ends=None, dead=(), horizon=None, on_dep=None,
                  pol=None, focus=None, use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None, live_ram=None, reasons=None, init_holds=None, live_out=None, use_priv=True, priv_out=None, priv_host=None, prev_place=None):
    """算力池共享清单与私有队列统一堆多机推演（详述见 docs/scheduler.md）。"""
    return _BacklogRunner(now, lists, views, ends=ends, dead=dead, horizon=horizon, on_dep=on_dep, pol=pol, focus=focus,
                          use=use, cuse=cuse, peer_runs=peer_runs, peer_wait=peer_wait, dead_deps=dead_deps,
                          live_ram=live_ram, reasons=reasons, init_holds=init_holds,
                          live_out=live_out, use_priv=use_priv, priv_out=priv_out, priv_host=priv_host, prev_place=prev_place).run()


def backlog_next(now, q, view):
    """这台最早何时能接共享清单 q 的一行（spec_key 去重，供 pool_cands 挑积压推演机；详述见 docs/worker.md）。"""
    if not view:
        return None
    best, seen = None, set()
    for r in q["jobs"]:
        k = spec_key(r)
        if r["hold"] or r.get("gang") or k in seen:
            continue
        seen.add(k)
        o, _ = backlog_sched(now, [{"key": q["key"], "project": q["project"], "shared": q.get("shared"), "par": 1, "since": now, "run": [], "hosts": ["_"],
                                    "jobs": [dict(r, deps=[], deps_any=[])]}], {"_": view}, use_priv=False)
        if o and (best is None or o[0]["t0"] < best):
            best = o[0]["t0"]
            if best <= now:                       # 不会更早了
                break
    return None if best is None else round(best)


def lane_end(out, k, n):
    """推演结果 out（simulate 或 backlog_sched 排上的）里车道 k 还没开跑的 n 行最晚何时跑完（调 par 提示比调前调后，#671 PR3）：
    有排不上、不知道何时跑完的为 None。只看还没开跑的行（调 par 只改它们何时开跑；在跑的何时跑完两边一样）。"""
    ts = [e["t1"] for e in out if (e.get("lane") or e["key"]) == k]
    return None if len(ts) < n or None in ts else max(ts)


def backlog_group(sid, project):
    """积压推演分组键（唯一实现，#671）：池按池 id，域按 'domain/<项目>'。"""
    return "%s/%s" % (sid, project) if sid == _P.DOMAIN else sid


def pool_cands(sts, pid, project=None):
    """来源 pid 的积压推演机候选 {主机: (最早 next 或 None, 是否报 fc)}（池优先 whole 成员，域按项目，#671）。"""
    live = {h: st for h, st in sts.items() if _P.consumes(st, pid, project) and _C.SHARED_CAP in (st.get("caps") or ())}
    out = {}
    whole = {} if project is not None else {h: st for h, st in live.items() if _P.consumes(st, pid, whole=True)}
    for h, st in (whole or live).items():
        xs = [x for x in st.get("shared_lists") or () if x.get("pool") == pid and not x.get("drain") and (project is None or x.get("project") == project)]
        ns = [x["next"] for x in xs if x.get("next") is not None]
        out[h] = (min(ns) if ns else None, any(x.get("fc") for x in xs))
    return out


def comp_fc(sts, grp=None, hyst=_C.SHQ_FC_HYST_S):
    """跨池/域连通分量选主（#920）。"""
    all_grp, edges = dict(grp or {}), {g: set() for g in (grp or ())}
    def _add(pid, proj, h):
        if _P.is_source(pid) and (pid != _P.DOMAIN or proj):
            g = backlog_group(pid, proj)
            all_grp.setdefault(g, (pid, proj if pid == _P.DOMAIN else None))
            edges.setdefault(g, set()).add(h)
    for h, st in (sts or {}).items():
        if not isinstance(st, dict) or _C.SHARED_CAP not in (st.get("caps") or ()):
            continue
        sc = st.get("shared_scope")
        if isinstance(sc, dict):
            for pid, ps in sc.items():
                if pid == _P.DOMAIN:
                    for pr in (ps or ()):
                        _add(pid, pr, h)
                elif _P.consumes(st, pid):
                    _add(pid, None, h)
        for x in st.get("shared_lists") or ():
            if isinstance(x, dict) and not x.get("drain"):
                _add(x.get("pool"), x.get("project"), h)
        for pid in st.get("shared_pools") or ():
            if pid != _P.DOMAIN and _P.consumes(st, pid):
                _add(pid, None, h)
    comps, fchs = _P.shared_components(edges), {}
    for c_gs, _ in comps:
        if len(c_gs) == 1:
            fchs[c_gs[0]] = _P.backlog_host(pool_cands(sts, *all_grp[c_gs[0]]), hyst)
            continue
        gc = {g: pool_cands(sts, *all_grp[g]) for g in c_gs}
        ne = [set(v) for v in gc.values() if v]
        cc = {h: (min((gc[g][h][0] for g in c_gs if h in gc[g] and gc[g][h][0] is not None), default=None),
                  any(gc[g][h][1] for g in c_gs if h in gc[g]))
              for h in ((set.intersection(*ne) or set.union(*ne)) if ne else ())}
        fh = _P.backlog_host(cc, hyst)
        for g in c_gs:
            fchs[g] = fh
    return fchs, all_grp, comps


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
            if not _P.consumes(st, q["shared"]) or _C.SHARED_CAP not in (st.get("caps") or []):
                continue
            s = next((x for x in st.get("shared_lists") or [] if _P.same_list(q, x.get("root"), x.get("jobs"))), None)
            if s is not None and not s.get("drain"):
                out[h] = s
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
        peers = dict.fromkeys(h for ps in speers.values() for h in ps if h != self.host)
        views = dict(fc.views) if fc is not None else {h: self._peer_room_fallback(h, self.peer_st[h].get("shared_room"), now, pol) for h in peers}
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
        if extra:
            bl_pol, bl_use = extra["pol"], extra["use"]
            bl_pr = list(extra["runs"]) + list(extra["fallback"]) + _live_runs(base, now)
            if cuse is not None:
                bl_cuse = _S.usage_cuse(bl_pr, now, bl_pol["hl"], extra["cuse"], contended=False)
            if peer_wait is not None:
                bl_pw = set(peer_wait) | extra["wait"]
        bl_kw = {"pol": bl_pol, "focus": focus, "use": bl_use, "cuse": bl_cuse, "peer_runs": bl_pr, "peer_wait": bl_pw, "dead_deps": dead_deps, "live_ram": live_ram, "init_holds": init_holds or None}
        self.blin = (lists, views, dict(ends), bl_kw)   # 这一遍积压推演的输入：调 par 提示照原样换掉 par 再推一次（par_hints）
        self._bl_wait = wait
        self._bl_priv_refs = priv_refs
        if not lists:
            return [], {}
        bl_live = {} if live_out is not None else None
        res = backlog_sched(now, lists, views, ends, self.dead, on_dep=on_dep, reasons=reasons, live_out=bl_live, priv_out=priv_out, priv_host=self.host, prev_place=prev_place, **bl_kw)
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
        grp = {backlog_group(q["shared"], q["project"]): (q["shared"], q["project"] if q["shared"] == _P.DOMAIN else None)
               for q in queues if q.get("shared") and not q.get("drain")}
        sp = self.shared_pools(pol)
        if not grp and not sp:
            return {}, {}, []
        me = {"shared_pools": sp, "shared_scope": self.shared_scope(pol), "caps": list(_C.CAPS),
              "shared_lists": list((getattr(self, "shq", None) or {}).values())}
        sts = dict(self.peer_st, **{self.host: me})
        return comp_fc(sts, grp, _C.SHQ_FC_HYST_S)

    def _proxy_shared_queues(self, queues, fchs, all_grp, pol):
        own_k, sc, out = {q["key"] for q in queues}, self.shared_scope(pol), []
        for g, fh in sorted(fchs.items()):
            if fh != self.host or g not in all_grp:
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
            if c[3] == self.host:
                continue
            pend_c = None if c[3] not in self.peer_st else (self.peer_ends.get(c[3]) or {}).get((q["project"], c[0]))
            ec = None
            est_c = False
            if c[3] in self.peer_st:
                pst = self.peer_st[c[3]]
                pj = next((j for j in pst.get("running") or ()
                           if isinstance(j, dict) and j.get("kind", "queue") == "queue"
                           and j.get("name") == c[0] and j.get("project") == q["project"]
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
            fck = is_prx or (bool(q.get("shared")) and not q.get("drain") and fchs.get(backlog_group(q["shared"], q["project"])) == self.host)
            if not is_prx and ((k in held and not fck) or (k not in lanes and k not in heads and not q.get("shared")) or k not in self.qlists):
                continue
            cur = [] if is_prx else lanes.get(k, [])
            cl = [c for c in ctx["claims"].get(k, ()) if c[0] not in cur]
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
                fch = fchs.get(backlog_group(q["shared"], q["project"]))
                shq[k] = {"next": None, "take": False, "fc": fch == self.host, "fch": fch, "pool": q["shared"], "project": q["project"],
                          "pk": _P.path_key(_P.list_path(q["root"], q["jobs"])), **({"_proxy": True} if is_prx else {})}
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
                jobs.append(self.job_spec(n, h, est_r, dur_r, dk_r, cut_r, v_tail=_vtail_for(n, h), c_ref=cr_r))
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


def _share_signatures(worker):
    return worker.hacc.sig(), worker.hcacc.sig()


def _backlog_share(worker, now, pol, speers) -> Optional[dict]:
    """扩展份额只采一次。在独立副本推进跨池累加器，不切换主池的历史游标。"""
    if not isinstance(pol, dict) or pol.get("pool_hosts") is None:
        return None
    orig = set(pol["pool_hosts"])
    extra = list(dict.fromkeys(h for ps in speers.values() for h in ps if h != worker.host and h not in orig))
    if not extra:
        return None
    expanded = dict(pol, pool_hosts=sorted(orig.union(extra)))
    pool = copy(worker)
    pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts = getattr(worker, "_bl_hacc", None) or (None,) * 4
    _isolate_share(pool)
    runs, use, cuse = pool.share_parts(now, expanded)
    worker._bl_hacc = (pool.hacc, pool.hcacc, pool.hacc_at, pool.hacc_hosts)
    fallback = [row for h in extra if h not in worker.peer_by
                for row in ((worker.peer_st[h].get("share") or {}).get("run") or ())]
    return dict(hosts=tuple(sorted(extra)), pol=expanded, runs=runs, fallback=fallback, use=use, cuse=cuse,
                wait=worker.peer_wait_projs(expanded), hist=_share_signatures(pool))


def _forecast_samples(worker, queues, wait, now, pol):
    """采集主机门控、共享清单与份额。每份认领同时用于比较和排除已认领行。"""
    running = worker.running
    fchs, all_grp, _ = worker._comp_fc_info(queues, pol)
    proxy_qs = worker._proxy_shared_queues(queues, fchs, all_grp, pol)
    all_sh_qs = [q for q in queues if q.get("shared")] + proxy_qs
    speers = {q["key"]: worker.shared_peers(q) for q in all_sh_qs}
    cards, shut = worker.local_cards(now)
    th_info = worker.throttle(now)
    throttled = bool(th_info)
    all_g_fc = [g for g in (worker.info.get("gpus") or ()) if isinstance(g, dict) and g.get("backend") != "mps"]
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
    extra = _backlog_share(worker, now, pol, speers)
    expanded = extra and any(fchs.get(backlog_group(q["shared"], q["project"])) == worker.host for q in all_sh_qs)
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
    claims = {q["key"]: _Q.claims(q) for q in all_sh_qs}
    shared = tuple((q["key"], q["project"], fchs.get(backlog_group(q["shared"], q["project"])),
                    (_P.file_sig(q["jobs_path"]), _P.file_sig(q["state"])) if q.get("_proxy") else None)
                   for q in all_sh_qs)
    events = {
        "queues": tuple((q["key"], q.get("drain"), q.get("sleeping"), q.get("par"), tuple(q.get("gpus") or ())) for q in queues),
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
    ctx = {"fchs": fchs, "proxy_qs": proxy_qs, "speers": speers, "cards": cards, "shut": shut,
           "throttled": throttled, "gpar_empty_lanes": gpar_empty_lanes, "lvl": lvl,
           "g_whole": g_whole, "g_gpus": g_gpus, "stale_cap_cards": stale_cap_cards, "ext_prof": ext_prof,
           "claims": claims, "disk_gate": events["disk_gate"], "gate": events["gate"]}
    share = dict(runs=peer_runs, use=hist_use, cuse=hist_cuse, wait=peer_wait, extra=extra, expanded=bool(expanded),
                 hist=_share_signatures(worker))
    return events, ctx, shared, share


def _forecast_plan_key(fc):
    """只从本轮输入和上次成功发布的锚点生成比较键，探测不移动锚点。"""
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
                         j["t0"], tuple(j["gpus"]), j.get("excl")))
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

    key = {
        "wait": tuple(sorted((r["key"], r["name"], bool(r["held"]), wait_dur(r),
                              tuple((r.get("est") or {}).get(x) for x in ("vram", "ram", "cpus", "util")), bool(r.get("dep")),
                              (r.get("ngpu"), r.get("excl"), r.get("share_gpu"), r.get("tag"))) for r in wait)),
        "running": tuple(run_rows),
        "live_ram": live_ram_key,
        "ram_off": ram_off,
        "queues": fc.events["queues"],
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
    if share["expanded"]:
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
    peer_ends = dep["peer_ends"]

    def peer_key_for(h):
        if h not in room_keys:
            room_next[h] = {}
            room_keys[h] = room_key(peer_st[h].get("shared_room"), (pa or {}).get("rooms", {}).get(h), room_next[h])
        return room_keys[h]

    def claim_end_tok(qk, project, c):
        if c[3] == fc.host or c[3] not in peer_st:
            return False
        ev = (peer_ends.get(c[3]) or {}).get((project, c[0])) or 0
        if not ev:
            return 0
        ak = (qk, c[0], c[3])
        tok, anch = _deadband_item(claim_prev, ak, ev, ETA_PLAN_STEP_S, fresh=fresh)
        claim_next[ak] = anch
        return tok

    key.update({
        "todo": fc.events["todo"],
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
                         tuple(sorted((c[0], c[3], c[4], claim_end_tok(k, project, c)) for c in fc.claims[k])),
                         tuple(sorted((h, bool(x.get("take")), peer_key_for(h))
                                      for h, x in fc.speers[k].items() if h != fc.host)) if fch == fc.host else ())
                        for k, project, fch, sig in fc.shared),
    })
    anchors = {"peer_ends": peer_ends_prev, "acct_ram": acct_next, "live_ram": live_ram_next,
               "eta": eta_next, "run_tot": durs_next, "h0": h0_next, "h1": h1_next,
               "bh0": bh0_next, "bh1": bh1_next, "claims": claim_next, "rooms": room_next, "wait": wait_next}
    key["capacity"] = _capacity_key(base, (pa or {}).get("capacity"), anchors.setdefault("capacity", {}))
    key["limits"] = (base["cpu_cap"], base["limit"], tuple(sorted(base["tags"].items())))
    if fc.queues:
        _pending_fit(fc, key, anchors)
    else:
        key["fit"] = (fc.previous or {}).get("fit", ()) if fresh else _fit_key(fc, list(fc.requests) + fc.anchors["pending"])
    return key, anchors


def _pending_fit(fc, key, anchors):
    qs, shl = fc.queues[:2]
    specs = anchors["pending"] = _pending_specs(list(qs) + list(shl.values()))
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
            _pending_fit(self, key, anchors)
        object.__setattr__(self, "key", _FrozenDict(key))
        object.__setattr__(self, "next_anchors", _freeze(anchors, {}))
        object.__setattr__(self, "reuse", reuse)

    @property
    def fresh(self):
        return self.previous is None or self.as_of - self.published_at >= _C.FORECAST_EVERY


def _isolate_share(worker):
    """累加器只在采集阶段推进。堆元素与记账行是元组，沿用原行。"""
    for name in ("hacc", "hcacc"):
        acc = getattr(worker, name, None)
        if acc is not None:
            local = copy(acc)
            local.s, local.cnt, local.raw_h = acc.s.copy(), acc.cnt.copy(), acc.raw_h.copy()
            local.late, local.q = acc.late.copy(), acc.q.copy()
            setattr(worker, name, local)


def _expand_forecast(w, fc, queues, wait, ctx, resume):
    now, pol = fc.as_of, fc.policy
    base = fc.hosts[fc.host]
    reg = base["reg"]
    held = {_C.lane_key(r) for r in wait if r["held"] for h in [w.override_hit(r, lasting=True, now=now, pol=pol)]
            if h and not (h[0] == "deadline" and (resume or ((r.get("q") or {}).get("par") or 1) > 1))}
    ctx = dict(ctx, claims=fc.claims, requests={r["key"]: r for r in fc.requests})
    lanes = w._forecast_collect_queues(queues, wait, now, pol, held, ctx, bool(ctx["g_whole"] and reg and reg[4]))
    qs, shl = lanes[:2]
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
    return _freeze((lanes, sim, views, _prev_place(w.plan, now, qs)), {})


def build_forecast_input(worker, queues, reqs, limits, now, pol, *, samples=None, marks=None):
    """采集时隔离增量缓存，成功后由 forecast 与计划一起发布。"""
    w = copy(worker)
    original = vars(w).copy()
    w.durk, w.envc = worker.durk.copy(), worker.envc.copy()
    _isolate_share(w)
    w.load_eta()
    dd = w._dead_deps_at(now)
    wait = [r for r in reqs if r["key"] not in w.running]
    events, ctx, shared, share = _forecast_samples(w, queues, wait, now, pol)
    base = w.snapshot(limits, gp=w.gp, now=now)
    requests = tuple(w.as_job(r, now) for r in sorted(wait, key=lambda x: x["key"]) if r.get("est"))
    resume = _P.renew_resume(w.ovr, pol.get("renew_window"))
    reg = _build_ext_reg(base, now, ctx["ext_prof"], g_whole=bool(ctx["g_whole"]), cut=w.cutoff(),
                         keep=w.keep(), other=w.other, owner_extra=ctx["g_gpus"])
    peers = {h: {k: st[k] for k in ("shared_room", "pool_holds", "disk_gate", "gate", "overrides") if k in st}
             for h, st in w.peer_st.items()}
    caps = w._forecast_card_caps(base, ctx["cards"], ctx["shut"], ctx["throttled"], ctx["stale_cap_cards"], now)
    # 满载标记仅供共享房间编码。本机模拟由 caps 控制宽限期。
    peers[w.host] = dict(base, model=w.model(), room_full=w.ufull, pool_holds=w.pool_holds,
                         reg=reg, caps=caps, spare=w.spare_cards(ctx["cards"], now))
    deps = dict(ends=w.dep_base_ends(), peer_ends=w.peer_ends, index=w.dep_idx, dead=w.dead, blocked=dd,
                stale=frozenset(getattr(w, "dep_board_stale", None) or ()),
                running={(k, j["name"]): _DP.dep_keys(j) for k, j in w.running.items()},
                lanes=getattr(w, "dep_lanes", None) or w.peer_todo)
    models = dict(key=w.durs_key, eta=(w.eta, w.eta_prog, w.eta_verified, w.eta_t))
    rows = tuple(dict({k: r[k] for k in ("key", "name", "project", "held", "dur", "est", "dep", "ngpu", "excl", "share_gpu", "tag")
                       if k in r}, lane=_C.lane_key(r)) for r in wait)
    data = dict(as_of=now, host=w.host, hosts=peers, reqs=rows, requests=requests,
                shared=shared, claims=ctx["claims"], speers=ctx["speers"], dependencies=deps,
                duration_models=models, fair_share=share, policy=pol,
                events=events, live_ram=w.live_ram_peaks(pol, now=now), overrides=tuple(w.ovr),
                previous=w.plan_key, anchors=w._plan_anchors, published_at=w.plan["t"],
                peer_versions=tuple(st["t"] for st in w.peer_st.values() if st.get("t")))

    def expand(fc, key):
        if marks is not None:
            marks.update(key=key, main=_time.monotonic())
        return _expand_forecast(w, fc, queues, wait, ctx, resume)

    fc = ForecastInput(expand=expand, **_freeze(data, {}))
    if samples is not None:
        samples.update({k: v for k, v in vars(w).items() if v is not original.get(k, _UNSET)})
    return fc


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
    return dict(result, plan_key=fc.key, _plan_anchors=fc.next_anchors)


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
        own_past = _live_runs(sim_base, now)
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
                own_r = _live_runs(sim_run, now)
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
        return dict(plan=plan, ends=ends_out, shv=self.shv, blin=self.blin, gang_eta=first,
                    starts={(e["key"], e["name"]): round(e["t0"]) for e in out},
                    shq={k: v for k, v in shq.items() if not v.get("_proxy")})
