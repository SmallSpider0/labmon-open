"""推演：拼卡动态速率、时长与截止检查。"""
from typing import Optional, Union
from .. import common as _C, crash as _CR, deps as _DP, pure as _P, sched as _S
from ..pure import _fin, _norm_cr_spec, _rel_t1
from .base import STICKY_NEAR_S, VRAM_PLAN_STEP_MB, _call_durk, _check_budget


RUN_FIELDS = _P.RUN_FIELDS
_run_fields = _P.run_fields


def _dep_time(y):
    end = _P.plan_dep_end(y)
    return _DP.TimeoutEnd(end) if end is not None and y.get("timeout_risk") else end


def _future_row(r, t0, t1, cs, project, *, indexed=False, after=(), name=None, **fields) -> dict:
    """单机保留卡标识，联合堆直接给出执行机上的卡号。"""
    mode = _P.effective_excl(r["ngpu"], r.get("excl"), r.get("share_gpu"))
    if not mode and r["ngpu"] > 1:
        fields["share_gpu"] = True
    return dict(fields, project=project, name=name or r["name"], t0=t0, t1=t1, excl=mode,
                gpus=[c["i" if indexed else "uuid"] for c in cs], after=list(after)[:3])


def _bind_limits(y, r, pol):
    limit = _P.run_limits(pol, r)["pool_max_job_min"]
    if limit or r.get("timeout_min"):
        y.update(pool_max_job_min=limit, timeout_min=r.get("timeout_min"), equiv_run_s=0.0)


def _timeout_at(y, t):
    if _fin(y.get("timeout_at")):
        return y["timeout_at"]
    return t + max(0, y["timeout_min"] * 60 - (y.get("mono_elapsed") or 0))


def _wall_end(natural, at):
    """任务截止只保证释放资源，成功依赖仍需自然结束早于截止。"""
    release = at + _C.KILL_GRACE_S
    return (min(natural, release) if natural is not None else release,
            natural is None or natural >= at, natural is None or natural > release)


def _run_clock(jobs, S, t, update):
    """事件间按旧绝对速率结算。PS 只更新自然结束，截止与释放另算。"""
    timed = [y for y in jobs if y.get("pool_max_job_min") or y.get("timeout_min")]
    if not timed:
        return
    rates = _clock_rates(jobs, S)
    for y in timed:
        _advance_clock(y, t, rates[id(y)] if rates else 1., update)


def _clock_rates(jobs, S):
    jobs = jobs if isinstance(jobs, _S._CardJobs) else _S._CardJobs(jobs)
    init = S.get("clock_init", S.get("ufull_init")) or {}
    external = set(S.get("ext_busy") or ()) | set(S.get("unacct") or ()) | set(S.get("ext_theirs") or ())
    full = {c["uuid"] for c in S["cards"] if c["uuid"] not in external
            and _S.card_util_full(jobs, c["uuid"], init_n=init.get(c["uuid"], 0))}
    if not full or S.get("gpu_blocked"):
        return None
    # 同一主机推演内卡属性与任务分卡固定，回收显存会使任务离卡。
    stamp = tuple((id(y), y.get("vrel")) for y in jobs), full
    old = S.get("_rates")
    if old and old[0] == stamp and old[1] is S["cards"]:
        return old[2]
    rates = _P.gpu_accounting(jobs, S["cards"], full=full, rates_only=True)[1]
    S["_rates"] = stamp, S["cards"], rates, jobs
    return rates


def _advance_clock(y, t, rate, update):
    if y.get("_ext_clock"):
        # 联合推演已计入另一批同卡任务，本机重放沿用其自然结束、截止与释放。
        if not y.get("_replayed"):
            y["_replayed"] = True
            y.update(y["_ext_clock"])
            update(y, _rel_t1(y), None)
        return
    last, old, used = y.get("_clock") or (t, rate, y.get("equiv_run_s") or 0.0)
    used += (t - last) * old
    y["_clock"] = t, rate, used
    if "natural_t1" not in y:
        y["natural_t1"] = _rel_t1(y)
    natural = y["natural_t1"]
    limit = y.get("pool_max_job_min")
    end = natural
    if y.get("timeout_min"):
        at = y["timeout_at"] = _timeout_at(y, t)
        end, risk, truncated = _wall_end(natural, at)
        y.update(timeout_kind="task_wall", timeout_risk=risk, truncated=truncated)
    if limit:
        # 只标出预计触线时刻。越线后不再按新的拼卡速率改写过去。
        at = y.get("overrun_at")
        if at is None or at > t:
            left = limit * 60 - used
            at = t + (left if left > 0 else 0) / rate
        y["overrun_at"], y["overrun_risk"] = at, end is None or end > at
    signature = (natural, y.get("overrun_at"), end)
    if y.get("_published") != signature or _rel_t1(y) != end:
        y["_published"] = signature
        update(y, end, None)


