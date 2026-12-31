"""推演：两种推演共用的预算、死区采样、位置偏好与准入门控。"""
from contextvars import ContextVar
from typing import Optional, Any
import math
import time as _time
from .. import common as _C
from .. import pure as _P
from ..pure import _rel_t1
from .. import sched as _S


RESERVE_REUSE = True    # 推演里屏障的预约在只有回填时沿用（simulate 的 shadow，#598）；测试关掉它与每步重推的结果比
FLUID_ENABLED = True    # 远景批聚合/流体混合推演开关（#920 P2c）；测试关掉它与纯精确 DES 对比精度与速度

# 推演 vs 真放行刻意简化白名单（② 类合理差异，#922；与 docs/worker.md、docs/scheduler.md 边界表 1:1 同步，由 test_sim_admit_parity.py 守卫）
SIM_ADMIT_SIMPLIFICATIONS = (
    ("needs_staging", "不模拟异步文件拷贝"),
    ("mem_gate_transient", "私有忽略瞬时内存闸门"),
    ("disk_gate_local_plan", "私有忽略本地盘闸门"),
    ("guest_short_jitter", "忽略短时占卡抖动"),
    ("anti_frag_grace", "不模拟短暂让步等待"),
    ("fallback_run_end_isolation", "仅推演估算未知结束"),
    ("future_ext_regression", "按历史估算占用退潮"),
    ("fluid_far_horizon", "远景同质任务批量推进"),
    ("forecast_fair_ties", "份额近似时按行排序"),
    ("previous_placement", "近似等价时沿用原位"),
)


_SIM_EPHEMERAL_KEYS = ("_out", "_book", "_row_i", "_ea_i", "_run_ref", "_asim", "_cc_init", "_live_i", "_charge_t")


# 只约束 Worker.forecast 这一轮，嵌套的 shadow、backlog_next 和提示重推共用起点。
# 独立调用的真准入、fit 与其他线程不继承这一轮预算。
_limits: "ContextVar[Any]" = ContextVar("forecast_limits", default=None)
_forecast_start = ContextVar("forecast_start", default=math.inf)
_forecast_work: "ContextVar[Optional[dict]]" = ContextVar("forecast_work", default=None)  # 试放计数包含接单探测与提示重推。


class _ForecastTimeout(Exception):
    pass


class _NearTimeout(Exception):
    """只中断本遍近景，整轮仍受原硬截止约束。"""


def _check_budget():
    start = _forecast_start.get()
    limit = _limits.get()
    if limit and limit.cancelled and limit.cancelled():
        raise _ForecastTimeout
    if start == math.inf:
        return
    elapsed = _time.monotonic() - start
    if 0 <= (limit.hard_s if limit else _C.FORECAST_BUDGET_S) <= elapsed:
        raise _ForecastTimeout
    if limit and elapsed >= limit.marks.get("near_limit", math.inf):
        raise _NearTimeout


def _soft_expired(extra=0.0):
    start = _forecast_start.get()
    limit = _limits.get()
    soft = limit.soft_s if limit else _C.FORECAST_SOFT_BUDGET_S
    return start != math.inf and soft >= 0 and soft + extra <= _time.monotonic() - start


STICKY_NEAR_S = 30               # 近景与远景沿用原位置的开跑时间容差
STICKY_FAR_S = 90
ETA_PLAN_STEP_S = 300.0          # 同伴任务预计结束入 plan_key 的死区步长（秒，5 分钟，#1595）
RUN_TOT_PLAN_STEP_M = 5.0        # run_tot 按进度估总时长入 plan_key 的死区步长（分钟，#1595）
SCRATCH_PLAN_STEP_GB = 16.0     # 有暂存需求时，本机与同伴机的暂存容量死区（GiB）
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


def _future_jobs(plan):
    for lane in plan["lanes"]:
        for j in lane["jobs"]:
            if not j.get("run"):
                yield (lane["project"], j["name"]), j


def _prev_place(plan, now, qs=(), views=None, peers=None):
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
    if peers:
        _peer_places(prev, views, peers)
    return prev


def _peer_places(prev, views, peers):
    # 匿名下标只在同一份有序清单内有效。
    for h, data in peers.items():
        if data.get("key") and data["key"] == (views.get(h) or {}).get("priv_key"):
            for pi, i, t, _, cards, *_ in data["rows"]:
                if cards:
                    prev[h, pi, i] = h, tuple(cards), t


def _near_place(old, x, now, t, *, exact=False):
    """短等不能随重试滚动窗口。联合推演可随时优先试放原位置。"""
    if old and not x.get("gang") and len(old[1]) == x.get("ngpu"):
        window = STICKY_NEAR_S if t - now < _C.FLUID_NEAR_S else STICKY_FAR_S
        if exact or abs(old[2] - t) <= window:
            return old[0], old[1], min(t, old[2]) + window
    return None


def _sticky_release(S, indices, t, limit):
    """只看本轮已知的原卡释放事件。旧计划的 t0 本身不能触发等待。"""
    uuids = {c["uuid"] for c in S["cards"] if c["i"] in indices}
    return min((end for y in S["jobs"] if not uuids.isdisjoint(y["gpus"])
                for end in (_rel_t1(y),) if end is not None and t < end <= limit), default=None)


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


def ext_paused(reg, t):
    return bool(reg and reg[4] and t < reg[0])


