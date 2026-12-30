"""个人用量字段与项目预算。只处理传入的观测，不读临时机或池数据库。"""
from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from ..ephemeral_fields import EphemeralError, _num
from . import ownership
from .quota import (
    COLAB_LOW_CU, DATE_RE, _burn_until, _norm_expire_at, _norm_ledger, _norm_subscription,
    _valid_cu_rate, colab_effective_expire_at, colab_lots,
)


DRIVE_KEYS = ("total_gb", "used_gb", "trash_gb", "free_gb")


def _blank_colab() -> dict:
    return {
        "balance": None,
        "rate": None,
        "active": None,
        "updated": None,
        "expire_at": None,
        "subscription": None,
        "last_ended_at": None,
        "active_at": None,
        "over_since": None,
        "over_project": None,
        "drive": None,
        "ledger": None,
    }


def _has_colab_data(d: dict) -> bool:
    """判断个人 Colab 摘要字典是否包含有效已同步数据、到期日或 Google Drive 额度。"""
    dr = d.get("drive")
    has_drive = isinstance(dr, dict) and any(dr.get(k) is not None for k in DRIVE_KEYS)
    return (
        d.get("balance") is not None
        or d.get("rate") is not None
        or (d.get("active") is not None and d["active"] > 0)
        or d.get("updated") is not None
        or bool(d.get("expire_at"))
        or bool(d.get("subscription"))
        or has_drive
    )


def _read_usage_numbers(raw: dict, base: dict) -> None:
    for k in ("balance", "rate", "updated", "last_ended_at", "active_at", "over_since"):
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            base[k] = float(v)
    act = raw.get("active")
    if isinstance(act, int) and not isinstance(act, bool) and act >= 0:
        base["active"] = act


def read_summary(raw, norm_drive, valid_project):
    if not isinstance(raw, dict) or not raw:
        return _blank_colab()
    base = _blank_colab()
    _read_usage_numbers(raw, base)
    exp = raw.get("expire_at")
    if isinstance(exp, str) and DATE_RE.fullmatch(exp):
        base["expire_at"] = exp
    sub = raw.get("subscription")
    if isinstance(sub, dict):
        try:
            base["subscription"] = _norm_subscription(sub, compact=True)
        except EphemeralError:
            base["subscription"] = None
    op = raw.get("over_project")
    if isinstance(op, str) and valid_project(op):
        base["over_project"] = op
    base["ledger"] = _norm_ledger(raw.get("ledger"))
    dr = raw.get("drive")
    try:
        base["drive"] = norm_drive(dr, at=dr.get("at"), keep_history=True) if isinstance(dr, dict) else None
    except EphemeralError:
        base["drive"] = None
    ds = raw.get("drive_summary")
    if isinstance(ds, dict):
        base["drive_summary"] = ds
    return dict(base)


def _usage_values(body: dict) -> dict:
    patch: dict[str, Any] = {}
    for key, limit in (("balance", 1_000_000.0), ("rate", 10_000.0)):
        if key in body:
            v = _num(body[key], key, lo=0.0, hi=limit)
            patch[key] = round(v, 2) if v is not None else None
    if "active" in body:
        active = body["active"]
        if active is not None and (isinstance(active, bool) or not isinstance(active, int) or active < 0 or active > 100):
            raise EphemeralError(400, "active 须为 0–100 的整数或 null")
        patch["active"] = active
    return patch


def usage_patch(body: dict, t: float) -> dict:
    patch = _usage_values(body)
    usage_touched = any(v is not None for v in patch.values())
    if "expire_at" in body:
        patch["expire_at"] = _norm_expire_at(body["expire_at"])
    if "subscription" in body:
        patch["subscription"] = body["subscription"]  # 写事务内合并订阅字段后统一校验
    if "drive" in body:
        patch["drive"] = body["drive"]
    if "drive_summary" in body:
        patch["drive_summary"] = body["drive_summary"]
    if "updated" in body:
        v = _num(body["updated"], "updated", lo=0.0)
        patch["updated"] = round(min(v, t + 60.0), 3) if v is not None else None
    elif usage_touched:
        patch["updated"] = round(t, 3)
    return patch


def summarize_colab_budget_pools(pools: Sequence[Mapping[str, Any]]) -> dict | None:
    """将按 pool_id 分组计算出的各池预算摘要汇总为项目级 colab_budget（兼顾向后兼容与多池隔离，P1-13）。"""
    if not pools:
        return None
    # 主展示池优先选告警中（short/low）或有在线/排队的池
    primary = max(
        pools,
        key=lambda p: (
            2 if p.get("short") else (1 if p.get("low") else 0),
            1 if p.get("run_end") is not None else 0,
            int(p.get("queued_n") or 0),
            1 if p.get("balance") is not None else 0,
        ),
    )
    run_ends = [float(p["run_end"]) for p in pools if p.get("run_end") is not None]
    # 跨池同名未知估时任务按 pool_id 消歧，避免汇总去重丢失计数（P2-4）
    label_counts: dict[str, int] = {}
    for p in pools:
        for u in p.get("queued_unknown") or ():
            us = str(u)
            label_counts[us] = label_counts.get(us, 0) + 1
    unk: list[str] = []
    for p in pools:
        pid_s = str(p.get("pool_id") or "")
        for u in p.get("queued_unknown") or ():
            us = str(u)
            item = f"{pid_s}:{us}" if (pid_s and label_counts.get(us, 0) > 1 and not us.startswith(f"{pid_s}:")) else us
            unk.append(item)
    out = dict(primary)
    out["run_end"] = max(run_ends) if run_ends else None
    out["queued_n"] = sum(int(p.get("queued_n") or 0) for p in pools)
    out["queued_cu"] = round(sum(float(p.get("queued_cu") or 0.0) for p in pools), 1)
    out["queued_unknown"] = unk
    out["short"] = any(bool(p.get("short")) for p in pools)
    out["low"] = any(bool(p.get("low")) for p in pools)
    out["pools"] = [dict(p) for p in pools]
    return out