def _prefer_cards(x, indices, S, cache, model=None, *, exact=False):
    """以本轮快照比较拼卡耗时，重试选卡时仍与当次常规候选比较。"""
    def no_slower(old, picked):
        if old == picked:
            return True
        before = dur_on(x, S, picked, model=model, cache=cache)
        after = dur_on(x, S, old, model=model, cache=cache)
        slack = STICKY_NEAR_S / 60 if exact and not S.get("cut") and not S["holds"] else 0
        return after == before or (after is not None and before is not None and after <= before + slack)

    # 联合推演可跨空闲显存档保留原卡，仍要满足预约、偶对和拼卡耗时检查。
    return dict(x, _sim_prefer=(indices, float("inf") if exact else VRAM_PLAN_STEP_MB, no_slower))


def live_backfill(x, S, t, result, barrier):
    """仅在实际拼入预约卡时，用快照副本初始化同卡速率。重选沿用同一屏障。"""
    cards = result[0]
    if not cards or x.get("excl") or _CR.backfill_limit(S["holds"], x, cards, t, barrier, live=True) is None:
        return result
    probe = _S.probe_snapshot(S, jobs=[dict(y) for y in S["jobs"]])
    _ps_init_live(probe["jobs"], t)
    cs, _, _, code, why, res = _cut_bar_retry(x, probe, t, cards, bar_u=barrier, live=True)
    if code:
        S["code"] = code
    return cs, why, res


def _cut_bar_retry(rx, S, t, cs, *, cut_u=None, bar_u=None, model=None, cache=None, clear_ghold=False, live=False):
    """推演选卡后 cut / 预约屏障的同卡拼入 PS 复核与逐卡剔除重放唯一实现（#922）：
    真实放行另核对实际留卡，推演的临时预约由当轮屏障传入。
    返回 (cs, d_t, c_t, fail_code, fail_why, fail_res)；满足约束时 fail_code 为 None，失败时 fail_why 永不为 None。"""
    rx_t, hit_bar, last_why, last_res = rx, False, None, False
    while cs is not None:
        _check_budget()
        d_t, c_t = _dur_cut_on(rx_t, S, cs, model=model, cache=cache)
        bad_cut = bool(cut_u and not rx_t["hold"] and (
            _P.cut_block(t, cut_u, c_t, known=d_t is not None)
            or _ps_would_exceed(rx_t, cs, S["jobs"], t, cut_u[0], model=model, cache=cache)
        ))
        limit = _CR.backfill_limit(S["holds"], rx_t, cs, t, bar_u, live=live)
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


def _scaled_cut(cut, base, factor):
    """拼卡只放大常规截止估时，不再给中断实跑下界乘倍率。"""
    return max(cut, (base if base is not None else cut) * factor)


def _resolve_model_dur_info(durk, k, model, fallback_dur=None, fallback_cut=None, fallback_cr=1.0):
    """按目标机型号 model 与并发数 k 解析 (dur, cut, c_ref, cut_base)（#920/#962）：
    目标型号仅得纯清单兜底/它类比值/无解（dur_tier < 3）且推演机存在更高置信证据时，
    保留推演机真实历史估时并将 cut 保守抬升至 CUT_EST_MARGIN，绝不以纯清单覆盖真实历史。"""
    d_tgt = _call_durk(durk, k, model)
    t_tgt = _S.dur_tier(d_tgt)
    if model is not None and getattr(durk, "_has_model", False) and t_tgt < 3:
        d_base = _call_durk(durk, k)
        if _S.dur_tier(d_base) > t_tgt:
            dm = d_base["min"]
            # 借用推演机的估时，实跑下界仍按目标型号判。
            base = max(d_base.get("cut_base", d_base.get("cut")) or 0.0, float(dm) * _C.CUT_EST_MARGIN)
            floor = d_tgt["cut"] if d_tgt and "cut_base" in d_tgt else 0
            return dm, max(base, floor), _S.dur_c_ref(d_base), base if floor > base else None
    if d_tgt is not None and d_tgt.get("min") is not None:
        dm = d_tgt["min"]
        return dm, d_tgt.get("cut", dm * _C.DUR_MARGIN), _S.dur_c_ref(d_tgt), d_tgt.get("cut_base")
    cr_fb = _cr_at(fallback_cr, k)
    if fallback_dur is not None:
        if model is None:
            return fallback_dur, fallback_cut, cr_fb, None
        return fallback_dur, max(fallback_cut or 0.0, float(fallback_dur) * _C.CUT_EST_MARGIN), cr_fb, None
    return None, d_tgt.get("cut") if d_tgt else None, 1.0, None


