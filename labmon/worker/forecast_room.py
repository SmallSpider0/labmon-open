"""推演：跨机容量协议、外部占用回归与同伴放行试算。"""
import json
from typing import Optional
from .forecast_wake import HostVersions, count
from . import common as _C
from . import crash as _CR
from . import keepalive as _K
from . import pure as _P
from .pure import _fin, _norm_cr_spec, _rel_t1
from . import sched as _S
from .forecast_base import (
    CPU_PLAN_STEP, ETA_PLAN_STEP_S, RAM_PLAN_STEP_GB, SCRATCH_PLAN_STEP_GB, VRAM_PLAN_STEP_MB, _SIM_EPHEMERAL_KEYS, _apply_sim_gates, _check_budget,
    _iint, _init_card_cap, _init_ufull, _plan_sample, _util_gate_mode,
)
from .forecast_rate import (
    _timeout_at, _cr_coarse, _cr_sig, _cr_wire, _cut_bar_retry, _dur_cut_on, _prefer_cards, _ps_cr_of, _ps_dur_info, _ps_k_of,
)


def _single_gpu_indexable(lanes, rooms, horizon):
    """独占单卡串行窗口。只有任一空卡都能放下任一行，才可跳过满池的整段搜索。

    满池的独占卡都已被占用，无法再留实体卡。屏障仅在本轮有效，空卡释放后直接试放。
    视界可能截断时也保留原搜索，以记录最后一次试放的具体原因。
    """
    if not rooms:
        return False
    hosts = sorted(rooms)
    total = longest = ram = cpu = mem = 0
    for s in lanes:
        L = s["L"]
        if (s["hosts"] != hosts or s["run"] or not L["project"] or s.get("chunks") or L.get("cap_new")
                or L.get("_priv") or L.get("allowed") is not None
                or (L.get("par") or 1) != 1 or any(s["dk"])):
            return False
        length = 0
        _check_budget()
        for r in L["jobs"]:
            if (r["hold"] or _C.is_hold(r["name"]) or r["ngpu"] != 1 or r["excl"] != "gpu"
                    or _P.effective_excl(1, r["excl"], r.get("share_gpu")) != "gpu" or r.get("gang") or r.get("miss") or r.get("miss_hosts")
                    or r.get("scratch") or r.get("scratch_error") or r.get("joint_error") or r.get("durk") or not _fin(r["dur"]) or r["dur"] < 1e-6):
                return False
            length += r["dur"] * 60
            cpu, ram = max(cpu, r["cpus"]), max(ram, r["ram"])
            mem = max(mem, _S.need_mb(max(r["vram"], r.get("vram_floor") or 0)))
        total += length
        longest = max(longest, length)
    capacity = 0
    for v in rooms.values():
        S = v.S
        n = len(S["cards"])
        if (not n or len({c["uuid"] for c in S["cards"]}) != n or v.own or v.ext_n or v.unk_n
                or v.ext_reg or v.card_cap or S["tags"] or S["cut"] or S["gpu_blocked"]
                or S["owner"] or S["ext"] or S["unacct"] or S["unacct_info"] or S["ext_busy"] or S["ext_theirs"]
                or (S["cpu_room"] is not None and n * cpu > S["cpu_room"])
                or (S["room"] is not None and n * ram + S["margin"] > S["room"])
                or any(min(c["free"], _S._card_avail_cap(c)) < mem for c in S["cards"])):
            return False
        capacity += n
    # 满载时间不超过总卡秒 / 卡数，非满载时最后完成的那份清单必在跑。
    return total / capacity + longest + 1 < horizon

