"""推演：容量协议、外部占用与同伴快照。"""
import json
from .. import common as _C, crash as _CR, pure as _P, sched as _S
from ..pure import _fin, _norm_cr_spec, _rel_t1
from .base import (
    CPU_PLAN_STEP, ETA_PLAN_STEP_S, STICKY_NEAR_S, RAM_PLAN_STEP_GB, SCRATCH_PLAN_STEP_GB, VRAM_PLAN_STEP_MB,
    _SIM_EPHEMERAL_KEYS, _check_budget, _iint, _plan_sample,
)
from .rate import _cr_coarse, _cr_wire, _ps_cr_of, _ps_k_of, _timeout_at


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


def _clock_key(clocks, stable, now):
    def sample(i, k, val):
        if _fin(val):
            if k == "overrun_at" and now is not None and val > now + STICKY_NEAR_S:
                return stable((k, i), val, STICKY_NEAR_S)
            if k in ("natural_t1", "timeout_at"):
                return stable((k, i), val, ETA_PLAN_STEP_S)
        return val
    return {i: {k: sample(i, k, v) for k, v in clock.items() if k not in ("equiv_run_s", "mono_elapsed")}
            for i, clock in clocks.items()}


def room_key(v, prev=None, anchors=None, *, scratch=True, now=None):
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
        base["run_clocks"] = _clock_key(v["run_clocks"], stable, now)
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