def _resolve_model_dur(durk, k, model, fallback_dur=None, fallback_cut=None):
    """按目标机型号 model 与并发数 k 解析 (dur, cut)（保持 2 元组签名兼容，委托 _resolve_model_dur_info）。"""
    return _resolve_model_dur_info(durk, k, model, fallback_dur, fallback_cut)[:2]


def _exclude_cards(rx, S, cs):
    """仅当剩余候选卡严格减少且够用时才重试，空卡放置没有可剔除的卡。"""
    if not cs or rx["ngpu"] <= 0:
        return None
    cur = [c["i"] for c in S["cards"] if rx["allowed"] is None or c["i"] in rx["allowed"]]
    bad = {c["i"] for c in cs}
    rem = [i for i in cur if i not in bad]
    return rem if rx["ngpu"] <= len(rem) < len(cur) else None


def _natural_end(y):
    return y["natural_t1"] if "natural_t1" in y else _rel_t1(y)


def _ps_init_live(jobs, now, model=None, cache=None, active=None, limit=None):
    all_j = jobs if active is None else active
    for i, y in enumerate(jobs):
        if limit is not None and i >= limit:
            break
        t0_y, rt1 = y.get("t0"), _natural_end(y)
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
            if peers is None or (not y.get("pool_max_job_min") and y.get("durk") is None and not y.get("_ps_k") and y.get("util") is None):
                continue
        elif not y.get("_ps") and not y.get("pool_max_job_min"):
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


def _ps_launch_hook(yj, r, cs, active_jobs, t, t1, model, cache, on_update, index=None):
    if r["hold"] or not cs:
        return
    if t1 is not None:
        d1 = _ps_base_dur(r, model=model, cache=cache)
        if d1 is not None and d1 > 0 and (r.get("durk") is not None or yj.get("util") is not None):
            _ps_init_job(yj, t, d1 * 60.0, _ps_factor(yj, active_jobs, model=model, cache=cache))
    _ps_recalc(active_jobs, t, {c["uuid"] for c in cs}, model=model, cache=cache, skip=yj, on_update=on_update, index=index)


def _ps_apply_t1(y, new_t1, new_vrel_t, set_end, rows=None, ends_at=None, live_out=None):
    """PS 速率重算后同步写回任务结束时刻及关联索引（simulate 与 backlog_sched 共用，#920）。"""
    has_real = y.get("t1") is not None or ("timeout_at" in y and y.get("est_t1") is None)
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
    if "natural_t1" in y:
        for dst in (eo, y.get("_book"), ly):
            if dst is not None:
                dst.update(_run_fields(y))
    _ps_sync(y, new_t1, set_end, has_real, eo)
    if rows is not None and y.get("_row_i") is not None:
        rows[y["_row_i"]][3] = new_t1
    if ends_at is not None and y.get("_ea_i") is not None:
        ends_at[y["_ea_i"]] = new_t1


def _ps_sync(y, new_t1, set_end, has_real=True, eo=None):
    """精确行与远景槽位共用并行额度、依赖和公平账本的改期引用。"""
    if y.get("_run_ref") is not None:
        y["_run_ref"][2] = new_t1
    pr = eo["project"] if eo is not None else (y.get("project") or (y["_run_ref"][0] if y.get("_run_ref") is not None else None))
    nm = eo["name"] if eo is not None else y.get("name")
    if has_real and pr and nm and not y.get("hold"):
        set_end((pr, nm), _dep_time(y))
    if y.get("_asim") is not None:
        y["_asim"][3] = new_t1


def _cr_wire(cr_spec):
    """将规范化 c_ref 规格编码为 JSON 线格式（None / float / {str_k: float}，#962）。"""
    ns = _norm_cr_spec(cr_spec)
    if isinstance(ns, dict):
        return {str(k): v for k, v in sorted(ns.items())}
    return ns


def _cr_at(cr_spec, k: float = 1):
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


