"""Colab 池排位与现卡顺延推演。只计算本轮结果，不改动租约或抢卡状态。"""
from __future__ import annotations

import bisect
import heapq
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..state import snapshot
from ..worker import pure as WP
from ..worker.common import WAIT_CAP_S
from .billing import _positive_finite_float
from .guard import supply_blocked
from .model import card_slots, effective_cap, DEFAULT_TIMEOUT_MIN, WARM_CARD_ACTIVE_STATES, _ACCEL_CANON, _json_loads_dict, _mapping_or_empty, _session_matches_targets, is_pool_owned_session


def _job_matches_card(job: Mapping[str, Any], card: Mapping[str, Any] | None) -> bool:
    """统一校验待跑任务与目标 Colab 卡的 CPU/GPU 类型、GPU 数量、型号与 high_mem 要求（#1171 / P1-M）。"""
    hints = _mapping_or_empty(job.get("hints"))
    if hints.get("gpu_conflict"):
        return False
    raw_ngpu = hints.get("ngpu", 1)
    ngpu = int(raw_ngpu) if isinstance(raw_ngpu, (int, float)) and not isinstance(raw_ngpu, bool) else 1
    # Colab 池单实例最多 1 张 GPU：ngpu > 1 的多卡任务绝不匹配任何单卡 Colab
    if ngpu > 1:
        return False
    want_gpu = hints.get("gpu")
    wg_low = want_gpu.strip().lower() if isinstance(want_gpu, str) and want_gpu.strip() else ""
    if wg_low in ("none", "cpu") and ngpu >= 1:
        return False
    if wg_low and wg_low not in ("none", "cpu") and ngpu == 0:
        return False
    if not isinstance(card, Mapping):
        return True
    card_acc = str(card.get("accel") or "CPU").strip()
    card_canon = _ACCEL_CANON.get(card_acc.lower(), card_acc.upper())
    is_cpu_card = (card_canon == "CPU")
    if wg_low:
        if wg_low in ("none", "cpu"):
            if not is_cpu_card:
                return False
        else:
            want_canon = _ACCEL_CANON.get(wg_low, str(want_gpu).strip().upper())
            if card_canon != want_canon:
                return False
    elif ngpu >= 1 and is_cpu_card:
        # 未写 gpu= 但任务需要 GPU（缺省 ngpu=1），绝不匹配纯 CPU 卡
        return False
    if hints.get("high_mem") is True and not bool(card.get("high_mem")):
        return False
    return True


@dataclass
class _Slot:
    card: Mapping[str, Any]
    available: float
    rough: bool = False


_Releases = list[tuple[float, bool]]


def _release_window(free: int, ends: _Releases, now: float) -> _Releases:
    """未知释放只扣名额。超配时跳过最先结束的超额占用。"""
    return [(now, False)] * max(0, free) + sorted(ends)[max(0, -free):]


def _reserve_window(window: _Releases, start: float, slot: _Slot) -> None:
    # 使用开跑前最晚释放的名额，保留更早的空位供其他清单并行。
    window.pop(bisect.bisect_right(window, (start, True)) - 1)
    bisect.insort(window, (slot.available, slot.rough))


@dataclass
class _Forecast:
    pool: _Releases = field(default_factory=list)
    slots: list[_Slot] = field(default_factory=list)
    queue_ends: dict[int, _Releases] = field(default_factory=dict)


def _running_end(now: float, start: float, est_min: Any, eta: Any, timeout: Any) -> tuple[float, bool]:
    """进度优先，超估沿用 worker 的剩余时间曲线，无估时按超时上限粗估。"""
    live = _positive_finite_float(eta)
    if live and live > now:
        return live, False
    minutes = _positive_finite_float(est_min)
    end = start + (minutes or _positive_finite_float(timeout) or DEFAULT_TIMEOUT_MIN) * 60
    if end <= now or not _positive_finite_float(end):
        return now + WP.overrun_left(max(0, now - start)), True
    return end, minutes is None


