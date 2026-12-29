"""平台 GPU 用量、漏项补计与替换作业扣旧。"""

from __future__ import annotations

from typing import Callable, Iterator, Mapping, NamedTuple

from .fleet_jobs import _job_active

JobId = Callable[[dict], str | None]
PoolClass = Callable[[dict, str], bool]


def job_gpus(j: dict | None, *, detail: dict | None = None, boot_rec: dict | None = None,
              state_rec: dict | None = None, host: dict | None = None, cached_gpu: int | None = None,
              pos_gpus: Callable[[object], int | None], job_id: JobId,
              worker_fresh: Callable[[dict], bool], server_gpus: Callable[..., int | None],
              default: int | None = 1) -> int | None:
    """平台运行中作业占用 GPU 卡数的唯一实现（reconcile / _quota / _enforce_pool_quota 共用，#903）：
    1) 优先取本次详情 detail["gpu"]（from_detail 或 _unlisted_ports 刚读回的 gpuTotal 汇总）；
    2) 其次取作业行自身携带的正整数 gpuTotal / allocatedQuantity / gpu；
    3) 其次复用 fleetboot.server_gpus(default=None)（实时采集 sample/新鲜 host.gpus → boot.json clone 汇总/gpu → 历史样本/快照；
       若 j 与 boot_rec 同时存在不同 job_id 则禁止跨 ID 误套旧作业卡数）；
    4) 再回退 cached_gpu（platform.json 缓存的已知卡数）；
    5) 缺省返回 default（默认 1；传 None 时供 reconcile 区分已知/未知，避免向未登记作业写假 1）。"""
    if isinstance(detail, dict):
        dg = pos_gpus(detail.get("gpu"))
        if dg is not None:
            return dg
    if isinstance(j, dict):
        for k in ("gpuTotal", "allocatedQuantity", "gpu"):
            jg = pos_gpus(j.get(k))
            if jg is not None:
                return jg
    jid = job_id(j) if isinstance(j, dict) else None
    boot_jid = job_id({"id": boot_rec.get("job_id")}) if isinstance(boot_rec, dict) else None
    id_mismatch = bool(jid and boot_jid and jid != boot_jid)
    if not id_mismatch and (state_rec is not None or host is not None or boot_rec is not None):
        st = state_rec if isinstance(state_rec, dict) else {}
        live = worker_fresh(host) if isinstance(host, dict) else False
        sg = server_gpus(
            sample=None if (st.get("down") and not live) else st.get("sample"),
            boot_rec=boot_rec,
            host=host if live else None,
            fallback_sample=st.get("sample"),
            fallback_host=host,
            default=None,
        )
        if sg is not None:
            return sg
    cg = pos_gpus(cached_gpu)
    if cg is not None:
        return cg
    return default


def slot_indexes(sl: list[dict], boots: dict, active_ids: set[str]) -> tuple[dict, dict]:
    by_jid: dict[str, tuple[str | None, dict | None]] = {}
    by_name_pool: dict[tuple[str, str], str] = {}
    for s in sl:
        by_name_pool[(str(s["job"]), str(s["pool"]))] = s["id"]
    for sid, e in boots.items():
        if not isinstance(e, dict):
            continue
        jid = e.get("job_id")
        if jid and (sid in active_ids or jid not in by_jid):
            by_jid[str(jid)] = (sid if sid in active_ids else None, e)
    return by_jid, by_name_pool


def platform_indexes(plat: dict, job_id: JobId, pos_gpus: Callable[[object], int | None]) -> tuple[dict, set[str]]:
    plat_gpu: dict[str, int] = {}
    for row in (plat.get("running") or []):
        if isinstance(row, dict) and (jid := job_id(row)) is not None:
            g = pos_gpus(row.get("gpu"))
            if g is not None:
                plat_gpu[jid] = g
    plat_stopped = {str(x) for x in (plat.get("stopped") or ())}
    return plat_gpu, plat_stopped


def local_online(worker: bool, host: dict | None, ctx: dict, sid: str, worker_fresh: Callable[[dict], bool]) -> bool:
    if worker:
        if not isinstance(host, dict):
            return False
        hl = host["health"] if isinstance(host.get("health"), dict) else {}
        return worker_fresh(host) and hl.get("state") == "ok"
    st = ctx["sts"].get(sid)
    if not isinstance(st, dict):
        return False
    return int(st.get("fails") or 0) == 0 and not st.get("down") and bool(st.get("sample") or st.get("last"))


class Usage(NamedTuple):
    total: int
    by_jid: dict[str, int]
    unknown: list[dict]
    seen: set[str]
    counted: set[str]


