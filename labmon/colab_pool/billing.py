"""余额增量合并、CU 权重拆账、执行限额与预留对账。"""
from __future__ import annotations

import math
import sqlite3
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence, cast
from dataclasses import dataclass, field

from .. import lease as LS
from .. import store as DB
from .. import util
from ..records import log_events

from .model import (
    ColabPoolError, POOL_CU_LIMITS, INFLIGHT_GRAB_STATES, CU_LEDGER_NOTE, CU_UNIT_SCALE, DEFAULT_IDLE_RELEASE_S, DEFAULT_TIMEOUT_MIN, USER_ID_RE,
    _ACCEL_CANON, _UNSET_BAL, _canonical_user, _cu_grant_tol, _json_dumps, _json_loads_dict, _mapping_or_empty,
    _norm_colab_grab, _provider_row, _sync_pstate_drive_views, _write_provider_state_in_tx, colab_pool_id,
    normalize_drive_summary,
)
from .pools import _member_fairness, _ensure_pool_row_in_tx, ensure_migrated


def _overlap_s(a0: float, a1: float, b0: float, b1: float) -> float:
    lo = max(a0, b0)
    hi = min(a1, b1)
    return max(0.0, hi - lo)


def _allocate_cu_units(total_cu: float, weights: Sequence[float]) -> list[float]:
    """万分之一 CU 整数单位 + 最大余数法分配（P1-11）：
    保证所有桶非负且 sum(units) == round(total_cu * 10000) 严格守恒（任意多桶小额 100% 无损）。"""
    total_units = int(round(float(total_cu) * CU_UNIT_SCALE))
    n = len(weights)
    if total_units <= 0 or n == 0:
        return [0.0] * n
    clean_w = [max(0.0, float(w)) for w in weights]
    sum_w = sum(clean_w)
    if sum_w <= 0.0:
        return [0.0] * n
    exacts = [total_units * (w / sum_w) for w in clean_w]
    floors = [int(math.floor(e)) for e in exacts]
    rems = [e - f for e, f in zip(exacts, floors)]
    left = total_units - sum(floors)
    if left > 0:
        order = sorted(range(n), key=lambda i: (-rems[i], -clean_w[i], i))
        for idx in order[:left]:
            floors[idx] += 1
    assert all(u >= 0 for u in floors) and sum(floors) == total_units
    return [u / float(CU_UNIT_SCALE) for u in floors]


