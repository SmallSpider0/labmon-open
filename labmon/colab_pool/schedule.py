"""Colab 池排位与现卡顺延推演。只计算本轮结果，不改动租约或抢卡状态。"""
from __future__ import annotations

import bisect
import heapq
import sqlite3
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping, Sequence

from ..state import snapshot
from ..worker import pure as WP
from ..worker import sched as WS, measure as WM
from ..worker.common import WAIT_CAP_S, UTIL_FULL, STATUS_STALE_S
from .billing import _positive_finite_float
from .guard import _vm_stopping, supply_blocked
from .model import COLAB_ACCEL_SPECS
from .model import _is_cpu_only_hints, MAX_VM_SLOTS, _card_attempts, slot_resources, card_slots, effective_cap, DEFAULT_TIMEOUT_MIN, WARM_CARD_ACTIVE_STATES, _ACCEL_CANON, _json_loads_dict, _mapping_or_empty, _session_matches_targets, is_pool_owned_session


FINISH_BUFFER_S = 30 * 60
COLD_START_S = 5 * 60


def session_born_at(session, now):
    """只接受供给侧可确认的物理起点，忽略无效或未来时间。"""
    for key in ("born_at", "started_at"):
        ts = _positive_finite_float(session.get(key))
        if ts is not None and ts <= now:
            return ts
    return None


def card_born_at(card):
    """手工卡建档只代表收编，只有自动申请的存量卡可沿用建档时间。"""
    return card.get("born_at") or card.get("started_at") or (None if card.get("adopted") else card.get("created_at"))


def refine_adopted_birth(card, born):
    """只向前修正收编卡的起点，排除 Agent 注册时补写的当前时间。"""
    limit = card_born_at(card) or card.get("created_at")
    if card.get("adopted") and born and limit and born < limit:
        card["born_at"] = born
        return True
    return False


def _card_end(card):
    from .. import ephemeral as EP
    return EP.ttl_end(card_born_at(card))


def card_deadline(card: Mapping[str, Any]) -> float | None:
    """收尾截止与临期排空使用相同的物理寿命终点。"""
    end = _card_end(card)
    return end - FINISH_BUFFER_S if end is not None else None


def draining(card, now):
    from .. import ephemeral as EP
    end = _card_end(card)
    return end is not None and end - now <= EP.TTL_WARN_LEFT_S


def _continuous_minutes():
    from .. import ephemeral as EP
    return (EP.MAX_RUN_S - FINISH_BUFFER_S) / 60


def estimate_job(job, history):
    """显式估时优先，未声明时仅借用 worker 同项目同类成功历史。"""
    if not job.get("est_min") and history and history[0]:
        d = WS.duration(history[0], dict(job["hints"], name=job["job_name"], project=job["project"]))
        if d and d.get("same"):
            job["est_min"] = d["min"]
    limit = _continuous_minutes()
    if (job.get("est_min") or 0) > limit:
        job["lifetime_warning"] = f"超过单卡 {limit / 60:g} 小时，可能中途需换卡或超时"


def fits_lifetime(job, card, start, *, fresh=False):
    deadline = card_deadline(card)
    if deadline is None:
        # 手工卡没有可验证的剩余窗口，不能承诺任何正估时。
        return not (card.get("adopted") and job.get("est_min"))
    # 新卡首单仍受排空限制，但不因准备或投递耗时越过收尾线而反复抢卡。
    minutes = job.get("est_min") or 0
    return not draining(card, start) and (fresh or round(start + minutes * 60, 3) <= deadline)


def _job_matches_card(job: Mapping[str, Any], card: Mapping[str, Any] | None,
                      now: float | None = None, *, fresh: bool = False) -> bool:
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
    # 固定高内存实例无需申请开关，但仍能满足任务的高内存要求。
    if hints.get("high_mem") is True and not (card.get("high_mem") or COLAB_ACCEL_SPECS.get(card_canon, {}).get("fixed_high_mem")):
        return False
    return now is None or fits_lifetime(job, card, now, fresh=fresh)


