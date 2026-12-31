"""推演：单机与联合流体推进共用的单行折批判定。"""
from ... import common as _C, sched as _S
from ...pure import _fin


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