def _merge_spans(spans: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged: list[list[float]] = []
    for a, b in ordered:
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [(x[0], x[1]) for x in merged]


def _estimate_uncovered_tail_cu(
    s0: float,
    s1: float,
    ledger_cu: float,
    ledger_t1: float | None,
    *,
    rate: Any = None,
    prev_provisional: float = 0.0,
) -> float:
    """统一计算已结束 attempt 未被余额账本覆盖尾段 (max_t1, end_ts] 的暂估 CU（_settle_cu_delta_in_tx 与 _reconcile_attempt_cu_in_tx 唯一实现）。"""
    cov_t = max(s0, float(ledger_t1)) if ledger_t1 is not None else s0
    uncov_s = max(0.0, s1 - cov_t)
    if uncov_s <= 0.0:
        return 0.0
    if isinstance(rate, (int, float)) and not isinstance(rate, bool) and math.isfinite(float(rate)) and float(rate) > 0.0:
        return round((uncov_s / 3600.0) * float(rate), 4)
    if ledger_cu > 0.0 and cov_t > s0:
        inferred_rate = ledger_cu / ((cov_t - s0) / 3600.0)
        return round((uncov_s / 3600.0) * inferred_rate, 4)
    return round(max(0.0, float(prev_provisional or 0.0) - max(0.0, ledger_cu)), 4)


def _shared_balance_through(conn, pid):
    """重放旧窗口和单次结转都只认真实余额采样，不能用费率刷新时刻代替。"""
    row = _provider_row(conn, pid)
    through = _json_loads_dict(row[0]).get("balance_updated") if row else None
    return through if type(through) in (int, float) else None


def _attempt_meta(cache, aid, raw):
    """单个余额窗口内复用同一份尝试元数据，重放下一窗时重新读取。"""
    if aid not in cache:
        cache[aid] = _json_loads_dict(raw)
    return cache[aid]


def _refresh_provisional_in_tx(conn: sqlite3.Connection, pid: str, covered_until: float, *, cache=None) -> None:
    """全覆盖按暂估索引清账，部分覆盖按截止索引重切共享尾段。"""
    if cache is None:
        cache = {}
    bounds = (pid, covered_until, covered_until + 1e-3)
    rows = conn.execute(
        "SELECT attempt_id, meta_json FROM colab_attempts INDEXED BY idx_colab_pending_cu "
        f"WHERE pool_id=? AND start_ts<? AND end_ts<=? AND {DB.COLAB_PENDING_CU}", bounds,
    ).fetchall()
    for aid, raw in rows:
        meta = _attempt_meta(cache, aid, raw)
        meta.update(cu_estimated=False, provisional_cu=0.0, reconciled_at=round(covered_until, 3))
        conn.execute("UPDATE colab_attempts SET meta_json=? WHERE attempt_id=?", (_json_dumps(meta), aid))
    # 共享槽即使此前没有暂估或本窗分到零，也要按真实余额水位重算。
    partial = [aid for aid, raw in conn.execute(
        "SELECT attempt_id, meta_json FROM colab_attempts INDEXED BY idx_colab_cu_end "
        f"WHERE pool_id=? AND start_ts<? AND {DB.COLAB_CU_END}>? AND {DB.COLAB_FINISHED}", bounds,
    ) if _attempt_meta(cache, aid, raw).get("shared")]
    if partial:
        _refresh_settled_attempts_in_tx(conn, [], [], covered_until, covered_until, previous_aids=partial, cache=cache)


if TYPE_CHECKING:
    _Instance = tuple[str, str]
    _Spans = dict[_Instance, list[tuple[float, float]]]


@dataclass
class _CuWindow:
    """同一余额区间内按实例累计的权重及已计费时段。桶的顺序决定最大余数并列时的分配。"""

    meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    buckets: list[dict[str, Any]] = field(default_factory=list)
    job_spans: _Spans = field(default_factory=dict)
    covered: _Spans = field(default_factory=dict)
    online: set[_Instance] = field(default_factory=set)
    rates: dict[_Instance, float] = field(default_factory=dict)
    lease_rates: dict[_Instance, float | None] = field(default_factory=dict)


def _slot_vram(meta):
    return _positive_finite_float(meta.get("vram_gb") or meta.get("reserved_vram_gb"))


def _vm_segments(rows):
    """同刻先退后入。每段各槽只分一台 VM 的秒数，末槽取余量。"""
    events = [(t, entering, i) for i, (lo, hi, *_) in enumerate(rows)
              for t, entering in ((lo, True), (hi, False))]
    active = {}
    prev = 0.0
    for t, entering, i in sorted(events):
        if active and t > prev:
            values = list(active.values())
            sizes = [vram for _, vram in values]
            if not all(size and size > 0 for size in sizes):
                sizes = [1.0] * len(values)
            total = math.fsum(sizes)
            left = t - prev
            for j, ((key, _), size) in enumerate(zip(values, sizes)):
                seconds = left if j == len(values)-1 else (t - prev) * (size / total)
                yield prev, t, key, seconds, len(values)
                left -= seconds
        if entering:
            active[i] = rows[i][2:]
        else:
            del active[i]
        prev = t


def _shared_seconds(conn, pid, start, end, *, cache=None):
    """批量计算拼卡尝试的等效独占秒数，供预算、暂估和视图共用。"""
    if cache is None:
        cache = {}
    # 一元 + 排除按开始时间回扫历史，旧只读库没有截止索引也能查询。
    groups = {}
    for aid, hid, iid, lo, hi, raw in conn.execute(
        "SELECT attempt_id,host_id,instance_id,start_ts,end_ts,meta_json FROM colab_attempts "
        f"WHERE pool_id=? AND +start_ts<? AND {DB.COLAB_CU_END}>? "
        "ORDER BY +start_ts,end_ts,rowid", (pid, end, start)
    ):
        meta = _attempt_meta(cache, aid, raw)
        if not meta.get("shared"):
            continue
        span = max(start, lo), min(end, hi if hi is not None else end)
        if span[0] < span[1]:
            groups.setdefault((hid, iid), []).append((*span, aid, _slot_vram(meta)))
    seconds = {}
    for rows in groups.values():
        for _, _, aid, dt, _ in _vm_segments(rows):
            seconds[aid] = seconds.get(aid, 0.0) + dt
    return seconds


def _add_job_weights(
    conn: sqlite3.Connection,
    pool_id: str,
    owner: str,
    t0: float,
    t1: float,
    active_recs: Sequence[Mapping[str, Any]],
    window: _CuWindow,
) -> None:
    # 按截止时间定位重叠行，仍按原开始时间索引的顺序分配并列余数。
    att_rows = conn.execute(
        "SELECT attempt_id, project, job_name, host_id, instance_id, submitted_by, start_ts, end_ts, meta_json "
        f"FROM colab_attempts INDEXED BY idx_colab_cu_end WHERE pool_id=? AND start_ts<? AND {DB.COLAB_CU_END}>? "
        "ORDER BY start_ts,end_ts,rowid",
        (pool_id, t1, t0),
    ).fetchall()

    for r in active_recs:
        hid = str(r.get("host_id") or "")
        riid = str(r.get("instance_id") or "")
        cr = r.get("cu_rate")
        if hid and isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0:
            window.rates[(hid, riid)] = float(cr)

    groups: dict[_Instance, list] = {}
    for aid, proj, jname, hid, aiid, sub_by, st0, st1, mjson in att_rows:
        s0 = float(st0)
        s1 = float(st1) if st1 is not None else t1
        ov = _overlap_s(t0, t1, s0, s1)
        if ov <= 0:
            continue
        meta = _attempt_meta(window.meta, aid, mjson)
        hs = str(hid or "")
        iid_s = str(aiid or "")
        ikey = (hs, iid_s)
        rate_w = (_positive_finite_float(meta.get("rate_delta")) or _positive_finite_float(meta.get("cu_rate"))
                  or window.rates.get(ikey))
        span = (max(t0, s0), min(t1, s1))
        # 缺主机身份的旧记录不能互相吞并。
        groups.setdefault(ikey if hs else ("", str(aid)), []).append(
            (*span, len(window.buckets), _slot_vram(meta)))
        user_attr = str(sub_by or owner)
        if hs:
            window.job_spans.setdefault(ikey, []).append(span)
            window.covered.setdefault(ikey, []).append(span)
            if st1 is None or float(st1) >= t1:
                window.online.add(ikey)
        window.buckets.append({
            "kind": "pool_job",
            "user": user_attr,
            "project": str(proj or "") or None,
            "job_name": str(jname or "") or None,
            "attempt_id": str(aid),
            "host_id": hs or None,
            "weight": 0.0,
            "rate_est": rate_w,
        })

    for key, rows in groups.items():
        if key in window.job_spans:
            window.job_spans[key] = _merge_spans(window.job_spans[key])
        # 重叠段优先用实例实测值，缺测取本机已知费率。独跑保留原有逐尝试口径。
        shared_rate = window.rates.get(key) or max(window.buckets[i]["rate_est"] or 0 for _, _, i, _ in rows) or 1.0
        for _, _, idx, seconds, count in _vm_segments(rows):
            bucket = window.buckets[idx]
            rate = shared_rate if count > 1 else (bucket["rate_est"] or 1.0)
            bucket["weight"] += (seconds / 3600.0) * rate


def _subtract_spans(span: tuple[float, float], busy: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """从单个区间 [a, b] 中扣除一组占用区间，返回剩余非空子区间列表。"""
    a, b = span
    if b <= a:
        return []
    cur = a
    out: list[tuple[float, float]] = []
    for ba, bb in _merge_spans(busy):
        if bb <= cur:
            continue
        if ba >= b:
            break
        if ba > cur:
            out.append((cur, min(ba, b)))
        cur = max(cur, bb)
        if cur >= b:
            break
    if cur < b:
        out.append((cur, b))
    return out


def _lease_user(att_sub: object, holder: object, owner: str) -> str:
    """租约归属用户唯一口径：优先绑定尝试的 submitted_by，其次租约 holder，缺失才兜底 owner。"""
    return str(att_sub or "").strip() or str(holder or "").strip() or owner


def _last_pool_instance_user_in_conn(
    conn: sqlite3.Connection,
    pool_id: str,
    host_id: str,
    instance_id: str,
    t1: float,
    owner: str,
) -> str:
    """查询指定 (pool_id, host_id, instance_id) 在 <= t1 范围内最后占用热卡的用户（不跨 instance_id 串人）。"""
    if instance_id:
        inst_att_sql, inst_lease_sql, inst_params = "instance_id = ?", "l.instance_id = ?", (instance_id,)
    else:
        inst_att_sql = "(instance_id IS NULL OR instance_id = '')"
        inst_lease_sql = "(l.instance_id IS NULL OR l.instance_id = '')"
        inst_params = ()
    att_row = conn.execute(
        f"SELECT attempt_id, submitted_by, CASE WHEN end_ts IS NULL OR end_ts > ? THEN ? ELSE end_ts END AS eff_end "
        f"FROM colab_attempts WHERE pool_id = ? AND host_id = ? AND {inst_att_sql} AND start_ts <= ? "
        f"ORDER BY eff_end DESC, start_ts DESC, rowid DESC LIMIT 1",
        (t1, t1, pool_id, host_id, *inst_params, t1),
    ).fetchone()
    lease_row = conn.execute(
        f"SELECT l.attempt_id, l.holder, a.submitted_by, l.acquired_at "
        f"FROM colab_leases l LEFT JOIN colab_attempts a ON a.attempt_id = l.attempt_id "
        f"WHERE l.pool_id = ? AND l.host_id = ? AND {inst_lease_sql} AND l.acquired_at <= ? "
        f"ORDER BY CASE WHEN l.released_at IS NULL OR l.released_at > ? THEN ? ELSE l.released_at END DESC, "
        f"l.acquired_at DESC, l.rowid DESC LIMIT 1",
        (pool_id, host_id, *inst_params, t1, t1, t1),
    ).fetchone()
    if att_row is None and lease_row is None:
        return owner
    if att_row is None:
        return _lease_user(lease_row[2], lease_row[1], owner)
    att_id, att_sub, att_end = att_row
    if lease_row is not None:
        l_aid, l_holder, l_att_sub, l_acq = lease_row
        # 若租约在最近尝试结束后才新开（或同刻新开无 attempt 的准备租约），归属给该新租约用户
        if float(l_acq) > float(att_end) or (float(l_acq) == float(att_end) and l_aid is None):
            return _lease_user(l_att_sub, l_holder, owner)
        if not str(att_sub or "").strip() and l_aid and l_aid == att_id:
            return _lease_user("", l_holder, owner)
    return str(att_sub or "").strip() or owner


def _add_idle_weights(
    conn: sqlite3.Connection,
    pool_id: str,
    owner: str,
    t0: float,
    t1: float,
    window: _CuWindow,
) -> None:
    lease_rows = conn.execute(
        "SELECT l.host_id, l.instance_id, l.acquired_at, l.released_at, l.expires_at, "
        "l.holder, a.submitted_by, l.meta_json "
        "FROM colab_leases l LEFT JOIN colab_attempts a ON a.attempt_id = l.attempt_id "
        "WHERE l.pool_id = ? AND l.acquired_at < ? AND (l.released_at IS NULL OR l.released_at > ?) "
        "ORDER BY l.acquired_at ASC, l.rowid ASC",
        (pool_id, t1, t0),
    ).fetchall()
    lease_entries_by_inst: dict[tuple[str, str], list[tuple[float, float, str, float | None]]] = {}
    for lhid, liid, acq, rel, exp_at, lholder, att_sub, lmjson in lease_rows:
        hid_s = str(lhid)
        liid_s = str(liid or "")
        lkey = (hid_s, liid_s)
        # 区间终点统一取实际有效释放与到期边界 min(released_at, expires_at, t1)
        end_bounds = [t1]
        if rel is not None:
            end_bounds.append(float(rel))
        if exp_at is not None:
            end_bounds.append(float(exp_at))
        ls0 = max(t0, float(acq))
        ls1 = min(end_bounds)
        if ls1 <= ls0:
            continue
        still_active_at_t1 = (
            (rel is None or float(rel) > t1)
            and (exp_at is None or float(exp_at) > t1)
        )
        if still_active_at_t1:
            window.online.add(lkey)
        window.covered.setdefault(lkey, []).append((ls0, ls1))
        lmeta = _json_loads_dict(lmjson)
        lr = lmeta.get("cu_rate")
        lr_f = float(lr) if isinstance(lr, (int, float)) and not isinstance(lr, bool) and lr > 0 else None
        if lr_f is not None:
            window.lease_rates[lkey] = lr_f
        user_attr = _lease_user(att_sub, lholder, owner)
        lease_entries_by_inst.setdefault(lkey, []).append((ls0, ls1, user_attr, lr_f))

    for lkey, lentries in lease_entries_by_inst.items():
        hid_s, _ = lkey
        claimed: list[tuple[float, float]] = list(window.job_spans.get(lkey, []))
        idle_by_user: dict[str, list[Any]] = {}
        for ls0, ls1, user_attr, lr_f in sorted(lentries, key=lambda x: (x[0], x[1])):
            idle_segs = _subtract_spans((ls0, ls1), claimed)
            claimed.append((ls0, ls1))
            seg_s = sum(b - a for a, b in idle_segs)
            if seg_s <= 0.0:
                continue
            rate_est = lr_f if lr_f is not None else (window.lease_rates.get(lkey) or window.rates.get(lkey))
            eff_r = rate_est if rate_est is not None else 1.0
            acc = idle_by_user.setdefault(user_attr, [0.0, 0.0, None])
            acc[0] += seg_s
            acc[1] += (seg_s / 3600.0) * eff_r
            if rate_est is not None:
                acc[2] = rate_est
        for u, (idle_s, w_sum, r_est) in idle_by_user.items():
            if idle_s > 1.0:
                window.buckets.append({
                    "kind": "pool_idle",
                    "user": u,
                    "project": None,
                    "job_name": None,
                    "attempt_id": None,
                    "host_id": hid_s,
                    "weight": w_sum,
                    "rate_est": r_est,
                })


def _add_remaining_instance_weights(
    conn: sqlite3.Connection,
    pool_id: str,
    owner: str,
    active_recs: Sequence[Mapping[str, Any]],
    t0: float,
    t1: float,
    window: _CuWindow,
) -> None:
    for r in active_recs:
        hid_s = str(r.get("host_id") or "")
        riid_s = str(r.get("instance_id") or "")
        if not hid_s:
            continue
        rkey = (hid_s, riid_s)
        s0 = float(r.get("started_at") or r.get("created_at") or t0)
        end_r = r.get("ended_at") or r.get("down_at")
        if r.get("state") == "online":
            s1 = t1
            # t1 时刻仍在线的受管实例一律计入 window.online，防止租约释放后仍在线的尾段被误判为 external
            if s0 <= t1:
                if riid_s:
                    window.online.discard((hid_s, ""))
                    window.online.add(rkey)
                elif not any(h == hid_s for h, _ in window.online):
                    window.online.add(rkey)
        elif isinstance(end_r, (int, float)):
            s1 = float(end_r)
        else:
            s1 = t1
        r0 = max(t0, s0)
        r1 = min(t1, s1)
        if r1 <= r0:
            continue
        # 仅按同 (host_id, instance_id)（以及无 instance_id 历史记录）减除已计费时段，绝不跨新旧不同 instance_id 互相吞并
        cov_spans: list[tuple[float, float]] = []
        if riid_s:
            cov_spans.extend(window.covered.get(rkey) or ())
            cov_spans.extend(window.covered.get((hid_s, "")) or ())
        else:
            for (ch, _), csp in window.covered.items():
                if ch == hid_s:
                    cov_spans.extend(csp)
        rem_spans = _subtract_spans((r0, r1), cov_spans)
        rem_s = sum(ge - gs for gs, ge in rem_spans)
        window.covered.setdefault(rkey, []).append((r0, r1))
        if rem_s <= 1.0:
            continue
        # 若显式标记为池实例，或该同 (host_id, instance_id) 在本区间内承接过池任务/租约，其剩余在线时段归入 pool_idle
        is_pool_rec = (
            (r.get("billing_kind") == "pool")
            or (r.get("colab_pool") == pool_id and r.get("billing_kind") != "personal")
            or bool(cov_spans)
        )
        cr = r.get("cu_rate")
        rate_est = float(cr) if isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0 else None
        if rate_est is None:
            rate_est = window.lease_rates.get(rkey)
        eff_r = rate_est if rate_est is not None else 1.0
        # 按每个剩余空闲子区间的起点分别确定当时的最后占用者，同用户按首次出现顺序聚合
        if is_pool_rec:
            rem_by_user: dict[str, float] = {}
            for gs, ge in rem_spans:
                u = _last_pool_instance_user_in_conn(conn, pool_id, hid_s, riid_s, gs, owner)
                rem_by_user[u] = rem_by_user.get(u, 0.0) + (ge - gs)
        else:
            rem_by_user = {owner: rem_s}
        for user_attr, user_s in rem_by_user.items():
            if user_s <= 1.0:
                continue
            window.buckets.append({
                "kind": "pool_idle" if is_pool_rec else "personal",
                "user": user_attr,
                "project": None if is_pool_rec else (str(r.get("project") or "") or None),
                "job_name": None,
                "attempt_id": None,
                "host_id": hid_s,
                "weight": (user_s / 3600.0) * eff_r,
                "rate_est": rate_est,
            })


def _add_external_weights(owner: str, active_count: int | None, window: _CuWindow, t0: float, t1: float) -> None:
    extra_n = max(0, int(active_count) - len(window.online)) if active_count is not None else 0
    if extra_n > 0:
        base_n = max(1, len(window.online)) if window.buckets else 1
        avg_w = (sum(b["weight"] for b in window.buckets) / base_n) if window.buckets else ((t1 - t0) / 3600.0)
        window.buckets.append({
            "kind": "external",
            "user": owner,
            "project": None,
            "job_name": None,
            "attempt_id": None,
            "host_id": None,
            "weight": max(1e-6, avg_w * extra_n),
            "rate_est": None,
        })
    elif not window.buckets:
        window.buckets.append({
            "kind": "external",
            "user": owner,
            "project": None,
            "job_name": None,
            "attempt_id": None,
            "host_id": None,
            "weight": max(1e-6, (t1 - t0) / 3600.0),
            "rate_est": None,
        })


def _refresh_settled_attempts_in_tx(
    conn: sqlite3.Connection,
    buckets: list[dict[str, Any]],
    allocated: list[float],
    t0: float,
    t1: float,
    *, cache: dict[str, dict[str, Any]], previous_aids: Sequence[str] = (),
) -> None:
    # 余额差分实际落账后，按单次 GROUP BY 批量刷新关联 attempt 的对账进度（仅账本覆盖过 end_ts 才清暂估，未覆盖尾段保留 provisional_cu）
    settled_aids = sorted(set(previous_aids) | {
        str(b["attempt_id"]) for b, cu_val in zip(buckets, allocated) if cu_val > 0 and b.get("attempt_id")})
    if not settled_aids:
        return
    rate_by_aid = {
        str(b["attempt_id"]): float(b["rate_est"])
        for b, cu_val in zip(buckets, allocated)
        if cu_val > 0 and b.get("attempt_id") and isinstance(b.get("rate_est"), (int, float)) and float(b["rate_est"]) > 0
    }
    ph = ",".join("?" for _ in settled_aids)
    led_totals = {
        str(r[0]): (round(float(r[1] or 0.0), 4), float(r[2]) if r[2] is not None else None)
        for r in conn.execute(
            f"SELECT attempt_id, COALESCE(SUM(cu), 0.0), MAX(t1) FROM colab_cu_ledger WHERE attempt_id IN ({ph}) GROUP BY attempt_id",
            settled_aids,
        ).fetchall()
        if r[0] is not None
    }
    att_rows_s = conn.execute(
        f"SELECT attempt_id, status, start_ts, end_ts, meta_json FROM colab_attempts WHERE attempt_id IN ({ph})",
        settled_aids,
    ).fetchall()
    # 旧窗口重放会改写同池其他实例的分摊，尾段仍从最新余额水位开始。
    through = t1
    shared_ends = [r[3] for r in att_rows_s if r[3] is not None and _attempt_meta(cache, r[0], r[4]).get("shared")]
    tails = {}
    if shared_ends:
        pid = conn.execute("SELECT pool_id FROM colab_attempts WHERE attempt_id=?", (settled_aids[0],)).fetchone()[0]
        through = max(t1, _shared_balance_through(conn, pid) or t1)
        if max(shared_ends) > through:
            tails = _shared_seconds(conn, pid, through, max(shared_ends), cache=cache)
    for aid_s, a_st, st0, st1, am_raw in att_rows_s:
        aid_k = str(aid_s)
        tot_cu, led_max_t1 = led_totals.get(aid_k, (0.0, None))
        am = _attempt_meta(cache, aid_s, am_raw)
        am["reconciled_cu"] = tot_cu
        if am.get("shared") and st1 is not None:
            led_max_t1 = max(through, led_max_t1 or through)
        am["reconciled_at"] = round(through if am.get("shared") else t1, 3)
        if st1 is not None and str(a_st) in ("done", "failed", "killed", "unknown"):
            s0 = float(st0 if st0 is not None else t0)
            s1 = max(s0, float(st1))
            if led_max_t1 is not None and led_max_t1 >= s1 - 1e-3:
                am["cu_estimated"] = False
                am["provisional_cu"] = 0.0
            else:
                am["cu_estimated"] = True
                r_v = am.get("cu_rate") or am.get("rate_delta") or rate_by_aid.get(aid_k)
                if aid_k in tails and r_v and s1 > max(s0, through):
                    r_v *= tails[aid_k] / (s1 - max(s0, through))
                am["provisional_cu"] = _estimate_uncovered_tail_cu(
                    s0, s1, tot_cu, led_max_t1, rate=r_v, prev_provisional=float(am.get("provisional_cu") or 0.0),
                )
        else:
            am["cu_estimated"] = True
        res_v = float(am.get("reserved_cu") or 0.0)
        if res_v > 0.0:
            am["cu_diff"] = round(tot_cu - res_v, 4)
        conn.execute("UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?", (_json_dumps(am), aid_k))


def _settle_cu_delta_in_tx(
    conn: sqlite3.Connection,
    pool_id: str,
    owner: str,
    *,
    t0: float,
    t1: float,
    delta_cu: float,
    active_count: int | None,
    active_recs: Sequence[Mapping[str, Any]],
    previous_aids: Sequence[str] = (),
    cache=None,
) -> list[dict[str, Any]]:
    """按余额差分与区间实测权重将 delta_cu 以万分之一 CU 整数守恒拆账至 colab_cu_ledger（不写 usage 表）。"""
    if round(delta_cu * CU_UNIT_SCALE) <= 0 or t1 <= t0:
        return []
    window = _CuWindow(meta={} if cache is None else cache)
    # 1. 收集区间内池内任务尝试（pool_job）：速率、占用区间与已认领集合统一按 (host_id, instance_id) 区分
    _add_job_weights(conn, pool_id, owner, t0, t1, active_recs, window)

    # 2. 收集区间内池租约空转部分（pool_idle）：按 (host_id, instance_id) 扣除同实例 pool_job 并集时长，并归属各自租约提交者
    _add_idle_weights(conn, pool_id, owner, t0, t1, window)

    # 3. 收集区间内池主手动实例或租约释放后仍在线的受管池实例残余时段（按 (host_id, instance_id) 去重，池实例冷却尾段归最后占用者）
    _add_remaining_instance_weights(conn, pool_id, owner, active_recs, t0, t1, window)

    # 4. 外部手工会话残差（external，只读保护）：仅比对 t1 时刻在线受控实例数，避免区间内先后运行多机掩盖外部会话
    _add_external_weights(owner, active_count, window, t0, t1)
    buckets = window.buckets
    # 5. 万分之一 CU 整数单位 + 最大余数法严守恒分配
    allocated = _allocate_cu_units(delta_cu, [b["weight"] for b in buckets])

    # 每窗只在第一条分录存一次重算输入。保留计费字段，不复制原始实例记录。
    fields = ("host_id", "instance_id", "cu_rate", "started_at", "created_at", "ended_at", "down_at",
              "state", "billing_kind", "colab_pool", "project")
    sample = dict(owner=owner, active_count=active_count,
                  active_recs=[{k: r[k] for k in fields if k in r} for r in active_recs])
    inserted: list[dict[str, Any]] = []
    for b, cu_val in zip(buckets, allocated):
        if cu_val <= 0:
            continue
        conn.execute(
            "INSERT INTO colab_cu_ledger(pool_id, t0, t1, kind, user, project, job_name, attempt_id, "
            "host_id, cu, weight, rate_est, estimated, meta_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)",
            (
                pool_id, round(t0, 3), round(t1, 3), b["kind"], b["user"],
                b["project"], b["job_name"], b["attempt_id"], b["host_id"],
                cu_val, round(b["weight"], 6), b["rate_est"], _json_dumps(dict(note=CU_LEDGER_NOTE, sample=sample) if not inserted else dict(note=CU_LEDGER_NOTE)),
            ),
        )
        inserted.append({**b, "cu": cu_val, "t0": round(t0, 3), "t1": round(t1, 3), "estimated": True})
    _refresh_settled_attempts_in_tx(conn, buckets, allocated, t0, t1, previous_aids=previous_aids, cache=window.meta)
    return inserted


def _replay_windows(conn, pid, cutoff, previous):
    """只重分受影响的原余额窗口。总额按整数取回，不再次扣余额或推进 FIFO。"""
    windows = conn.execute(
        "SELECT t0,t1,SUM(CAST(ROUND(cu*?) AS INTEGER)),MIN(id) FROM colab_cu_ledger "
        "WHERE pool_id=? AND t1>? AND (? IS NULL OR t0<?) GROUP BY t0,t1 ORDER BY t1",
        (CU_UNIT_SCALE, pid, cutoff, previous, previous)).fetchall()
    for lo, hi, units, first in windows:
        raw = conn.execute("SELECT meta_json FROM colab_cu_ledger WHERE id=?", (first,)).fetchone()[0]
        sample = _json_loads_dict(raw).get("sample")
        if not sample:
            # 旧账没有原始在线采样，不能拿当前机器列表追溯。旧窗口全部早于活动尝试后可删。
            continue
        key = (pid, lo, hi)
        where = " WHERE pool_id=? AND t0=? AND t1=?"
        # 原分录中变为零分摊的尝试也须重算累计金额。
        previous_aids = [r[0] for r in conn.execute("SELECT attempt_id FROM colab_cu_ledger"+where, key) if r[0]]
        conn.execute("DELETE FROM colab_cu_ledger"+where, key)
        DB.colab_bump_gen(conn, pool_id=pid, kind="balance")
        _settle_cu_delta_in_tx(conn, pid, t0=lo, t1=hi, delta_cu=units/CU_UNIT_SCALE,
                               previous_aids=previous_aids, **sample)


def record_compute_end(conn, aid, now, *, end_ts=None, unexecuted=False, correction=False):
    """唯一计算截止。校准时刻必须落在预约和接收之间，后续清理和重复回执只能维持或缩短区间。"""
    row = conn.execute("SELECT pool_id,start_ts,end_ts FROM colab_attempts WHERE attempt_id=?", (aid,)).fetchone()
    if not row:
        return now
    pid, start, previous = row
    valid = type(end_ts) in (int, float) and start <= end_ts <= now
    if correction and (not valid or previous is None or previous <= end_ts):
        return None
    cutoff = start if unexecuted else (end_ts if valid else max(now, start))
    if previous is not None and (previous <= cutoff or not (valid or unexecuted)):
        return previous
    conn.execute("UPDATE colab_attempts SET end_ts=? WHERE attempt_id=?", (cutoff, aid))
    if correction:
        conn.execute("UPDATE colab_jobs SET end_ts=? WHERE current_attempt_id=? AND end_ts IS NOT NULL", (cutoff, aid))
    _replay_windows(conn, pid, cutoff, previous)
    # 即使没有一笔余额分录，缩短区间也会改变同机已结案邻槽的未采样权重。
    neighbors = conn.execute(
        "SELECT b.attempt_id FROM colab_attempts a JOIN colab_attempts b ON b.pool_id=a.pool_id "
        "AND b.host_id=a.host_id AND b.instance_id IS a.instance_id WHERE a.attempt_id=? "
        "AND b.attempt_id<>a.attempt_id AND b.end_ts>? AND (? IS NULL OR b.start_ts<?) "
        "AND b.status NOT IN ('running','stopping')", (aid, cutoff, previous, previous)).fetchall()
    for (other,) in neighbors:
        _reconcile_attempt_cu_in_tx(conn, other, now=now)
    return cutoff


def _merge_provider_metrics(
    now: float,
    cur_ps: dict[str, Any],
    req_t: float,
    explicit_updated: bool,
    src: Mapping[str, Any],
    is_older_sample: bool,
    merged: dict[str, Any],
    members: list[str],
    owner: str,
) -> bool:
    # 合并非余额字段（按独立 metrics_updated 拒绝乱序旧 rate/active 样本；余额与 Drive 互不覆盖）
    cur_m_t = cur_ps.get("metrics_updated")
    is_older_metrics = isinstance(cur_m_t, (int, float)) and req_t < float(cur_m_t)
    allow_clock_reset_metrics = bool(not explicit_updated and now < float(cur_m_t or 0.0) and ("balance" in src))
    skip_stale_metrics = bool((explicit_updated and (is_older_sample or is_older_metrics)) or (is_older_metrics and not allow_clock_reset_metrics))
    for k, v in src.items():
        if k in (*POOL_CU_LIMITS, "grab", "member_weights", "balance", "balance_hwm", "balance_updated", "updated", "metrics_updated"):
            continue
        if skip_stale_metrics and k in ("rate", "active", "active_at"):
            continue
        if k == "subscription":
            from .. import ephemeral as EP
            old = cur_ps.get(k)
            raw = {**old, **v} if isinstance(old, dict) and isinstance(v, dict) else v
            try:
                merged[k] = EP._norm_subscription(raw, compact=True)
            except EP.EphemeralError as exc:
                raise ColabPoolError(exc.code, exc.msg) from exc
        elif k == "drive_summary":
            if v is not None:
                merged["drive_summary"] = normalize_drive_summary(v, members, at=now, owner=owner)
            else:
                merged["drive_summary"] = None
        elif k == "drive":
            if isinstance(v, Mapping):
                dv = dict(v)
                if dv.get("pool_summary") is not None:
                    norm_ds = normalize_drive_summary(dv["pool_summary"], members, at=now, owner=owner)
                    dv["pool_summary"] = norm_ds
                    merged["drive_summary"] = norm_ds
                merged["drive"] = dv
            else:
                merged["drive"] = v
        else:
            merged[k] = v
    return skip_stale_metrics


def _pstate_balance_hwm_t(pstate: Mapping[str, Any]) -> float | None:
    """读取 provider_state 当前权威余额高水位采样时刻（单调水位唯一口径）。"""
    cur_hwm_bal = pstate.get("balance_hwm", pstate.get("balance"))
    cur_hwm_t = pstate.get("balance_updated")
    if cur_hwm_t is None and cur_hwm_bal is not None and isinstance(pstate.get("updated"), (int, float)):
        cur_hwm_t = float(pstate["updated"])
    if isinstance(cur_hwm_t, (int, float)) and not isinstance(cur_hwm_t, bool) and math.isfinite(float(cur_hwm_t)):
        return float(cur_hwm_t)
    return None


def save_provider_state(
    owner: str,
    pstate: dict[str, Any],
    *,
    patch: Mapping[str, Any] | None = None,
    explicit_updated: bool = False,
    prev_balance: float | None = None,
    prev_updated: float | None = None,
    prev_rate: float | None = None,
    active_recs: Sequence[Mapping[str, Any]] = (),
    fifo_fn: Callable[[dict[str, Any], float | None, float, float | None, float | None, float], None] | None = None,
    t: float | None = None,
) -> dict[str, Any]:
    """在 SQLite 写事务内读取最新 provider_state，按字段增量合并并按单调高水位余额基准触发 FIFO 与整数守恒拆账（P1-10/P2-06）。"""
    ensure_migrated()
    now = util.now() if t is None else float(t)
    canon_owner = _canonical_user(owner)
    grant_tol = _cu_grant_tol()

    with DB.colab_write_tx("保存 Colab 池账本与状态") as conn:
        pid = _ensure_pool_row_in_tx(conn, canon_owner, t=now)
        m_rows = conn.execute("SELECT user FROM colab_pool_members WHERE pool_id = ?", (pid,)).fetchall()
        members = [str(r[0]) for r in m_rows] or [canon_owner]
        row = _provider_row(conn, pid)
        cur_ps = _json_loads_dict(row[0] if row else "{}")

        # 事务内读取权威高水位余额采样基准（绝不回退，杜绝乱序样本导致 CU 重复入账）
        cur_hwm_bal = cur_ps.get("balance_hwm", cur_ps.get("balance"))
        cur_hwm_t = _pstate_balance_hwm_t(cur_ps)
        cur_rate = cur_ps.get("rate")

        merged: dict[str, Any] = dict(cur_ps)
        src = patch if patch is not None else pstate
        has_balance_key = ("balance" in src)
        req_ts = src.get("updated")
        req_t = float(req_ts) if isinstance(req_ts, (int, float)) else now

        is_older_sample = isinstance(cur_hwm_t, (int, float)) and req_t < float(cur_hwm_t)
        is_same_sample = isinstance(cur_hwm_t, (int, float)) and req_t == float(cur_hwm_t)

        # 判断余额样本是否推进高水位结算基准；显式传 {"balance": None} 保留清空展示态语义（不动 balance_hwm 且不生成虚假账本）
        balance_settled = False
        delta_cu = 0.0
        settle_t0: float | None = None
        if has_balance_key and src["balance"] is None:
            if not (explicit_updated and is_older_sample):
                merged["balance"] = None
        elif has_balance_key and src["balance"] is not None:
            new_bal_f = float(src["balance"])
            if not is_older_sample and not is_same_sample:
                balance_settled = True
                if isinstance(cur_hwm_bal, (int, float)) and isinstance(cur_hwm_t, (int, float)) and req_t > float(cur_hwm_t):
                    settle_t0 = float(cur_hwm_t)
                    if new_bal_f < float(cur_hwm_bal):
                        delta_cu = float(cur_hwm_bal) - new_bal_f
                    elif new_bal_f > float(cur_hwm_bal) + grant_tol:
                        req_rate = src.get("rate") if isinstance(src.get("rate"), (int, float)) else cur_rate
                        eff_r = min(float(req_rate or 0.0), float(cur_rate or 0.0))
                        delta_cu = eff_r * (req_t - float(cur_hwm_t)) / 3600.0
                merged["balance"] = new_bal_f
                merged["balance_hwm"] = new_bal_f
                merged["balance_updated"] = req_t
            elif is_older_sample and not explicit_updated and now < float(cur_hwm_t or 0.0):
                # 仅当调用方未传显式 updated 且直接以更早墙钟 t 重置展示态时同步展示值，但高水位基准仍不回退
                merged["balance"] = new_bal_f

        skip_stale_metrics = _merge_provider_metrics(now, cur_ps, req_t, explicit_updated, src, is_older_sample, merged, members, canon_owner)

        # 仅在有效推进高水位的余额变化时同步推进 FIFO 账本（与按人拆账共享同一有效余额样本）
        from .. import ephemeral as EP
        reset = balance_settled and settle_t0 is not None and EP.apply_monthly_reset(merged, cur_hwm_bal, cur_rate, settle_t0, req_t)
        if reset:
            delta_cu = 0.0
        elif balance_settled and fifo_fn is not None:
            fifo_fn(
                merged,
                float(cur_hwm_bal) if isinstance(cur_hwm_bal, (int, float)) else None,
                float(cast(float, merged["balance"])),
                float(cur_hwm_t) if isinstance(cur_hwm_t, (int, float)) else None,
                float(cur_rate) if isinstance(cur_rate, (int, float)) else None,
                req_t,
            )

        if ("active" in src or "rate" in src) and not skip_stale_metrics:
            cur_m_upd = merged.get("metrics_updated")
            if not isinstance(cur_m_upd, (int, float)) or req_t >= float(cur_m_upd):
                merged["metrics_updated"] = req_t

        cur_u = merged.get("updated")
        if not skip_stale_metrics:
            if is_older_sample and not explicit_updated and now < float(cur_hwm_t or 0.0):
                merged["updated"] = req_t
            elif balance_settled or ("active" in src) or ("rate" in src) or (cur_u is None):
                if not isinstance(cur_u, (int, float)) or req_t > float(cur_u):
                    merged["updated"] = req_t

        pending_spans = [
            dict(x) for x in (merged.get("pending_inst_spans") or ())
            if isinstance(x, Mapping) and x.get("host_id")
        ]
        # 余额推进高水位结算后自动裁剪已完全 <= req_t 的待结算实例区间（零 Schema 变更）
        if balance_settled:
            kept_spans = [
                sp for sp in pending_spans
                if not isinstance(sp.get("ended_at"), (int, float)) or float(sp["ended_at"]) > req_t
            ]
            if kept_spans:
                merged["pending_inst_spans"] = kept_spans[-200:]
            else:
                merged.pop("pending_inst_spans", None)

        synced_ps, _ = _sync_pstate_drive_views(merged, members)
        if synced_ps == cur_ps and not balance_settled:
            return synced_ps
        _write_provider_state_in_tx(conn, pid, synced_ps, updated_at=now)

        cache: dict[str, dict[str, Any]] = {}
        if balance_settled and settle_t0 is not None and delta_cu > 0:
            new_act = synced_ps.get("active")
            combined_recs: list[Mapping[str, Any]] = list(active_recs)
            if pending_spans:
                combined_recs.extend(pending_spans)
            _settle_cu_delta_in_tx(
                conn, pid, canon_owner,
                t0=settle_t0, t1=req_t,
                delta_cu=delta_cu,
                active_count=int(new_act) if isinstance(new_act, int) else None,
                active_recs=combined_recs, cache=cache,
            )
        if balance_settled:
            _refresh_provisional_in_tx(conn, pid, req_t, cache=cache)
        DB.colab_bump_gen(conn, pool_id=pid, kind="balance")
    if reset:
        log_events([{"kind": "pool", "host": pid, "msg": "Colab 余额按月重置，本次差额未计入消费"}], req_t)
    return synced_ps


def record_ended_instance(
    owner: str,
    span: Mapping[str, Any] | None,
    *,
    last_ended_at: float | None = None,
    create_if_missing: bool = False,
    t: float | None = None,
) -> None:
    """持久化已结束/将清理/被替换的临时实例计费区间与 last_ended_at（备机静默跳过、零 Schema 变更，R3 P2-2）。"""
    if not LS.primary():
        return
    if not isinstance(owner, str) or not USER_ID_RE.fullmatch(owner):
        return
    ensure_migrated()
    now = util.now() if t is None else float(t)
    canon_owner = _canonical_user(owner)
    pid = colab_pool_id(canon_owner)

    with DB.colab_write_tx("记录已结束临时实例待结算计费区间") as conn:
        row = _provider_row(conn, pid)
        if row is None:
            if not create_if_missing:
                return
            _ensure_pool_row_in_tx(conn, canon_owner, t=now)
            row = _provider_row(conn, pid)
        cur_ps = _json_loads_dict(row[0] if row else "{}")
        changed = False

        if isinstance(last_ended_at, (int, float)) and not isinstance(last_ended_at, bool):
            et = round(float(last_ended_at), 3)
            prev_end = cur_ps.get("last_ended_at")
            if not isinstance(prev_end, (int, float)) or et > float(prev_end):
                cur_ps["last_ended_at"] = et
                changed = True

        if isinstance(span, Mapping):
            hid = str(span.get("host_id") or "")
            iid = str(span.get("instance_id") or "")
            s0 = span.get("started_at")
            e1 = span.get("ended_at")
            if (
                hid
                and isinstance(s0, (int, float)) and not isinstance(s0, bool)
                and isinstance(e1, (int, float)) and not isinstance(e1, bool)
            ):
                s0_f = round(float(s0), 3)
                e1_f = round(float(e1), 3)
                cur_hwm_t = cur_ps.get("balance_updated")
                if e1_f > s0_f and (not isinstance(cur_hwm_t, (int, float)) or e1_f > float(cur_hwm_t)):
                    cr = span.get("cu_rate")
                    cu_r = round(float(cr), 4) if isinstance(cr, (int, float)) and not isinstance(cr, bool) and cr > 0 else None
                    entry: dict[str, Any] = {
                        "host_id": hid,
                        "instance_id": iid,
                        "project": str(span.get("project") or "") or None,
                        "colab_pool": str(span.get("colab_pool") or "") or None,
                        "billing_kind": str(span.get("billing_kind") or "") or None,
                        "started_at": s0_f,
                        "ended_at": e1_f,
                        "cu_rate": cu_r,
                        "state": "down",
                    }
                    raw_list = [dict(x) for x in (cur_ps.get("pending_inst_spans") or ()) if isinstance(x, Mapping) and x.get("host_id")]
                    # 裁剪已完全落在最新余额高水位之前的旧区间
                    if isinstance(cur_hwm_t, (int, float)):
                        raw_list = [
                            x for x in raw_list
                            if not isinstance(x.get("ended_at"), (int, float)) or float(x["ended_at"]) > float(cur_hwm_t)
                        ]
                    merged_hit = False
                    for idx, ex in enumerate(raw_list):
                        if str(ex.get("host_id") or "") == hid and str(ex.get("instance_id") or "") == iid:
                            ex_s0 = float(ex.get("started_at") or s0_f)
                            ex_e1 = float(ex.get("ended_at") or e1_f)
                            ex["started_at"] = round(min(ex_s0, s0_f), 3)
                            ex["ended_at"] = round(max(ex_e1, e1_f), 3)
                            if cu_r is not None:
                                ex["cu_rate"] = cu_r
                            if entry["colab_pool"]:
                                ex["colab_pool"] = entry["colab_pool"]
                            if entry["billing_kind"]:
                                ex["billing_kind"] = entry["billing_kind"]
                            raw_list[idx] = ex
                            merged_hit = True
                            break
                    if not merged_hit:
                        raw_list.append(entry)
                    cur_ps["pending_inst_spans"] = raw_list[-200:]
                    changed = True

        if changed:
            _write_provider_state_in_tx(conn, pid, cur_ps, updated_at=now)
            DB.colab_bump_gen(conn, pool_id=pid, kind="balance")


def _positive_finite_float(val: object) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0:
        return float(val)
    return None


def _canon_accel_key(accel: object) -> str | None:
    from .. import ephemeral as EP
    s = EP.cu_spec_key(str(accel or "").strip())
    return _ACCEL_CANON.get(s.lower(), s.upper()) if s else None


def _obs_rates_from_ep_map(ep_by_hid: Mapping[str, Mapping[str, Any]] | None) -> dict[str, float]:
    """从在线临时实例映射提取按规范化加速器分桶的实测 CU/h 单价。"""
    from .. import ephemeral as EP
    obs: dict[str, float] = {}
    if not ep_by_hid:
        return obs
    for erec in ep_by_hid.values():
        if not isinstance(erec, Mapping):
            continue
        st = erec.get("state")
        if st is not None and str(st) != "online":
            continue
        ck = _canon_accel_key(EP.rec_accel(erec))
        rt = _positive_finite_float(erec.get("cu_rate"))
        if ck and rt is not None:
            obs[ck] = rt
    return obs


def _live_budget_rates(now: float, records: tuple[dict, ...] | None = None) -> tuple[dict[str, dict[str, Any]], dict[str, float]]:
    """读取当前在线未超时临时 Agent 的完整记录与按规格汇总的实测 CU/h 单价（budgets 与 views 唯一实现）。"""
    from .. import ephemeral as EP

    ep_by_hid: dict[str, dict[str, Any]] = {}
    try:
        if records is None:
            records = EP._load_all_cached()
        for rec in EP._active_agent_records(records, now):
            hid = str(rec["host_id"]).strip()
            if hid:
                ep_by_hid[hid] = rec
    except Exception:  # noqa: BLE001
        pass
    return ep_by_hid, _obs_rates_from_ep_map(ep_by_hid)


def _pool_observed_cu_rates_in_conn(
    conn: sqlite3.Connection | None,
    pid: str,
    obs_rates_by_accel: Mapping[str, float] | None = None,
) -> dict[str, float]:
    """汇总池内各规格的有效实测 CU/h 单价（在线同规格实测优先，缺失时回退池账本最近 20 条实测 rate_est）。"""
    pool_obs: dict[str, float] = {}
    if obs_rates_by_accel:
        for k, v in obs_rates_by_accel.items():
            ck = _canon_accel_key(k)
            rv = _positive_finite_float(v)
            if ck and rv is not None:
                pool_obs[ck] = rv
    if conn is None:
        return pool_obs
    for l_acc_r in conn.execute(
        "SELECT a.meta_json, l.rate_est FROM colab_cu_ledger l "
        "JOIN colab_attempts a ON l.attempt_id = a.attempt_id "
        "WHERE l.pool_id = ? AND l.rate_est IS NOT NULL AND l.rate_est > 0 ORDER BY l.t1 DESC LIMIT 20",
        (pid,),
    ).fetchall():
        lm = _json_loads_dict(l_acc_r[0])
        ck = _canon_accel_key(lm.get("accel"))
        rv = _positive_finite_float(l_acc_r[1])
        if ck and rv is not None:
            pool_obs.setdefault(ck, rv)
    return pool_obs


def _resolve_running_cu_rate(
    *,
    att_meta: Mapping[str, Any] | None = None,
    ep_rec: Mapping[str, Any] | None = None,
    instance_id: object = None,
    card_accel: object = None,
    pool_obs_rates: Mapping[str, float] | None = None,
    spec_rates: dict[str, float] | None = None,
) -> tuple[float | None, str]:
    """解析运行期/热卡唯一有效单价 CU/h（budgets 止损与 views 主卡共用）：
    优先级：实例实时实测 -> attempt 已确认 live 单价 -> 池同规格实测（在线/账本）-> 可选的同规格用量观测 -> attempt 初始估价/rate_delta。"""
    from .. import ephemeral as EP
    am = att_meta if isinstance(att_meta, Mapping) else {}
    ep_r = ep_rec if isinstance(ep_rec, Mapping) else {}
    iid_s = str(instance_id or "").strip()
    ep_online = ep_r.get("state") is None or str(ep_r.get("state")) == "online"
    ep_match = ep_online and (not iid_s or not ep_r.get("instance_id") or str(ep_r.get("instance_id")) == iid_s)
    eff_acc = str(am.get("accel") or (EP.rec_accel(ep_r) if ep_match else None) or card_accel or "").strip() or None
    eff_acc_k = _canon_accel_key(eff_acc)
    live_ok = _positive_finite_float(ep_r.get("cu_rate")) if ep_match else None
    stored_live = _positive_finite_float(am.get("cu_rate")) if am.get("cu_rate_source") == "live" else None
    obs_rt = _positive_finite_float(pool_obs_rates.get(eff_acc_k)) if (pool_obs_rates and eff_acc_k) else None
    if not (live_ok or stored_live or obs_rt) and spec_rates and eff_acc_k:
        hd = {"accel": eff_acc_k, "mem": ep_r.get("mem") if ep_match else None}
        obs_rt, _ = EP.effective_cu_rate(hd, spec_rates=spec_rates)
        if obs_rt is not None:
            return obs_rt, "spec_observed"
    meta_rt = _positive_finite_float(am.get("cu_rate"))
    meta_delta = _positive_finite_float(am.get("rate_delta"))
    return _resolve_effective_cu_rate(
        eff_acc,
        cu_rate=live_ok or stored_live or obs_rt or meta_rt or meta_delta,
        rate_delta=obs_rt,
    )


def _eval_running_cu_budget(
    *,
    att_meta: Mapping[str, Any] | None = None,
    att_hints: Mapping[str, Any] | None = None,
    fallback_meta: Mapping[str, Any] | None = None,
    ep_rec: Mapping[str, Any] | None = None,
    instance_id: object = None,
    card_accel: object = None,
    pool_obs_rates: Mapping[str, float] | None = None,
    start_ts: object = None,
    now: float,
    ledger_cu: float = 0.0,
    charged_s: float | None = None,
    default_timeout_min: int | float | None = None,
    default_max_cu: float | None = None,
) -> dict[str, Any]:
    """统一计算运行中尝试的有效单价、超时/CU 上限、已运行时长与估算已用 CU（budgets.py 与 views.py 唯一实现）。"""
    am = att_meta if isinstance(att_meta, Mapping) else {}
    fb = fallback_meta if isinstance(fallback_meta, Mapping) else {}
    cu_r, cu_src = _resolve_running_cu_rate(
        att_meta=am,
        ep_rec=ep_rec,
        instance_id=instance_id,
        card_accel=card_accel,
        pool_obs_rates=pool_obs_rates,
    )
    if charged_s is not None and cu_r and isinstance(start_ts, (int, float)) and now > start_ts:
        cu_r *= charged_s / (now - start_ts)
    eff_tm, eff_cu = _effective_job_limits(
        att_hints, default_timeout_min=default_timeout_min, default_max_cu=default_max_cu,
    )
    timeout_min = _positive_finite_float(am.get("timeout_min")) or _positive_finite_float(fb.get("timeout_min")) or eff_tm
    max_cu = _positive_finite_float(am.get("max_cu")) or _positive_finite_float(fb.get("max_cu")) or eff_cu
    st0 = _positive_finite_float(start_ts)
    elapsed_s: float | None = max(0.0, float(now) - st0) if st0 is not None else None
    led_cu = max(0.0, float(ledger_cu or 0.0))
    est_cu: float | None = None
    if elapsed_s is not None:
        if cu_r is not None and cu_r > 0:
            est_cu = max(led_cu, (elapsed_s / 3600.0) * cu_r)
        elif led_cu > 0:
            est_cu = led_cu
    elif led_cu > 0:
        est_cu = led_cu
    if am.get("budget_stopped"):
        frozen_est = _positive_finite_float(am.get("budget_est_cu"))
        if frozen_est is not None:
            est_cu = max(est_cu, frozen_est) if est_cu is not None else frozen_est
    return {
        "cu_rate": cu_r,
        "cu_rate_source": cu_src,
        "timeout_min": timeout_min,
        "max_cu": max_cu,
        "elapsed_s": elapsed_s,
        "est_cu": est_cu,
    }


def _resolve_effective_cu_rate(
    accel: object,
    *,
    cu_rate: object = None,
    rate_delta: object = None,
    spec_rates: dict[str, float] | None = None,
) -> tuple[float | None, str]:
    """统一复用 ephemeral.effective_cu_rate 解析有效 CU/hr 速率与来源（唯一实现，P1-H / P2-04；无观测速率绝不伪造）。"""
    from .. import ephemeral as EP
    hd: dict[str, Any] = {}
    if accel:
        hd["accel"] = str(accel)
    if isinstance(cu_rate, (int, float)) and not isinstance(cu_rate, bool) and math.isfinite(float(cu_rate)) and float(cu_rate) > 0:
        hd["cu_rate"] = float(cu_rate)
        r, _ = EP.effective_cu_rate(hd, spec_rates=spec_rates)
        return r, "reported"
    eff_specs = dict(spec_rates or {})
    if isinstance(rate_delta, (int, float)) and not isinstance(rate_delta, bool) and math.isfinite(float(rate_delta)) and float(rate_delta) > 0:
        if accel:
            eff_specs.setdefault(str(accel), float(rate_delta))
            eff_specs.setdefault(_canon_accel_key(accel) or str(accel), float(rate_delta))
        else:
            return float(rate_delta), "spec_observed"
    r, _ = EP.effective_cu_rate(hd, spec_rates=eff_specs or None)
    if r is None and isinstance(rate_delta, (int, float)) and not isinstance(rate_delta, bool) and math.isfinite(float(rate_delta)) and float(rate_delta) > 0:
        return float(rate_delta), "spec_observed"
    return (r, "spec_observed") if r is not None else (None, "unknown")


def _pool_defaults_in_conn(conn: sqlite3.Connection, pid: str) -> tuple[int, float | None, int]:
    """读取池级默认超时（分钟）、默认单任务 CU 上限与空闲释放秒数（P2-04）。"""
    row = conn.execute(
        "SELECT default_timeout_min, default_max_cu, idle_release_s FROM colab_pools WHERE pool_id = ?",
        (pid,),
    ).fetchone()
    if row is None:
        return DEFAULT_TIMEOUT_MIN, None, DEFAULT_IDLE_RELEASE_S
    def_tm = int(row[0]) if row[0] is not None and int(row[0]) > 0 else DEFAULT_TIMEOUT_MIN
    def_cu = float(row[1]) if isinstance(row[1], (int, float)) and float(row[1]) > 0 else None
    idle_s = int(row[2]) if row[2] is not None else DEFAULT_IDLE_RELEASE_S
    return def_tm, def_cu, idle_s


def _effective_job_limits(
    hints: Mapping[str, Any] | None,
    *,
    default_timeout_min: int | float | None = None,
    default_max_cu: float | None = None,
) -> tuple[float | None, float | None]:
    """合并任务行尾提示与池默认配置（任务显式提示优先，缺失时继承池默认值，P2-04）。"""
    h = hints if isinstance(hints, Mapping) else {}
    raw_tm = h.get("timeout_min")
    if isinstance(raw_tm, (int, float)) and not isinstance(raw_tm, bool) and math.isfinite(float(raw_tm)) and float(raw_tm) > 0:
        tm_v: float | None = float(raw_tm)
    elif isinstance(default_timeout_min, (int, float)) and not isinstance(default_timeout_min, bool) and float(default_timeout_min) > 0:
        tm_v = float(default_timeout_min)
    else:
        tm_v = None
    cu_v = _job_max_cu(h)
    if cu_v is None and isinstance(default_max_cu, (int, float)) and not isinstance(default_max_cu, bool) and math.isfinite(float(default_max_cu)) and float(default_max_cu) > 0:
        cu_v = float(default_max_cu)
    return tm_v, cu_v


def _pool_balance_cu_in_conn(conn: sqlite3.Connection, pid: str, *, ps: Mapping[str, Any] | None = None) -> float | None:
    if ps is None:
        row = _provider_row(conn, pid)
        ps = _json_loads_dict(row[0]) if row else {}
    bal = ps.get("balance")
    if isinstance(bal, (int, float)) and not isinstance(bal, bool) and math.isfinite(float(bal)) and float(bal) >= 0.0:
        return float(bal)
    return None


def physical_occupancy(conn, pid, now):
    """容量与预算共用占用集合。租约到期后，未结案尝试仍按同机最大额度占用。"""
    return conn.execute(
        "SELECT host_id,attempt_id,meta_json FROM colab_leases WHERE pool_id=? "
        "AND (state='releasing' OR (state='active' AND (expires_at IS NULL OR expires_at>?))) "
        "UNION ALL SELECT host_id,attempt_id,meta_json FROM colab_attempts "
        "WHERE pool_id=? AND status IN ('running','stopping')", (pid, now, pid))


@dataclass
class _QueueBudget:
    """本轮只有物理租约和在途申请变动，已拆账的成员用量和未对账历史不变。"""

    ps: Mapping[str, Any]
    balance: float | None
    usage: dict[str, float]
    reserved: float = 0.0
    provisional: float = 0.0
    held: dict[str, float] = field(default_factory=dict)
    replaceable: dict[int, float] = field(default_factory=dict)

    def total(self, grab, exclude_task_ids: set[str] | frozenset[str] = frozenset()):
        return round(_with_grab_reservations(sum(self.held.values()), grab, exclude_task_ids) + self.provisional, 6)

    def bound(self, grab, host, amount, *, append):
        if self.balance is not None:
            self.held[host] = max(self.held.get(host, 0.), amount) if append else amount
            self.reserved = self.total(grab)

    def allows(self, conn, pid, now, job, limit, *, replace, held=0., preview=False, explain=False):
        own = self.replaceable.get(job["job_id"], 0.) if replace else 0.
        reserved = max(0., self.reserved - own)
        used = job["member_cu_7d"]
        ok, _, why = _reserve_cu_check_in_conn(
            conn, pid, limit, now, ps=self.ps, submitted_by=job["submitted_by"], used_cu=used,
            balance_cu=self.balance, held_cu=held, reserved_cu=reserved)
        if not ok and (preview or explain):
            job["budget_block_reason"] = why
        if preview:
            job["available_cu"] = available_cu(self.ps, self.balance, reserved, used)
        return ok


def _reserved_cu_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    now: float,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_attempt_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
    budget: _QueueBudget | None = None,
) -> float:
    """汇总当前池内所有并发预留 CU（活跃/释放中租约 + 在途抢卡任务 new 预留，P1-08）。"""
    held: dict[str, float] = {}
    for host, aid, raw in physical_occupancy(conn, pid, now):
        if exclude_attempt_id and aid == exclude_attempt_id:
            continue
        value = _positive_finite_float(_json_loads_dict(raw).get("reserved_cu"))
        if value:
            key = str(host or aid)
            held[key] = max(held.get(key, 0.0), value)
    total = sum(held.values())
    eff_grab = grab
    bal_updated: float | None = None
    has_balance = False
    prow = _provider_row(conn, pid)
    if prow is not None:
        ps_d = _json_loads_dict(prow[0])
        if eff_grab is None:
            eff_grab = _norm_colab_grab(ps_d.get("grab"))
        has_balance = isinstance(ps_d.get("balance"), (int, float)) and not isinstance(ps_d.get("balance"), bool)
        # 仅以真实余额刷新时间戳 balance_updated 判定对账边界（绝不以仅更新 rate/active 的 updated 误清暂估占用）
        bu = ps_d.get("balance_updated")
        if isinstance(bu, (int, float)) and not isinstance(bu, bool):
            bal_updated = float(bu)
        elif has_balance:
            bal_updated = 0.0
    total = _with_grab_reservations(total, eff_grab, exclude_task_ids)
    # 余额滞后时，已结案但未对账的暂估用量也占预算。
    before = total
    if bal_updated is not None:
        for u_aid, u_mjson in conn.execute(
            "SELECT attempt_id, meta_json FROM colab_attempts "
            "WHERE pool_id = ? AND status IN ('done', 'failed', 'killed', 'unknown') AND end_ts IS NOT NULL AND end_ts > ?",
            (pid, bal_updated + 1e-3),
        ):
            if exclude_attempt_id and str(u_aid) == exclude_attempt_id:
                continue
            um = _json_loads_dict(u_mjson)
            if um.get("cu_estimated") is True:
                total += _positive_finite_float(um.get("provisional_cu")) or 0.0
    if budget is not None:
        budget.held = held
        budget.provisional = total - before
    return round(total, 6)


def _with_grab_reservations(total, eff_grab, exclude_task_ids):
    if isinstance(eff_grab, Mapping):
        for gt in eff_grab.get("tasks") or []:
            if not isinstance(gt, Mapping):
                continue
            if str(gt.get("status") or "") not in INFLIGHT_GRAB_STATES:
                continue
            if exclude_task_ids and str(gt.get("id") or "") in exclude_task_ids:
                continue
            att = _mapping_or_empty(gt.get("attempt"))
            if att.get("refused"):
                continue
            total += _positive_finite_float(att.get("reserved_cu")) or 0.0
    return total


def _job_max_cu(hints: Mapping[str, Any] | None) -> float | None:
    if not isinstance(hints, Mapping):
        return None
    raw = hints.get("max_cu")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(float(raw)) and float(raw) > 0.0:
        return float(raw)
    return None


def available_cu(ps, balance, reserved, used):
    """可供单个成员使用的预算。任一侧未知或不限时只看另一侧。"""
    remaining = []
    if balance is not None:
        remaining.append(balance - reserved - (ps.get("min_balance_cu") or 0))
    if ps.get("member_cu_limit"):
        remaining.append(ps["member_cu_limit"] - used)
    return max(0.0, min(remaining)) if remaining else None


def _reserve_cu_check_in_conn(
    conn: sqlite3.Connection,
    pid: str,
    max_cu: float | None,
    now: float,
    *,
    grab: Mapping[str, Any] | None = None,
    exclude_attempt_id: str | None = None,
    exclude_task_ids: set[str] | frozenset[str] = frozenset(),
    submitted_by: str = "",
    ps: Mapping[str, Any] | None = None,
    used_cu: float | None = None,
    balance_cu: Any = _UNSET_BAL,
    reserved_cu: float | None = None,
    lease_id: str | None = None,
    held_cu: float = 0.0,
    budget: _QueueBudget | None = None,
) -> tuple[bool, float, str]:
    """分配/绑定/抢卡前做并发 CU 余额预留防超订（支持候选筛选单次预取防 N+1 查询，#1171 / P1-08 / P2-02）。"""
    if budget is not None:
        ps, balance_cu = budget.ps, budget.balance
        used_cu = budget.usage.get(submitted_by.lower())
        # 本轮新尝试尚未入库，按终检时实际可撤销的申请扣回自占。
        reserved_cu = budget.total(grab, exclude_task_ids)
    if ps is None:
        prow = _provider_row(conn, pid)
        ps = _json_loads_dict(prow[0]) if prow else {}
    limit = ps.get("member_cu_limit")
    if limit and submitted_by:
        if used_cu is None:
            used_cu = _member_fairness(conn, pid, now, [submitted_by], ps)["member_cu_7d"][submitted_by]
        if used_cu >= limit:
            return False, 0.0, f"成员 CU 上限已达（近 7 天已用 {used_cu:g}，上限 {limit:g} CU）"
    floor = ps.get("min_balance_cu") or 0.0
    if not max_cu and not floor:
        return True, 0.0, ""
    need = round(float(max_cu or 0), 4)
    if lease_id:
        row = conn.execute("SELECT meta_json FROM colab_leases WHERE pool_id=? AND lease_id=? "
                           "AND state='active' AND (expires_at IS NULL OR expires_at>?)", (pid, lease_id, now)).fetchone()
        if not row:
            return False, 0.0, "原物理租约已失效"
        held_cu = float(_json_loads_dict(row[0]).get("reserved_cu") or 0.0)
    need = round(max(0.0, need - held_cu), 4)
    bal = _pool_balance_cu_in_conn(conn, pid, ps=ps) if balance_cu is _UNSET_BAL else balance_cu
    if bal is not None:
        reserved = (
            float(reserved_cu)
            if reserved_cu is not None
            else _reserved_cu_in_conn(conn, pid, now, grab=grab, exclude_attempt_id=exclude_attempt_id, exclude_task_ids=exclude_task_ids)
        )
        avail = max(0.0, float(bal) - reserved)
        if floor and round(bal - reserved - need, 6) < floor:
            return False, 0.0, (f"触及低余额保护线（余额 {bal:g}，已预留 {reserved:g}，"
                                f"新增预留 {need:g}，保护线 {floor:g} CU）")
        if avail + 1e-6 < need:
            return False, 0.0, f"Colab 池 {pid} 可用 CU 余额不足（可用 {avail:.2f} < 需预留 {need:.2f}，池余额 {float(bal):.2f}，已并发预留 {reserved:.2f}）"
    return True, need, ""


def _reconcile_attempt_cu_in_tx(
    conn: sqlite3.Connection,
    attempt_id: str,
    *,
    now: float,
    actual_cu: float | None = None,
) -> dict[str, Any]:
    """尝试结束时做 CU 对账（P1-09）：
    - 严禁将终态暂估值写入 colab_cu_ledger（避免与后续余额差分拆账重复累计，破坏万分之一 CU 整数守恒）；
    - 实测账本已覆盖则记为最终 reconciled_cu；尚无实测账本时仅把 provisional_cu 存于 attempt.meta_json，待余额差分同步自动覆盖。"""
    row = conn.execute(
        "SELECT pool_id, project, job_name, host_id, submitted_by, start_ts, end_ts, meta_json "
        "FROM colab_attempts WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    if row is None:
        return {}
    pid, proj, jname, hid, sub, st0, st1, mjson = row
    meta = _json_loads_dict(mjson)
    s0 = float(st0)
    s1 = max(s0, float(st1 if st1 is not None else now))
    led_row = conn.execute(
        "SELECT COALESCE(SUM(cu), 0.0), MAX(t1) FROM colab_cu_ledger WHERE attempt_id = ?",
        (attempt_id,),
    ).fetchone()
    ledger_cu = float(led_row[0] or 0.0) if led_row else 0.0
    ledger_t1 = float(led_row[1]) if (led_row and led_row[1] is not None) else None
    rate = meta.get("cu_rate") or meta.get("rate_delta")
    rate_f = float(rate) if isinstance(rate, (int, float)) and not isinstance(rate, bool) and float(rate) > 0 else None
    if meta.get("shared"):
        # 零分摊的采样不会产生该尝试的分录，真实余额水位仍是已覆盖边界。
        through = _shared_balance_through(conn, pid)
        if through is not None and through > s0:
            ledger_t1 = max(ledger_t1 or s0, through)
    if meta.get("shared") and rate_f and s1 > s0:
        tail_start = max(s0, ledger_t1 or s0)
        if s1 > tail_start:
            seconds = _shared_seconds(conn, pid, tail_start, s1)
            rate_f *= seconds.get(attempt_id, 0.0) / (s1 - tail_start)
    est_cu = round(((s1 - s0) / 3600.0) * rate_f, 4) if rate_f else 0.0
    if isinstance(actual_cu, (int, float)) and not isinstance(actual_cu, bool) and math.isfinite(float(actual_cu)) and float(actual_cu) >= 0:
        reconciled = round(float(actual_cu), 4)
        provisional_tail = 0.0
        estimated_flag = False
    elif s1 == s0 or (ledger_t1 is not None and ledger_t1 >= s1 - 1e-3):
        reconciled = round(ledger_cu, 4)
        provisional_tail = 0.0
        estimated_flag = False
    elif ledger_cu > 0.0 or ledger_t1 is not None:
        # P1-H / P2：复用唯一尾段暂估函数，确保「先部分到账再结束」与「先结束再部分到账」口径 100% 一致
        reconciled = round(ledger_cu, 4)
        provisional_tail = _estimate_uncovered_tail_cu(
            s0, s1, ledger_cu, ledger_t1, rate=rate_f, prev_provisional=float(meta.get("provisional_cu") or 0.0),
        )
        estimated_flag = True
    else:
        reconciled = est_cu
        provisional_tail = est_cu
        estimated_flag = True
    reserved = float(meta.get("reserved_cu") or 0.0)
    if reconciled > 0.0 or reserved > 0.0 or meta.get("max_cu") or "reconciled_cu" in meta:
        meta["provisional_cu"] = provisional_tail
        meta["reconciled_cu"] = reconciled
        meta["cu_estimated"] = estimated_flag
        meta["reconciled_at"] = round(now, 3)
        if reserved > 0.0:
            meta["cu_diff"] = round(reconciled - reserved, 4)
        conn.execute(
            "UPDATE colab_attempts SET meta_json = ? WHERE attempt_id = ?",
            (_json_dumps(meta), attempt_id),
        )
    return {"reconciled_cu": reconciled, "provisional_cu": provisional_tail, "cu_estimated": estimated_flag, "reserved_cu": reserved, "max_cu": meta.get("max_cu")}