def _live_runs(snap, now, pol):
    return [row for y in snap["jobs"] if not y["hold"] and _S.same_source(y, pol)
            if (row := _S.fair_run(_S.run_row(y, y["cards"], _rel_t1(y), now), pol)) is not None]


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
    return dict(S, cards=cards, par_t=dict(S.get("par_t") or {}), par_hi=dict(S.get("par_hi") or {}),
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
    th = int(round(now + min(2.0 * _C.EXT_DWELL_MAX_S, 2.0 * max(_C.EXT_DWELL_MIN_S, float(reg[0]) - now))))
    if cut and cut[0] is not None and th >= float(cut[0]):
        return [int(round(float(cut[0]))) + 60] + reg[1:] if reg[4] else None
    return [th] + reg[1:]


ROOM_JOB = _P.ROOM_JOB


def _priv_ri(ri, valid):
    """只认有效原行号，按首次出现顺序去重。"""
    if not isinstance(ri, (list, tuple)):
        return []
    return list(dict.fromkeys(i for i in ri if _iint(i) and i in valid))


def _idle_mask(y, cards):
    use = y.get("use") or {}
    if use.get("sus_on") or use.get("vram") == 0:
        return -1
    if use.get("vram_by"):
        return sum(1 << i for i, u in enumerate(cards) if use["vram_by"].get(u, 0) <= 0)
    return 0


def _room_clock(y, cards, now):
    clock = {}
    if y.get("pool_max_job_min") or y.get("timeout_min"):
        clock = {k: y[k] for k in ("pool_max_job_min", "timeout_min", "equiv_run_s", "overrun_at", "mono_elapsed", "natural_t1") if k in y}
        if y.get("timeout_min"):
            clock["timeout_at"] = _timeout_at(y, now)
    mask = _idle_mask(y, cards) if cards else 0
    if mask:
        clock["idle" if mask < 0 else "idle_mask"] = True if mask < 0 else mask
    return clock


def _restore_clock(clock, extra_y, u_y, gs):
    extra_y.update({k: clock[k] for k in ("pool_max_job_min", "timeout_min", "equiv_run_s", "overrun_at", "mono_elapsed", "timeout_at") if _fin(clock.get(k))})
    if "natural_t1" in clock and (clock["natural_t1"] is None or _fin(clock["natural_t1"])):
        extra_y["natural_t1"] = clock["natural_t1"]
    if clock.get("idle"):
        u_y["vram"] = 0
    elif _iint(clock.get("idle_mask")):
        u_y["vram_by"] = {u: int(not (clock["idle_mask"] & (1 << i))) for i, u in enumerate(gs)}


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
    flag = lambda c: (("m" if c.get("backend") == "mps" else "r" if c.get("backend") == "rocm" else "") + ("o" if c["uuid"] in owner else "") + ("k" if c["uuid"] in owner and c.get("ka") else "")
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
    fair_jobs, clocks = {}, {}
    published = []
    jobs, kept_run, kept_b, ram_hint, est_t1, job_util, rec_map, vrel_idx, ps_d0_map, ps_k_map, ps_cr_map, proj_map, dk_cache = [], 0, 0, {}, {}, {}, {}, [], {}, {}, {}, {}, {}
    live_cards, steps, lanes = {}, {}, {}
    for pos_i, y in items:
        g = [u for u in y.get("gpus") or () if u in idx]
        vr = [(y.get("vram") or {}).get(u, 0.0) for u in g]
        rt1 = _rel_t1(y)
        if (rt1 is not None and rt1 <= now) or (y.get("hold") and not any(vr) and not y.get("ram") and not y.get("cpu")):
            continue
        jidx = len(jobs)
        published.append(y)
        clock = _room_clock(y, g, now)
        if clock:
            clocks[str(jidx)] = clock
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
            if "fair_charge" in y:
                fair_jobs[str(jidx)] = dict(_P.fair_fields(y), pool=y.get("pool"))
        if _live_map is not None:
            _live_map.append(pos_i)
        if nrun is None or pos_i < nrun:
            kept_run += 1
            lanes[str(jidx)] = y.get("list_id") or y.get("lane") or y.get("key")
            last = (S.get("par_t") or {}).get(y.get("lane") or y.get("key"))
            if last is not None and now < last + _C.PAR_STEP_S:
                steps[str(jidx)] = last
            if _fin(y.get("cards")):
                live_cards[str(jidx)] = y["cards"]
        elif kset and (y.get("lane") or y.get("key")) in kset:
            kept_b += 1
    hw_vram = (min((c.get("hw_total") or c.get("total") or 0.0) for c in S["cards"]) / 1024.0) if S["cards"] else None
    plan_runs = ([[y["project"], float(y["cards"]), y.get("t0"), y.get("t1")]
                  for y in done[nrun:]
                  if y.get("fair_charge", True) and not y.get("hold") and y.get("project") and _S._is_gpu_req(y)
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
    return {**_S.scratch_fields(S, published), **_P.limit_view(S.get("pol") or S), **({"repairs": repairs} if repairs else {}), "cards": [[c["i"], _S._card_cap(c), c["free"], flag(c)] for c in S["cards"]], "ng": _S.snap_ngpus(S),
            **({"gpu_blocked": True} if S.get("gpu_blocked") else {}),
            **({"hw_vram": hw_vram} if hw_vram else {}),
            "run_lanes": lanes,
            **({"steps": steps} if steps else {}),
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
            **({"run_clocks": clocks} if clocks else {}),
            **({"live_cards": live_cards} if live_cards else {}),
            **({"ps_d0": ps_d0_map} if ps_d0_map else {}),
            **({"ps_k": ps_k_map} if ps_k_map else {}),
            **({"ps_cr": ps_cr_map} if ps_cr_map else {}),
            **({"fair_jobs": fair_jobs} if fair_jobs else {}),
            **({"proj": proj_map} if proj_map else {}),
            "tags": dict(S.get("tags") or {}), "os": S.get("os"), "jobs": jobs, "nrun": kept_run,
            **({"nkeep": kept_run + kept_b} if kept_b else {}),
            **({"priv": priv} if priv else {}),
            **({"plan_runs": plan_runs} if plan_runs else {}), **({"cut": [cut[0], bool(cut[1])]} if cut else {})}


def _room_count(v, key):
    n = v.get(key)
    return n if _iint(n) and n >= 0 else None


def room_key(v, prev=None, anchors=None, *, scratch=True):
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
    base = {k: val for k, val in v.items() if k not in ("scratch_room", "mem_anon", "est_t1", "cards", "job_util", "reclaim", "ps_d0", "ps_cr", "ext_reg", "priv", "cu", "keep", "hw", "ocpu")}
    extra = {}
    if v.get("run_clocks"):
        # 只采样签名，实际推演仍从原始容量快照恢复两种计时。
        base["run_clocks"] = {
            i: {k: stable((k, i), val, ETA_PLAN_STEP_S) if k in ("natural_t1", "timeout_at") and _fin(val) else val
                for k, val in clock.items() if k not in ("equiv_run_s", "mono_elapsed")}
            for i, clock in v["run_clocks"].items()}
    if scratch and "scratch_room" in v:
        base["scratch_room"] = stable("scratch", v["scratch_room"], SCRATCH_PLAN_STEP_GB)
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
        if v.get("priv_key"):
            extra["priv_key"] = v["priv_key"]
        limit = _room_count(v, "nrun")
        if limit is None:
            limit = _room_count(v, "nkeep")
        live = {n for n, _ in rows if limit is None or n < limit}
        extra["priv"] = [
            [pl.get("p"), pl.get("par") or 1, m(pl.get("s")), pl.get("al"), _priv_ri(pl.get("ri"), live),
             pl.get("wp"), m(pl.get("gu")), bool(pl.get("ge")), pl.get("gp"), pl.get("pl") or 0, bool(pl.get("cn")), pl.get("ph"),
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

    def __init__(self, v, drop_book=False, work=None):
        self.work = work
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
                "backend": "mps" if "m" in f else "rocm" if "r" in f else None, "unacct_busy": "x" in f,
                "unacct_mb": _C.UNACCT_VRAM_MB if "v" in f else 0.0,
            })
        ext_ours = [
            {"name": str(ex[0] or "旧任务"), "gpus": ["c%d" % i for i in ex[1] if _iint(i)], "hold": False}
            for ex in v.get("ext_ours") or ()
            if isinstance(ex, (list, tuple)) and len(ex) >= 2 and isinstance(ex[1], (list, tuple))
        ]
        self.versions: Optional[HostVersions] = None
        self.reserved = {}
        self.steps = v["steps"] if isinstance(v.get("steps"), dict) else {}
        self.repairs = dict(v.get("repairs") or {})  # 已发布的预约。at 每次探测只复制届时仍有效的部分
        self.S: dict = {"scratch_room": v.get("scratch_room"), "scratch_margin": v.get("scratch_margin"),
                  "pol": _P.limit_view(v), "cards": card_rows, "gpu_blocked": bool(v.get("gpu_blocked")),
                  "ngpus": v.get("ng"), "os": v.get("os"), "room": mem and mem[0], "margin": mem[1] if mem else 0.0, "limit": mem and mem[2],
                  "mem_anon": v.get("mem_anon"), "ram_shrink_off": v.get("ram_shrink_off"),
                  "cpu_cap": v.get("cap"), "cpu_room": v.get("cpu"), "jobs": [], "ext": ext_ours, "gp": [], "cpu": ocpu_v, "tags": dict(v.get("tags") or {}),
                  "holds": {}, "owner": {"c%d" % i for i, _, _, f in cards if "o" in f}, "unacct": {"c%d" % i for i, _, _, f in cards if "u" in f},
                  "unacct_info": {"c%d" % i: {"busy": True} for i, _, _, f in cards if "x" in f},
                  "ext_busy": {"c%d" % i for i, _, _, f in cards if "e" in f},
                  "ext_theirs": {"c%d" % i for i, _, _, f in cards if "t" in f}, "who": "对方",
                  "kept": bool(v.get("kept")), "guest": bool(v.get("kept") or v.get("guest")),
                  "ufull_init": {}, "sim_util_gate": True, "par_t": {}, "par_hi": {},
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
            extra_y = {"scratch": (v.get("scratch") or {}).get(str(n), 0.0)}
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
            fair = (v.get("fair_jobs") or {}).get(str(n))
            if fair:
                extra_y.update(_P.fair_fields(fair), pool=fair.get("pool"))
            clock = (v.get("run_clocks") or {}).get(str(n))
            if clock:
                _restore_clock(clock, extra_y, u_y, gs)
            n_cards = live_cards.get(str(n))
            if y["hold"] or n in vr_set:
                n_cards = 0.0
            elif not _fin(n_cards):
                vr_l = y["vram"]
                vr = sum(vr_l) / (1024.0 * len(gs)) if gs and isinstance(vr_l, list) else 0.0
                n_cards = _S.card_share(y["ngpu"], vr, y.get("excl"), self.hw_vram, _S.snap_ngpus(self.S), jv)
            identity = (v.get("run_lanes") or {}).get(str(n))
            self.own.append(dict(y, key="_room%d" % n, lane=identity, list_id=identity, project=pr_y if isinstance(pr_y, str) and pr_y else None,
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

    def _base_snap(self, t) -> dict:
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
        ts.extend(last + _C.PAR_STEP_S for last in self.S["par_t"].values())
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
        if self.reserved:
            S["holds"].update(self.reserved)
        return S

    def spec_for(self, x, cache=None):
        """按目标物理机型号 self.model 适配任务 x 的 dur / cut / c_ref（#920/#962）。"""
        curve = x.get("durk")
        if x.get("hold") or not self.model or not getattr(curve, "_has_model", False):
            return x
        dur, cut, ref = x.get("dur"), x.get("cut"), x.get("c_ref", 1.0)
        # 与分档时长共用求解器缓存。空元组表示原规格，无需复制当前行。
        key = ("spec", id(curve), self.model, dur, cut, frozenset(ref.items()) if isinstance(ref, dict) else ref)
        diff = cache.get(key) if cache is not None else None
        if diff is None:
            dm, dc, _ = _ps_dur_info(curve, 1, self.model, dur, cut, cache, fallback_cr=ref)
            cr = _ps_cr_of(curve, dm, self.model, cache, fallback_cr=ref)
            diff = (dm, dc, cr) if dm != dur or dc != cut or _cr_sig(cr) != _cr_sig(ref) else ()
            if cache is not None:
                cache[key] = diff
        if not diff:
            return x
        dm, dc, cr = diff
        result = dict(x, dur=dm, cut=dc)
        if cr is None:
            result.pop("c_ref", None)
        else:
            result["c_ref"] = cr.copy() if isinstance(cr, dict) else cr
        return result

    def place(self, x, t, end=None, _spec_done=False, cache=None, gpu_cpu_dyn=0.0, bar_u=None, indices=None, exact=False):
        """x 此刻在这台放不放得下（准入核心 place 判）：返回 (快照, 卡, 预计结束) 或 None（原因记在 why）。"""
        count(self.work, "place_calls")
        if self.ext_reg and self.ext_reg[4] and t < self.ext_t:
            self.why, self.code, self.firm, self.res = "借来的主机：对方超出预留，暂不放行", "ext_gpu", True, False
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
            xh_c, gate_code, why_g = _apply_sim_gates(xh, S, t, card_cap=self.card_cap,
                                              cap_until=self.cap_until, cap_init_lanes=self.cap_init_lanes)
            if xh_c is None:
                self.why, self.code, self.res = why_g, gate_code or "card_cap", False
                return None
            if indices:
                xh_c = _prefer_cards(xh_c, indices, S, cache, self.model, exact=exact)
            cs, why, res = _S.evaluate_candidate(xh_c, S, t, dyn=gpu_cpu_dyn)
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
            evs_set.update(last + _C.PAR_STEP_S for last in self.S["par_t"].values() if t < last + _C.PAR_STEP_S <= end_lim)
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
                    S0: dict = dict(self._base_snap(ev_t), ext=hold_ext)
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


def joint_host_pool(st, q, host):
    """预约和联合推演只采纳登记允许且当前执行池一致的同伴。"""
    pool = q["_hosts"].get(host)
    return pool if pool and (st.get("share") or {}).get("pool") == pool else None


def shared_list_rows(st, q, paths=None):
    """按规范路径匹配。单次查询按需扫描，批量采集按同伴建索引，同路径保留上报顺序。"""
    rows = st.get("shared_lists") or ()
    if paths is None:
        return (x for x in rows if _P.same_list(q, x.get("root"), x.get("jobs")))
    if not q.get("root") or not q.get("jobs"):
        return ()
    if id(st) not in paths:
        index = paths[id(st)] = {}
        for x in rows:
            index.setdefault(_P.list_key(x.get("root"), x.get("jobs")), []).append(x)
    return paths[id(st)].get(_P.list_key(q["root"], q["jobs"]), ())


def consumer_list(st, q, host, paths=None):
    """推演和多机试放只采纳同一清单、同代授权、同执行池的消费者。"""
    meta = q.get("joint")
    if not _P.consumes(st, q["shared"], q["project"] if meta else None, joint=meta) or _C.SHARED_CAP not in (st.get("caps") or ()):
        return None
    row = next(iter(shared_list_rows(st, q, paths)), None)
    if not row or row.get("drain") or bool(row.get("joint")) != bool(meta):
        return None
    if meta and (row.get("joint") != q["key"] or row.get("generation") != q["generation"]
                 or not joint_host_pool(st, q, host)):
        return None
    return row


def host_can_hold(st, pid, project, list_pk=None, name=None, *, now=None, dur_min=_UNSET, known=True, joint_q=None, admit_min=None, scratch=0.0, requeue=False):
    """共有算力池/域单点预约排空（#798/#908）的候选主机资格唯一判定：
    主机状态 st 健康且正在消费来源 pid 下项目 project 的共享清单、已报 shared_room，无满盘闸门（disk_gate）、
    内存闸门（gate）、借用整机退让（guest.block）或挡住该项目的持久临时指令（drain / pause / guest target / 已过或不足以跑完的 deadline），
    且该清单与该行在 st 上未被整条阻塞或行级前置条件挡住（shared_lists.drain / !take、waiting 的 miss / held / dep / elsewhere）时返回 True。"""
    # 仅有在跑行时没有积压推演快照。移池用同一轮状态中的策略，资源由 FitHost 实测复核。
    if not isinstance(st, dict) or not (st.get("room") if requeue else st.get("shared_room")):
        return False
    if (joint_q or {}).get("per_host") and _P.PER_HOST_CAP not in (st.get("caps") or ()):
        return False
    view = st if requeue else peer_room(st)
    if scratch and not requeue and _S.scratch_block({"scratch": scratch}, dict(view or {}, jobs=[], brief=True)):
        return False
    if not view or _P.job_block(view, dict(name=name, admit_min=admit_min), project, joint_q or {"shared": pid}):
        return False
    pool = pid
    meta = joint_q.get("joint") if isinstance(joint_q, dict) else None
    if meta and isinstance(joint_q, dict):
        pool = joint_host_pool(st, joint_q, st.get("host"))
        if (not pool
                or (now is not None and now - (st.get("t") or 0) > _C.STATUS_STALE_S)):
            return False
    if not _P.consumes(st, pid, project, joint=meta) or _C.SHARED_CAP not in (st.get("caps") or ()):
        return False
    if (st.get("disk_gate") or {}).get("on") or (st.get("gate") or {}).get("on"):
        return False
    if (st.get("guest") or {}).get("block"):
        return False
    raw_t = now if now is not None else st.get("t")
    t_ref = float(raw_t) if _fin(raw_t) and raw_t > 0 else 0.0
    overrides = [o for o in st.get("overrides") or () if isinstance(o, dict)]
    if _P.override_hit(overrides, project, t_ref, shared=pool, skip_deadline=True):
        return False
    cut = _P.cutoff(o for o in overrides if _fin(o.get("at")) and o["at"] > 0)
    if cut:
        # 未传时长只核截止是否已到；明确传 None 表示无估时，须看所有截止的许可。
        if dur_min is not _UNSET and dur_min is not None and not _fin(dur_min):
            return False
        if dur_min is _UNSET or (not t_ref and dur_min is not None):
            dur_min = 0
        if _P.cut_block(t_ref, cut, dur_min, known=known):
            return False
    if list_pk:
        for sl in st.get("shared_lists") or ():
            if isinstance(sl, dict) and sl.get("pool") == pid and _P.path_key(_P.list_path(sl.get("root"), sl.get("jobs"))) == list_pk:
                if meta and isinstance(joint_q, dict) and (sl.get("joint") != meta["id"] or sl.get("generation") != joint_q["generation"]):
                    return False
                if sl.get("drain") or not (sl.get("take") or (sl.get("idle_claim") if requeue else sl.get("empty"))):
                    return False
                break
        else:
            if meta:
                return False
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
            if name is not None and wn == name and (
                    w.get("miss") or w.get("held") or w.get("dep") or w.get("elsewhere")
                    or _P.policy_wait(w)):
                return False
    return True


def peer_room(st):
    """旧版同行可能同时发布旧房间和查询失败标志，不能据旧房间准入。"""
    view = st.get("shared_room")
    if st.get("job_limit_error") or (view and st.get("job_limit_revision") != view.get("job_limit_revision")):
        return None
    if view and "scratch_room" in view and _C.SCRATCH_CAP not in (st.get("caps") or ()):
        view = dict(view, scratch_room=None)
    if view and _P.admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpu_blocked"):
        return dict(view, gpu_blocked=True)
    return view


def room_run_snap(st, t_ref):
    """将 peer 状态 st 还原为仅含此刻在跑任务与外部实况的 place 快照（#798）：
    复用 _RoomHost(shared_room)，按 nrun（旧版 worker 缺 nrun 时按 t0 <= t_ref + 1）剔除私有队列未来 plan 行，
    并补入 st.gpu_procs（外部进程与停不了的保活）、st.room.other_cpu 与 st.external，使 intruders 判定与真放行 100% 等价。"""
    view = peer_room(st)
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
    for g in _P.admission_info(st.get("info") or {}, st.get("gpu_procs_ok")).get("gpus") or ():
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
    unknown = "run_lanes" not in view or any(not y.get("list_id") for y in jobs)
    return dict(H.S, jobs=jobs, unknown_lanes=unknown, ext=ext, gp=gp, cpu=other_cpu, holds=dict(H.repairs), gholds={}, brief=True, sim_util_gate=False, ufull_init={})


def host_ready_wait(S_run, x, t_ref, *, immediate=False):
    """计算一台主机在仅含此刻在跑任务的快照 S_run 下，自其自身时钟参考时刻 t_ref 起预计最早何时能满足任务 x（#798）：
    复用 sched.place。immediate 只查此刻，失败返回 None。其余情况继续遍历已知结束事件点。
    返回：
    - (0, wait_s)：已知预计等待秒数（wait_s >= 0.0，0.0 表示此刻立即可放行）；
    - (1, unk_n)：硬件、外部条件与已知任务截止约束（cut）均满足、仅被 unk_n 个未知时长（t1 is None）在跑任务挡住；
    - None：本机硬件放不下（nofit_*）、外部进程占着（*_theirs / ext_gpu）、无卡、超推演视界或腾空前已过截止（cut）。"""
    if not S_run or (x.get("per_host") and S_run.get("unknown_lanes")):
        return None
    x_probe = dict(x, allowed=None, no_hold=None, hold_eta=None)
    cur_jobs = [y for y in (S_run.get("jobs") or ()) if y["t1"] is None or y["t1"] > t_ref]
    repairs = _CR.active(S_run.get("holds"), t_ref)
    S0 = dict(S_run, jobs=list(cur_jobs), holds=dict(repairs), gholds={}, brief=True)
    cs, _, res = _S.place(x_probe, S0, t_ref)
    if cs is not None:
        return (0, 0.0)
    if immediate or (not res and S0.get("code") not in ("tag", "crash_hold", "per_host")):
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