def packing_history(pid, now):
    """写锁外批量取同类耗时与资源峰值。"""
    from .. import store
    from ..worker_history import resource_history
    with store.colab_read_conn() as conn:
        if conn is None:
            return None
        jobs = conn.execute("SELECT DISTINCT project,status,est_min IS NULL FROM colab_jobs WHERE pool_id=? "
                            "AND status IN ('queued','running')", (pid,)).fetchall()
    if not any(s == "queued" for _, s, _ in jobs):
        return None
    if not any(s == "running" or missing for _, s, missing in jobs):
        return None
    return resource_history("", {p for p, _, _ in jobs}, now)


def _pack_request(job, history):
    """显式声明是下限，历史峰值按 worker 同类与重置水印估算。"""
    hints = job["hints"]
    if hints.get("excl") or _is_cpu_only_hints(hints):
        return None
    req = dict(hints, project=job["project"], name=job["job_name"])
    est = WS.estimate(history[0], req, resets=history[1])
    res = slot_resources(hints)
    res["vram_gb"] = max(res["vram_gb"], est["vram"])
    res["ram_gb"] = max(res["ram_gb"], est["ram"])
    res["cpus"] = WM.job_cpus(hints["cpus"]) if hints.get("cpus") is not None else est["cpus"]
    return res if res["vram_gb"] > 0 else None


@dataclass
class PackRoom:
    free_mb: float
    ram: float
    cpus: float
    owners: set[str]
    reservations: dict[str, dict] = field(default_factory=dict)
    inputs: dict[tuple[str, str], dict] = field(default_factory=dict)

    def fit(self, job, history):
        if self.owners and self.owners != {job["submitted_by"].lower()}:
            return None
        req = _pack_request(job, history)
        if (not req or self.free_mb < WS.need_mb(req["vram_gb"]) or self.ram < req["ram_gb"]
                or req["cpus"] > self.cpus):
            return None
        return req


def _worker_room(status, just_started):
    """物理剩余与 worker 已扣记账的 room 取较小值，不能对 room 再全额扣一次。"""
    info = status.get("info") or {}
    gpus = info.get("gpus") or []
    mem = info.get("mem") or {}
    room = status.get("room") or {}
    if (any(o.get("kind") == "drain" for o in status.get("overrides") or [])
            or len(gpus) != 1 or info.get("gpus_stale") or room.get("unacct") or room.get("owner")
            or (status.get("gate") or {}).get("on") or (status.get("disk_gate") or {}).get("on")):
        return None
    gpu = gpus[0]
    total, free, util = gpu.get("total"), gpu.get("free"), gpu.get("util")
    limit, used = mem.get("limit"), mem.get("used")
    if WP._fin(total) and WP._fin(gpu.get("used")):
        computed = total - gpu["used"]
        free = min(free, computed) if WP._fin(free) else computed
    # 刚起跑、整卡空闲且尚无进程样本时，可只按预约核算。已有占用而利用率未知时不放行。
    if util is None and just_started and total == free and not status.get("running") and not status.get("external"):
        util = 0
    if (not all(WP._fin(x) for x in (total, free, util, limit, used))
            or not 0 < free <= total or not 0 <= util < UTIL_FULL or not 0 <= used < limit):
        return None
    cap = room.get("cpu_cap") or WM.cpu_cap(info.get("cpu_quota"), info.get("cpu_quota_src")) or info.get("nproc")
    if not WP._fin(cap) or cap <= 0:
        return None
    return PackRoom(free, limit - used - WS.ram_margin(limit), cap, set())