def _forecast_slots(conn: sqlite3.Connection, pid: str, grab: Mapping[str, Any], now: float,
                    online: Mapping[str, Mapping[str, Any]], targets: Sequence[Mapping[str, Any]],
                    configured: int, occupied: int) -> _Forecast:
    """只用受管热卡或活跃租约，按实例与尝试匹配实时进度。"""
    forecast = _Forecast()
    if grab.get("lease_frozen") or supply_blocked(pid, now):
        return forecast
    cards = {}
    for name, card in (grab.get("warm_cards") or {}).items():
        if is_pool_owned_session(name, grab, pool_id=pid) and card.get("host_id"):
            cards[card["host_id"]] = card
    running = {}
    for hid, iid, aid, qid, start, minutes, meta in conn.execute(
        "SELECT a.host_id, a.instance_id, a.attempt_id, j.queue_id, a.start_ts, j.est_min, a.meta_json "
        "FROM colab_attempts a JOIN colab_jobs j ON j.current_attempt_id = a.attempt_id "
        "JOIN colab_leases l ON l.host_id=a.host_id AND l.pool_id=a.pool_id "
        "AND (l.attempt_id=a.attempt_id OR l.instance_id=a.instance_id) "
        "WHERE a.pool_id = ? AND a.status = 'running' AND l.state = 'active' AND (l.expires_at IS NULL OR l.expires_at > ?)",
        (pid, now),
    ):
        info = _json_loads_dict(meta)
        running.setdefault(hid, []).append((iid, aid, qid, start, minutes, info))
        if hid not in cards:
            ep = online.get(hid) or {}
            if ep.get("instance_id") != iid:
                ep = {}
            # 型号未知的活跃尝试只参与并发释放，无法确认匹配档位。
            cards[hid] = dict(info, host_id=hid, state="busy", instance_id=iid, attempt_id=aid,
                              accel=info.get("accel") or ep.get("accel"),
                              high_mem=info.get("high_mem") or ep.get("high_mem", False))
    if not cards:
        return forecast
    # 总览采集将进度 ETA 写进 status.running[].prog，热卡换单后绝不按任务名认领旧进度。
    progress = {
        (host["id"], row["attempt_id"]): _mapping_or_empty(row.get("prog")).get("eta_ts")
        for host in snapshot().get("hosts") or () if host.get("id") in cards
        for row in (host.get("status") or {}).get("running") or () if row.get("attempt_id")
    }
    for hid, card in cards.items():
        if any(c.get("sync_failed") or c.get("guard_state") in ("rescuing", "releasing", "fallback") for c in card_slots(card)):
            continue
        reusable = _session_matches_targets(card, targets)
        state = card.get("state")
        ep = online.get(hid) or {}
        if ep.get("instance_id") != card.get("instance_id"):
            ep = {}
        if state == "warm_idle" and hid not in running:
            if reusable and (not (card.get("warm_agent_ready") or card.get("agent_launched")) or ep):
                forecast.slots.append(_Slot(card, now))
            continue
        if state not in WARM_CARD_ACTIVE_STATES:
            continue
        pending = _mapping_or_empty(card.get("pending_job"))
        rows = running.get(hid)
        if rows:
            aids = {r[1] for r in rows}
            if (any(c.get("attempt_id") not in aids | {None} for c in card_slots(card))
                    or any(card.get("instance_id") not in (None, r[0]) for r in rows)):
                continue
        else:
            if card.get("slot_states"):
                continue
            rows = [(None, card.get("attempt_id"), pending.get("queue_id"),
                     card.get("assigned_at") or card.get("started_at") or now,
                     pending.get("est_min") or card.get("est_min"), pending)]
        ends = []
        for _, aid, qid, start, minutes, info in rows:
            live = next((j for j in ep.get("jobs", ()) if aid and j.get("attempt_id") == aid), {})
            eta = progress.get((hid, aid)) or live.get("eta_ts") or (card.get("eta_ts") if len(rows) == 1 else None)
            estimate = _running_end(now, start, minutes or live.get("est_min"), eta, info.get("timeout_min"))
            ends.append(estimate)
            if qid is not None and (hid in running or state in ("launching", "start_pending")):
                forecast.queue_ends.setdefault(qid, []).append(estimate)
        # 清单逐单还名额，整机等最后一槽。孤立的 busy 快照不得释放在途抢卡名额。
        end, rough = max(ends)
        if hid in running or state in ("launching", "start_pending"):
            forecast.pool.append((end, rough))
        if reusable:
            forecast.slots.append(_Slot(card, end, rough))
    forecast.pool = _release_window(effective_cap(configured, grab) - occupied, forecast.pool, now)
    return forecast