def _ps_dur_parts(durk, k, model, fallback_dur=None, fallback_cut=None, cache=None, fallback_cr: Optional[Union[float, dict]] = 1.0):
    """按目标型号与并发数查表。需要缩放截止时同时取抬高前的分钟数。"""
    kk = _S.conc_key(k)
    cr_fb = round(_cr_at(fallback_cr, kk), 2)
    ck = (id(durk), kk, model, fallback_dur, fallback_cut, cr_fb)
    result = cache.get(ck) if cache is not None else None
    if result is None:
        result = _resolve_model_dur_info(durk, kk, model, fallback_dur, fallback_cut, cr_fb)
        if cache is not None:
            cache[ck] = result
    return result


def _ps_dur_info(durk, k, model, fallback_dur=None, fallback_cut=None, cache=None, fallback_cr: Optional[Union[float, dict]] = 1.0):
    return _ps_dur_parts(durk, k, model, fallback_dur, fallback_cut, cache, fallback_cr)[:3]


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
    # 单卡按单跑利用率估算，无并发曲线或参考归一化时，只需同卡总负载。
    if len(gs) == 1 and not y.get("durk") and not y.get("_ps_k") and not y.get("_ps_cr"):
        util = y.get("util")
        if not util:
            return 1.0
        if _fin(util) and 0 < util <= 100:
            return _ps_util_factor(util, 1., jobs, gs)
    return _ps_curve_factor(y, jobs, gs, model, cache)


def _ps_curve_factor(y, jobs, gs, model, cache):
    k = sum(sum(1 for o in jobs if not o.get("hold") and not o.get("vrel") and u in (o.get("gpus") or ())) for u in gs) / len(gs)
    cr_raw = y.get("_ps_cr")
    c_ref = _cr_at(cr_raw, k)
    dk_fn = y.get("durk")
    if dk_fn is not None:
        return _ps_measured(y, jobs, gs, model, cache, k, dk_fn, cr_raw)
    pk = y.get("_ps_k")
    if k > 1.0 + 1e-9 and pk:
        fv = pk.get(_S.conc_key(k))
        if _fin(fv) and fv > 0 and abs(float(fv) - 1.0) > 1e-6:
            return max(0.25, min(12.0, float(fv)))
    return _ps_fallback(y, jobs, gs, k, c_ref)


def _ps_measured(y, jobs, gs, model, cache, k, dk_fn, cr_raw):
    d1, _, cr1 = _ps_dur_info(dk_fn, 1, model, y.get("_dur1"), None, cache, fallback_cr=cr_raw)
    dk, _, crk = _ps_dur_info(dk_fn, k, model, y.get("_dur1"), None, cache, fallback_cr=cr_raw)
    if (k > 1.0 + 1e-9 and d1 is not None and dk is not None and _fin(d1) and _fin(dk)
            and d1 > 0 and dk > 0 and abs(float(dk) - float(d1)) > 1e-6):
        return max(0.25, min(12.0, float(dk) / float(d1)))
    c_ref = crk if crk > 1.05 else cr1
    return _ps_fallback(y, jobs, gs, k, c_ref)


def _ps_fallback(y, jobs, gs, k, c_ref):
    if k <= 1.0 + 1e-9 and c_ref <= 1.05:
        return 1.0
    u_val = y.get("util")
    if _fin(u_val) and float(u_val) > 0:
        return _ps_util_factor(float(u_val), c_ref, jobs, gs)
    return 1.0


def _ps_init_job(y, t, d0_s, cur_f):
    if _fin(d0_s) and d0_s > 0 and _fin(cur_f) and cur_f > 0:
        y["_ps"] = [float(t), 1.0, float(d0_s), float(cur_f)]


def _ps_targets(index, jobs, dirty, skip):
    if index is None:
        return (y for y in jobs if dirty.intersection(y.get("gpus") or ()))
    # 收尾先合并同刻释放和回收。逐行启动之间可能插入预约选举，必须立刻发布新速率。
    index.sync(jobs, reset=skip is None)
    return index.affected(dirty)


def _ps_recalc(jobs, t, dirty_cards, model=None, cache=None, skip=None, on_update=None, index=None, peers=None):
    """离散事件点推进剩余工作量并重算同卡在跑任务 t1（#920/#962）。"""
    if not dirty_cards:
        return
    active = jobs if peers is None else peers
    for y in _ps_targets(index, jobs, dirty_cards, skip):
        if y is skip or y.get("vrel") or not y.get("_ps"):
            continue
        lt, rem, d0, old_f = y["_ps"]
        if t > lt:
            rem = max(0.0, rem - (t - lt) / (d0 * old_f))
        new_f = _ps_factor(y, index.affected(y["gpus"]) if index else active, model, cache)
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
        if "natural_t1" in y:
            y["natural_t1"] = new_t1
        if on_update is not None:
            on_update(y, new_t1, new_vt)


