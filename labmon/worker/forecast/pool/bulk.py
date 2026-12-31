"""推演：单机与联合流体推进共用的同质规格判定。"""
from ... import common as _C, sched as _S
from ...pure import _fin
from ..rate import _cr_sig, _ps_cr_of, _ps_dur_info, _ps_k_of


def _fluid_job_ok(r, proj, dep_targets, live_ram=None, has_waiter=False):
    """单行是否满足远景流体推进全部安全护栏（非占位/非成组/无依赖/非依赖目标/有限正时长/无稳态回收，#920）。"""
    if has_waiter or r.get("joint_error") or r.get("timeout_min") or r.get("miss") or r.get("miss_hosts") or r.get("hold") or r.get("gang") or r.get("deps") or r.get("deps_any") or r.get("v_tail"):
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
        round(float(r.get("cpus") or 0.0), 3), r.get("cpu_src"), r.get("scratch", 0.0), r.get("scratch_error"),
        r.get("excl"), bool(r.get("share_gpu")), r.get("tag"),
        r.get("admit_min"), round(float(r.get("dur") or 0.0), 4),
        None if r.get("cut") is None else round(float(r["cut"]), 4), r.get("cut_base"),
        None if r.get("util") is None else round(float(r["util"]), 2), cr_r,
        _fluid_dk_sig(r, models=models, cache=cache, sig_memo=sig_memo), al, bool(par_gate),
    )