def _queue_tag(ln):
    return str((ln.get("queue") or ln.get("id") or "") if ln else "")


def _budget_target(j, ln, pool_id, pool_phys, per_host, t):
    """在线主机按各自的时间线计费，无绑定的池任务按池速率估算。"""
    is_pool_lane = bool(ln and ln.get("type") == "colab_pool" and ownership.is_colab_pool_id(ln.get("host"))
                        and ownership.canonical_pool_id(ln.get("host")) == pool_id)
    hid = j.get("host") or (ln.get("host") if ln else None)
    h = pool_phys.get(str(hid)) if hid else None
    q_tag = _queue_tag(ln)
    if h is not None and h.get("ok"):
        ph = per_host.setdefault(str(hid), {"run": t, "end": None, "unk": []})
        return True, ph, q_tag
    return is_pool_lane, None, q_tag


def _queue_on_host(ph, j, q_tag):
    if j.get("plan_start_ts") is not None and j.get("eta_ts") is not None:
        ph["end"] = max(ph["end"] or 0.0, float(j["eta_ts"]))
    else:
        ph["unk"].append((q_tag, str(j["id"])))


def _unbound_queue_cu(j, rate, q_tag, unknown_items):
    est_m = j.get("est_min")
    pool_r = _valid_cu_rate(rate)
    if isinstance(est_m, (int, float)) and est_m > 0 and pool_r:
        return (float(est_m) / 60.0) * pool_r
    unknown_items.append((q_tag, str(j["id"])))
    return 0.0


def _host_queue_cu(per_host, pool_phys, host_rate, jobs, lane_by_id, queued_cu, unknown_items):
    for hid, ph in per_host.items():
        if ph["end"] is None:
            unknown_items.extend(ph["unk"])
            continue
        h = pool_phys[hid]
        r = host_rate(h)
        if r:
            queued_cu += max(0.0, ph["end"] - ph["run"]) / 3600 * r
            unknown_items.extend(ph["unk"])
        else:
            for j in jobs:
                jln = lane_by_id.get(j.get("lane"))
                if j.get("status") == "queued" and (j.get("host") or (jln or {}).get("host")) == hid:
                    unknown_items.append((_queue_tag(jln), str(j["id"])))

    return queued_cu


def _unknown_labels(unknown_items):
    # 同池跨清单重名未知估时任务按清单名消歧，避免丢计数（P2-4）
    name_cnt: dict[str, int] = {}
    for _qt, jn in unknown_items:
        name_cnt[jn] = name_cnt.get(jn, 0) + 1
    return [f"{qt}:{jn}" if (qt and name_cnt.get(jn, 0) > 1) else jn for qt, jn in unknown_items]


def _job_budget(pool_id, pool_phys, jobs, lane_by_id, t, host_rate, rate):
    run_end: float | None = None
    queued_cu = 0.0
    queued_n = 0
    unknown_items: list[tuple[str, str]] = []
    per_host: dict[str, dict[str, Any]] = {}

    for j in jobs:
        ln = lane_by_id.get(j.get("lane"))
        included, ph, q_tag = _budget_target(j, ln, pool_id, pool_phys, per_host, t)
        if not included:
            continue
        if j.get("status") == "running":
            if j.get("eta_ts") is not None and j.get("eta_source") != "无估时":
                run_end = max(run_end or 0.0, float(j["eta_ts"]))
                if ph is not None:
                    ph["run"] = max(ph["run"], float(j["eta_ts"]))
        elif j.get("status") == "queued":
            queued_n += 1
            if ph is not None:
                _queue_on_host(ph, j, q_tag)
            else:
                queued_cu += _unbound_queue_cu(j, rate, q_tag, unknown_items)

    queued_cu = _host_queue_cu(per_host, pool_phys, host_rate, jobs, lane_by_id, queued_cu, unknown_items)
    return run_end, queued_n, queued_cu, _unknown_labels(unknown_items)


def pool_budget(pool_id, user, d, pool_phys, jobs, lane_by_id, t, host_rate):
    """单池分别预估在跑和排队消耗，未绑定主机的原生队列也计入。"""
    bal, rate, upd = d.get("balance"), d.get("rate"), d.get("updated")
    until, waste = _burn_until(colab_lots(d, upd) if upd else [], rate, upd)

    run_end, queued_n, queued_cu, unknown = _job_budget(pool_id, pool_phys, jobs, lane_by_id, t, host_rate, rate)
    watch = bool(rate) and d.get("sync_stale") is None and any(h.get("ok") for h in pool_phys.values())
    return {
        "user": user, "pool_id": pool_id,
        "balance": bal, "rate": rate, "updated": upd, "sync_stale": d.get("sync_stale"),
        "expire_at": d.get("expire_at"), "subscription": d.get("subscription"),
        "effective_expire_at": colab_effective_expire_at(d["next_lot"], d.get("expire_at"), d["pre_open"]),
        "until": until, "waste": waste, "next_lot": d["next_lot"], "pre_open": d["pre_open"],
        "run_end": run_end,
        "queued_n": queued_n, "queued_cu": round(queued_cu, 1), "queued_unknown": unknown,
        "short": watch and run_end is not None and until is not None and until < run_end,
        "low": watch and bal is not None and bal < COLAB_LOW_CU,
        "drive": d.get("drive"),
    }