def _ps_would_exceed(x, cs, jobs, t, lim_t, model=None, cache=None):
    """预测 x 拼入 cs 是否会把同卡 PS 任务拖慢超 lim_t（#920/#962）。"""
    if lim_t is None or x.get("hold") or not cs:
        return False
    cset = {c["uuid"] for c in cs}
    peers = [y for y in jobs if y.get("_ps") and not y.get("vrel") and (cset & set(y.get("gpus") or ()))
             and (end := _rel_t1(y)) is not None and end <= lim_t + 1e-6]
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
    d, c, base = r["dur"], _S.cut_min(r), r.get("cut_base")
    if not cs or r["hold"]:
        return d, c
    gs = [c0["uuid"] for c0 in cs]
    k = sum(1 + sum(1 for y in S["jobs"] if not y["hold"] and not y.get("vrel") and u in y["gpus"]) for u in gs) / len(gs)
    cr_raw = r.get("c_ref")
    c_ref = _cr_at(cr_raw, k)
    has_dk_diff = False
    if r.get("durk"):
        d1, _, cr1 = _ps_dur_info(r["durk"], 1, model, d, c, cache, fallback_cr=cr_raw)
        d, c, crk, base = _ps_dur_parts(r["durk"], k, model, d, c, cache, fallback_cr=cr_raw)
        has_dk_diff = k > 1.0 + 1e-9 and _fin(d1) and _fin(d) and d1 > 0 and abs(float(d) - float(d1)) > 1e-6
        c_ref = crk if crk > 1.05 else cr1
    u_val = r.get("util")
    if not has_dk_diff and (k > 1.0 + 1e-9 or c_ref > 1.05) and _fin(u_val) and float(u_val) > 0 and _fin(d):
        fac = _ps_util_factor(float(u_val), c_ref, S["jobs"], gs, extra_u=float(u_val))
        if abs(fac - 1.0) > 1e-9:
            d = float(d) * fac
            if _fin(c) and fac > 1.0 + 1e-9:
                c = _scaled_cut(c, base, fac)
    return d, c


def dur_on(r, S, cs, model=None, cache=None):
    """一行开跑时的预计时长（分钟，不知道为 None）：复用 _dur_cut_on（#67/#920）。
    simulate 的 launch 与积压推演（backlog_sched）共用。"""
    return _dur_cut_on(r, S, cs, model=model, cache=cache)[0]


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


def _ps_cr_of(durk, dur1, model, dkc, fallback_cr: Optional[Union[float, dict]] = 1.0):
    """提取 durk 全并发档（1..CONC_MAX）的规范化参考并发度规格（复用 dkc 缓存，#962）：
    全档 1.0 返回 None；全档恒定 >1.05 返回标量；存在分档差异（如 conc=2 与 conc=4 等时长）返回紧凑 {int_k: float}。"""
    cr_map = {kk: _ps_dur_info(durk, kk, model, dur1, None, dkc, fallback_cr=fallback_cr)[2]
              for kk in range(1, _C.CONC_MAX + 1)}
    return _norm_cr_spec(cr_map)


def _make_pk_durk(du, cu, pk, c_ref=1.0, base=None):
    km = {int(k): float(v) for k, v in pk.items() if str(k).isdigit() and _fin(v) and float(v) > 0}
    cr_n = _norm_cr_spec(c_ref)
    def f(k):
        kk = _S.conc_key(k)
        mv = km.get(kk, 1.0)
        cr_k = _cr_at(cr_n, kk)
        out = {"min": du * mv, "cut": (cu if cu is not None else du * _C.DUR_MARGIN) * mv}
        if base is not None and _fin(base) and cu is not None:
            out.update(cut=_scaled_cut(cu, base, mv), cut_base=base * mv)
        if cr_k > 1.05:
            out["c_ref"] = cr_k
        return out
    f._fluid_ck = ("pk", round(float(du), 4), None if cu is None else round(float(cu), 4), _cr_sig(cr_n), tuple(sorted(km.items())))
    return f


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
        round(float(r.get("cpus") or 0.0), 3), r.get("cpu_src"), r.get("scratch", 0.0), r.get("scratch_error"),
        r.get("excl"), bool(r.get("share_gpu")), r.get("tag"),
        r.get("admit_min"), round(float(r.get("dur") or 0.0), 4),
        None if r.get("cut") is None else round(float(r["cut"]), 4), r.get("cut_base"),
        None if r.get("util") is None else round(float(r["util"]), 2), cr_r,
        _fluid_dk_sig(r, models=models, cache=cache, sig_memo=sig_memo), al, bool(par_gate),
    )