def packing_room(conn, pid, grab, card, now, history):
    """仅为当前 Agent 的新鲜采样算余量。缺进程样本的在跑槽按全额预约。"""
    from .. import agent
    policy = grab["pack_policy"]
    slots = card_slots(card)
    if (history is None or policy == "off" or len(slots) >= MAX_VM_SLOTS or not card.get("host_id")
            or any(s.get("state") != "busy" for s in slots)):
        return None
    state = agent._load_state(card["host_id"]) or {}
    status = state.get("status") or {}
    last, sampled = state.get("last_sync"), status.get("t")
    if (not last or not WP._fin(sampled) or now - last > agent.AGENT_STALE_S
            or abs(now - last + (state.get("clock") or last) - sampled) > STATUS_STALE_S
            or state.get("stopped") or state.get("worker_alive") is False or state.get("status_error")):
        return None
    left = _worker_room(status, all(now - (s.get("assigned_at") or 0) < STATUS_STALE_S for s in slots))
    if left is None:
        return None
    attempts = _card_attempts(conn, pid, [card])
    running = {r.get("attempt_id"): r for r in status.get("running") or []}
    if len(attempts) != len(slots) or not running.keys() <= attempts.keys():
        return None
    for aid, att in attempts.items():
        req = _pack_request(att, history)
        if not req or att["meta"].get("excl") or att["status"] != "running" or att["end_ts"] is not None or not att["submitted_by"]:
            return None
        if policy == "same_user":
            left.owners.add(att["submitted_by"].lower())
        row = running.get(aid, {})
        if row.get("excl") or row.get("killing"):
            return None
        left.inputs[att["submitted_by"], att["project"]] = att["meta"].get("drive_plan") or {}
        left.reservations[aid] = req
        use = row.get("use") or {}
        meta = att["meta"]
        # 实占已经从物理剩余中扣掉，只补齐声明与实占的正差。刚确认但进程未采到时全额扣。
        left.free_mb -= max(0, max(req["vram_gb"], meta.get("vram_gb") or 0) * 1024 - (WP._num(use.get("vram")) or 0))
        left.ram -= max(0, max(req["ram_gb"], meta.get("ram_gb") or 0) - (WP._num(use.get("ram")) or 0))
        left.cpus -= max(req["cpus"], meta.get("cpus") or 0)
    room = status.get("room") or {}
    gpu = status["info"]["gpus"][0]
    for key, value in (("free_mb", (room.get("gpus") or {}).get(gpu.get("uuid"))),
                       ("ram", room.get("ram")), ("cpus", room.get("cpu"))):
        if WP._fin(value):
            current = getattr(left, key)
            setattr(left, key, value if current is None else min(current, value))
    return left


@dataclass
class _Slot:
    card: Mapping[str, Any]
    available: float
    rough: bool = False


if TYPE_CHECKING:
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
                              born_at=ep.get("started_at") or info.get("born_at"),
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
        if _vm_stopping(card, online.get(hid) or {}):
            continue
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
        deadline = card_deadline(card)
        for _, aid, qid, start, minutes, info in rows:
            live = next((j for j in ep.get("jobs", ()) if aid and j.get("attempt_id") == aid), {})
            eta = progress.get((hid, aid)) or live.get("eta_ts") or (card.get("eta_ts") if len(rows) == 1 else None)
            estimate = _running_end(now, start, minutes or live.get("est_min"), eta, info.get("timeout_min"))
            if deadline is not None and estimate[0] > deadline:
                estimate = (max(now, deadline), True)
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
    # 先比较含冷启动的开跑时刻，同刻优先免换卡，再按清单串行情况选卡。
    serial = queue[0][0] > forecast.pool[0][0]

    def placement(s):
        earliest = max(ready, s.available)
        switch = not fits_lifetime(job, s.card, earliest)
        return earliest + (COLD_START_S if switch else 0), switch, -s.available if serial else s.available

    slot = min(compatible, key=placement)
    start, switch, _ = placement(slot)
    if switch:
        job["est_switch_ts"] = start - COLD_START_S
        slot.card = dict(slot.card, born_at=start, host_id=None, instance_id=None)
    estimate = _positive_finite_float(job["est_min"])
    slot.available, fallback = _running_end(start, start, estimate, None, job["timeout_min"])
    deadline = card_deadline(slot.card)
    if deadline is not None and slot.available > deadline:
        slot.available, fallback = deadline, True
    slot.rough = rough or slot.rough or fallback or switch
    _reserve_window(queue, start, slot)
    _reserve_window(forecast.pool, start, slot)
    accel = slot.card.get("accel") or "CPU"
    job.update(eta_state="estimated", est_start_ts=start, est_end_ts=None if fallback else slot.available,
               est_slot_host_id=slot.card.get("host_id"), est_instance_id=slot.card.get("instance_id"), est_accel=accel,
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
    ordered = [task for job in plan if "job_id" in job for task in by_job.pop(job["job_id"], ())]
    return ordered + [t for t in tasks if t.get("job_id", 0) in by_job]