def _dyn_wpar_allowed(cand, S_probe, cur_n=None):
    """CFS 限流空卡豁免核验（#889/#920）。"""
    if _P.job_block(S_probe.get("pol") or {}, cand):
        return None, False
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
    return _lane_gate(jobs, lk, r.get("par_lvl") or 0)


def _lane_gate(jobs, lk, level):
    n = 0
    for y in jobs:
        if (y.get("lane") or y.get("key")) == lk and y.get("gpus") and not y.get("hold") and not y.get("vrel"):
            n += 1
            if n >= level:
                return True
    if n <= 0:
        return False
    return "prefer"


def _iint(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _call_durk(fn, k, model=None):
    """调用 durk 函数：支持目标机型号 model，兼容单参测试桩（#920）。"""
    return fn(k, model) if getattr(fn, "_has_model", False) else fn(k)


def _cap_sub(code):
    """将 place 受阻 code 映射为静态容量归因子类（#920）。"""
    if code in ("scratch", "nofit_scratch"):
        return "scratch"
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


def _add_cap(counts, code):
    """逐机累计实际试放及等价重放的容量等待。"""
    sub = _cap_sub(code)
    if sub:
        counts[sub] = counts.get(sub, 0) + 1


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


def _refresh_parallel(S, jobs, t):
    """与真实收尾前的 par_note 同步，长任务腾出的格也能立即补位。"""
    counts = {}
    for y in jobs:
        lane = y.get("lane")
        if lane and (y.get("t0") is None or y["t0"] <= t):
            counts[lane] = counts.get(lane, 0) + 1
    for lane, n in counts.items():
        if n > 1 or lane in S["par_hi"]:
            _S.note_parallel(S["par_hi"], S["par_t"], lane, t, n, False)


def _apply_sim_gates(x, S, t, *, lane_n=None, card_cap=None, cap_until=None, cap_init_lanes=None,
                     check_gpar=False, check_wpar=False):
    """推演准入前门控唯一实现（gpar / wpar 空卡限流 / card_cap / UTIL_FULL 吃满门控，#922）：
    供 _SimRunner._check_dyn、_SimRunner._place、_RoomHost.place、_BacklogRunner._fit._chk_dyn、_fluid_probe_host 共用。
    通过返回 (已收窄 allowed 与标注 _util_gate 的请求, None, None)；被拦返回 (None, sub_code, why_text)。"""
    xr: dict = x
    if x.get("per_host") and (why := _S.quota_wait(x, S)):
        return None, "per_host", why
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
    lane = xr.get("lane") or xr.get("key")
    last = (S.get("par_t") or {}).get(lane)
    if last is not None and t < last + _C.PAR_STEP_S and xr.get("ngpu") and (xr.get("par") or 1) > 1:
        n = sum(1 for y in S["jobs"] if (y.get("lane") or y["key"]) == lane)
        level = _S.par_level(S["par_hi"], lane, t) if lane in S["par_hi"] else xr.get("par_lvl") or 0
        left = _S.ramp_wait(n, level, last, t)
        if left:
            empty = _P.idle_gpu_cards(S, xr.get("allowed"), min_cards=2)
            if len(empty) < xr["ngpu"]:
                return None, None, "这条清单刚加过一行，%d 秒后再试" % math.ceil(left)
            xr = dict(xr, allowed=empty)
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


def _priv_lanes(qs):
    return [q for q in (qs or ()) if q.get("jobs") and not any(x.get("gang") for x in q["jobs"])]


SPEC_ID = ("name", "deps", "deps_any", "durk")   # job_spec 里不进 spec_key 的：身份、依赖（积压推演另判）与开跑后才用的时长函数（dur_on）


def _instant_spec(x):
    """无截止、留卡和未来占位时，限时筛过的行只比较本刻准入。"""
    row = x.copy()
    for field in (*SPEC_ID, "dur", "cut", "admit_min", "cmd_sig"):
        row.pop(field, None)
    return row


def spec_key(r):
    """积压推演里“同一类行”的键（job_spec 的一行）：除 SPEC_ID 外 job_spec 的全部字段，job_spec 加了字段自动跟上，不手列 place 看哪些。
    backlog_sched 的放不下缓存（同一类的在一台放不下，到那台下一次变之前不再问 place）与 backlog_next 的去重都按它。"""
    return tuple((f, tuple(sorted(v.items())) if isinstance(v, dict) else tuple(v) if isinstance(v, list) else v)
                 for f, v in sorted(r.items()) if f not in SPEC_ID)


def _lane_ends(rows):
    ends = {}
    for row in rows:
        k = row["lane"]
        if (row.get("t1") or 0) > ends.get(k, 0):
            ends[k] = row["t1"]
    return ends


def _reasons(out, k, waited, ext, unknown, cuts, fair, caps):
    rows = []
    if ext and waited:
        rows.append(dict(k="ext_busy", n=ext))
    if unknown:
        rows.append(dict(k="unknown_run", n=unknown))
    if cuts:
        rows.append(dict(k="host_cut", n=len(cuts), at=round(min(cuts))))
    if fair:
        rows.append(dict(k="fair_share", n=fair))
    if caps and waited:
        sub = max(caps, key=lambda x: (caps[x], x))
        rows.append(dict(k="static_cap", sub=sub, n=caps[sub]))
    cleaned = _P.clean_eta_reasons(rows)
    if cleaned:
        out[k] = cleaned