def _assign_slot(job: dict[str, Any], forecast: _Forecast, queue: _Releases) -> None:
    """兼容卡、清单并行窗口与全池并发均有余量才开跑。"""
    compatible = [s for s in forecast.slots if _job_matches_card(job, s.card)]
    if not compatible:
        return
    if not queue or not forecast.pool:
        job.update(eta_state="blocked", fair_rank=None, rank_reason=None)
        return
    ready = max(queue[0][0], forecast.pool[0][0])
    rough = queue[0][1] or forecast.pool[0][1]
    # 清单串行时优先续用刚释放的卡。全池并发受限时优先已空闲的卡。
    serial = queue[0][0] > forecast.pool[0][0]
    slot = min(compatible, key=lambda s: (max(ready, s.available), -s.available if serial else s.available))
    start = max(ready, slot.available)
    estimate = _positive_finite_float(job["est_min"])
    slot.available, fallback = _running_end(start, start, estimate, None, job["timeout_min"])
    if fallback:
        estimate = None
    slot.rough = rough or slot.rough or estimate is None
    _reserve_window(queue, start, slot)
    _reserve_window(forecast.pool, start, slot)
    accel = slot.card.get("accel") or "CPU"
    job.update(eta_state="estimated", est_start_ts=start, est_end_ts=slot.available if estimate else None,
               est_slot_host_id=slot.card.get("host_id"), est_accel=accel,
               eta_rough=slot.rough)


def _rank_and_forecast(jobs: list[dict[str, Any]], now: float, forecast: _Forecast | None,
                       busy: dict[int, int], reserved: set[int]) -> list[dict[str, Any]]:
    """唯一选单顺序。按成员与清单保留显式 pos，跨队首按防饿死、成员份额、提交时间归并。"""
    lanes: dict[tuple[int, str], list[dict[str, Any]]] = {}
    entries = {}
    locked, blocked = [], []
    for job in jobs:
        job.update(fair_rank=None, rank_reason=None, wait_s=max(0, int(now - job["created_at"])),
                   eta_state="blocked", est_start_ts=None, est_end_ts=None, est_slot_host_id=None,
                   est_accel=None, eta_rough=False)
        if not job["eligible"]:
            (locked if job["job_id"] in reserved else blocked).append(job)
            continue
        user = job["submitted_by"].lower()
        entries[user] = (job["member_cu_7d"], job["member_weight"])
        lanes.setdefault((job["queue_id"], user), []).append(job)
    ranks = WP.fair_ranks(entries)
    contenders = len(set(ranks.values())) > 1
    single = sum(map(len, lanes.values())) == 1

    def priority(j: dict[str, Any]) -> tuple:
        guard = j["wait_s"] >= WAIT_CAP_S
        score = ranks.get(j["submitted_by"].lower(), 0)
        return (not guard, 0 if guard else score, j["created_at"], j["job_id"])

    queues: dict[int, _Releases] = {}
    ordered = []
    # 显式 --before 后各清单不保证按提交时刻有序，只把当前队首放进堆。
    heads = [(priority(lane[0]), key, 0) for key, lane in lanes.items()]
    heapq.heapify(heads)
    while heads:
        _, key, index = heapq.heappop(heads)
        lane = lanes[key]
        job = lane[index]
        if index + 1 < len(lane):
            heapq.heappush(heads, (priority(lane[index + 1]), key, index + 1))
        reason = "fair" if contenders else "fifo"
        if single:
            reason = "direct"
        elif job["wait_s"] >= WAIT_CAP_S:
            reason = "starvation_guard"
        job.update(fair_rank=len(ordered) + 1, rank_reason=reason, eta_state="waiting_grab")
        if forecast is not None:
            qid = job["queue_id"]
            if qid not in queues:
                queues[qid] = _release_window(job["par"] - busy.get(qid, 0), forecast.queue_ends.get(qid, []), now)
            _assign_slot(job, forecast, queues[qid])
        (ordered if job["fair_rank"] else blocked).append(job)
    return locked + ordered + blocked


def _ordered_intents(tasks: list[dict[str, Any]], plan: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """仅按计划关联抢卡意图。未命中项保留原序，供状态机处理取消、暂停及过期。"""
    by_job: dict[int, list[dict[str, Any]]] = {}
    for task in tasks:
        by_job.setdefault(task.get("job_id", 0), []).append(task)
    ordered = [task for job in plan for task in by_job.pop(job["job_id"], ())]
    return ordered + [t for t in tasks if t.get("job_id", 0) in by_job]