def active_usage(rows: list[dict], cfg: dict, priv: bool, ctx: dict, extra_g: dict, *,
                 unique_jobs: Callable[[list[dict]], list[dict]], job_id: JobId, is_private: PoolClass,
                 gpus: Callable[..., int | None]) -> Usage:
    """按去重后的全量行记已见 ID，只有活跃行占卡。未知卡数先计一卡下界。"""
    total = 0
    by_jid: dict[str, int] = {}
    unknown: list[dict] = []
    uniq = unique_jobs(rows)
    seen_all_ids = {jid for j in uniq if (jid := job_id(j)) is not None}
    counted_sids: set[str] = set()
    for j in uniq:
        if not _job_active(j) or is_private(cfg, j.get("poolName") or "") != priv:
            continue
        jid = job_id(j) or ""
        sid, boot_rec = ctx["by_jid"].get(jid, (None, None))
        if sid is None:
            cand_sid = ctx["by_name_pool"].get((str(j.get("taskName") or ""), str(j.get("poolName") or "")))
            if cand_sid:
                cand_boot = ctx["boots"].get(cand_sid)
                cand_jid = job_id({"id": cand_boot.get("job_id")}) if isinstance(cand_boot, dict) else None
                if not (jid and cand_jid and jid != cand_jid):
                    sid, boot_rec = cand_sid, cand_boot
        if sid:
            counted_sids.add(sid)
        state_rec = ctx["sts"].get(sid) if sid else None
        host = ctx["hosts"].get(ctx["host_id_by_sid"].get(sid, sid)) if sid else None
        live_u = extra_g.get(j.get("id")) if j.get("id") in extra_g else extra_g.get(jid)
        detail = {"gpu": live_u} if live_u is not None else None
        g_known = gpus(j, detail=detail, boot_rec=boot_rec, state_rec=state_rec,
                       host=host, cached_gpu=ctx["plat_gpu"].get(jid), default=None)
        if g_known is None:
            unknown.append(j)
            g = 1
        else:
            g = g_known
        total += g
        if jid:
            by_jid[jid] = g
    return Usage(total, by_jid, unknown, seen_all_ids, counted_sids)


def missing_slots(usage: Usage, cfg: dict, priv: bool, ctx: dict, verified_jobs: Mapping[str, str] | None,
                  job_id: JobId, is_private: PoolClass) -> Iterator[tuple[dict, str | None, dict | None]]:
    for s in ctx["slots"]:
        sid = s["id"]
        if sid in usage.counted or is_private(cfg, s.get("pool") or "") != priv:
            continue
        brec = ctx["boots"].get(sid)
        bjid = job_id({"id": brec.get("job_id")}) if isinstance(brec, dict) else None
        if verified_jobs and verified_jobs.get(sid) in usage.by_jid:
            # 已核实的当前作业确实计入后，不再补算同一台的旧登记。
            continue
        if bjid and bjid in usage.seen:
            # 该已知作业已在本次列表里出现（且非活跃），不按本地缓存重算
            continue
        yield s, bjid, brec


def local_usage(s: dict, bjid: str | None, brec: dict | None, ctx: dict, extra_g: dict,
                gpus: Callable[..., int | None]) -> tuple[int, dict | None]:
    sid = s["id"]
    state_rec = ctx["sts"].get(sid)
    host = ctx["hosts"].get(ctx["host_id_by_sid"].get(sid, sid))
    live_u = extra_g.get(bjid) if bjid else None
    detail = {"gpu": live_u} if live_u is not None else None
    g_known = gpus(None, detail=detail, boot_rec=brec, state_rec=state_rec, host=host,
                   cached_gpu=ctx["plat_gpu"].get(bjid) if bjid else None, default=None)
    if g_known is None:
        return 1, {"id": bjid, "taskName": s.get("job") or sid, "poolName": s.get("pool")}
    return g_known, None


def pool_limit(cfg: dict, priv: bool) -> tuple[bool, int | None]:
    return priv, cfg.get("private_max") if priv else cfg.get("public_max")


def calc_deduct(cur_by_jid: dict[str, int], *, replacement: dict | None, claimed_old: set[str],
                cfg: dict, priv: bool, old_jid: str | int | None, old_fallback_gpus: int,
                job_id: JobId, is_private: PoolClass) -> tuple[int, str | None]:
    """跨池替换只扣同类、已计入且无人认领的旧卡，普通重开沿用原兜底。"""
    if replacement is not None:
        r_jid = job_id({"id": replacement.get("old_jid")})
        r_pool = str(replacement.get("old_pool") or "")
        if not r_jid or not r_pool:
            return 0, None
        if is_private(cfg, r_pool) != priv:
            return 0, None
        if r_jid in claimed_old or r_jid not in cur_by_jid:
            return 0, None
        r_cap = int(replacement.get("old_gpus") or cur_by_jid[r_jid])
        return min(cur_by_jid[r_jid], max(0, r_cap)), r_jid
    ok_key = str(old_jid) if old_jid is not None and str(old_jid) else None
    return ((cur_by_jid.get(ok_key) if ok_key else 0) or old_fallback_gpus), ok_key


def net_usage(total: int, deduct: int, reserved: int, add: int) -> int:
    return max(0, total - deduct) + reserved + add
