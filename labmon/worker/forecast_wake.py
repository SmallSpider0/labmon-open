"""一遍精确推演的失败订阅和可改期事件。时钟仍由 pure.event_clock 推进。"""
import heapq
import os
from typing import NamedTuple

from . import common as _C
from . import pure as _P
from .forecast_base import _add_cap, _forecast_work


FORECAST_WAKE_INDEX = os.getenv("LABMON_FORECAST_WAKE_INDEX", "1").strip().lower() not in ("0", "false", "off")

(VRAM, CARDS, CPU, RAM, GPU, HOST, SCRATCH, EXTERNAL, RESERVE, POLICY, RESUME,
 PARALLEL, CANARY, DEP, LIMIT, TAG) = (1 << i for i in range(16))
# 失败原因只决定最少要监听什么。整机冲突、外占和策略变化对所有资源生效。
COMMON = EXTERNAL | POLICY | RESUME | RESERVE | HOST | PARALLEL
RELEASE = VRAM | CARDS | CPU | RAM | GPU | HOST | SCRATCH | PARALLEL | TAG | CANARY
CHANNELS = {
    "vram": VRAM | CARDS | GPU, "nofit_vram": VRAM, "nofit_vram_count": VRAM | CARDS,
    "nofit_gpu_count": CARDS, "nofit_joint": CARDS | VRAM, "mps_busy": GPU | CARDS,
    "cpu": CPU | CARDS, "cpu_est": CPU, "cpu_other": CPU, "nofit_cpu": CPU,
    "ram": RAM, "ram_est": RAM, "nofit_ram": RAM, "tag": TAG,
    "scratch": SCRATCH, "nofit_scratch": SCRATCH, "ext_gpu": EXTERNAL, "gpu_blocked": EXTERNAL,
    "xgpu_none": GPU | CARDS, "xgpu_nofit": GPU | VRAM, "xgpu_theirs": GPU | EXTERNAL,
    "xhost_run": HOST, "xhost_hold": HOST | RESERVE, "xhost_theirs": HOST | EXTERNAL,
    "card_cap": PARALLEL | CARDS | VRAM, "cut": RESUME, "pool_pause": RESUME,
    "job_too_long": LIMIT, "job_time_unknown": LIMIT, "job_policy": POLICY,
    _P.CANARY_WAIT: CANARY, "after": DEP, "afterany": DEP, "per_host": PARALLEL,
}


def count(work, key):
    if work is not None:
        work[key] = work.get(key, 0) + 1


class VersionedEvents:
    """堆按原登记顺序破同刻平局。撤销、改期再改回原时刻都使旧版本失效。"""

    def __init__(self, work=None):
        self.heap, self.latest, self.seq = [], {} if FORECAST_WAKE_INDEX else None, 0
        self.work = work if work is not None else _forecast_work.get()

    def set(self, key, at):
        self.seq += 1
        if self.latest is not None:
            self.latest[key] = self.seq
        if at is not None:
            heapq.heappush(self.heap, (at, self.seq, key))

    def due(self, t):
        while self.heap and self.heap[0][0] <= t:
            at, version, key = heapq.heappop(self.heap)
            if self.latest is not None:
                if self.latest.get(key) != version:
                    count(self.work, "stale_events")
                    continue
                del self.latest[key]
            yield at, key


class HostVersions:
    """运行、计划行及其稳态回收各有独立事件。只维护实际订阅过的通道组合。"""

    def __init__(self, work):
        self.events = VersionedEvents(work)
        self.generations = {}
        self.stamp, self.retry = -1, 0

    def watch(self, mask):
        return self.generations.setdefault(mask, 0)

    def change(self, channels):
        for mask in self.generations:
            if mask & channels:
                self.generations[mask] += 1

    def track(self, job, now=None):
        key = job.get("_own_i", job.get("_ea_i"))
        if now is not None and job.get("t0") is not None and job["t0"] > now:
            self.events.set((key, "start"), job["t0"])
        self.events.set((key, "end"), _P._rel_t1(job))
        for ev in job.get("reclaim") or ():
            self.events.set((key, ev[1], id(ev)), ev[0])

    def retime(self, job, end, tail):
        key = job.get("_own_i", job.get("_ea_i"))
        self.events.set((key, "end"), end)
        if tail is not None:
            for ev in job.get("reclaim") or ():
                if ev[1] == "vram":
                    self.events.set((key, "vram", id(ev)), tail)
                    break
        self.change(RESERVE)

    def advance(self, t):
        channels = 0
        for _, (_, kind, *_) in self.events.due(t):
            channels |= {"cpu": CPU, "ram": RAM, "vram": VRAM | CARDS | PARALLEL}.get(kind, RELEASE)
        if channels:
            self.change(channels)
        # apply_reclaims 允许纳秒误差，结束和开始仍须严格按原时刻出堆。
        return channels or (self.events.heap and self.events.heap[0][0] <= t + 1e-9)

    def until(self, room, t):
        if self.stamp != room.ver or t >= self.retry:
            self.retry = room.until(t)
            self.stamp = room.ver
        return self.retry


class HeldFailure(NamedTuple):
    """前四项与主机 memo 一致。额外记录其他任务的留卡和需要重放的等待原因。"""
    version: int
    earliest_retry: float
    resource: bool
    code: str
    why: str
    holds: dict
    same_tick: bool


class WakeBook:
    """只记录原试放读到的失败。资格和依赖先经原窗口，屏障和动态让核不走合并。"""

    def __init__(self, runner):
        self.work, self.failures = runner.work, runner.failures
        self.audit = False
        self.reasons = runner.reasons is not None
        for room in runner.H.values():
            room.versions = HostVersions(self.work)

    def clock(self, runner, tick):
        # 保留公共时钟的所有停点，包括失效事件所在的时刻。只跟踪视界内最晚的停点。
        end = runner.now + runner.horizon
        last = max((u for u in runner.ev if u is not None and u <= end), default=runner.now)

        def step(t, push):
            def schedule(at):
                nonlocal last
                if at is not None and last < at <= end:
                    last = at
                push(at)

            # 最后一个事件直接按原顺序重试，避免事后再跑一遍而重复记账或错过高优先级行。
            self.audit = t >= last and bool(self.failures) and any(runner._hl(s) for s in runner.st)
            if self.audit:
                self.failures.clear()
                count(self.work, "audit_fallbacks")
            return tick(t, schedule)
        return step

    def remember(self, key, t, proof, window=None):
        watches = []
        for h, v, mk, m in proof:
            if not m or m[3] not in CHANNELS:
                return
            mask = COMMON | CHANNELS[m[3]]
            ver = v.versions
            watches.append((h, v, mk, m, mask, ver.watch(mask)))
        if watches:
            self.failures[key] = t, watches, window

    def skip(self, key, s, x, t, barriers):
        old = self.failures.get(key)
        if not old:
            return False
        when, watches, window = old
        if window is not s.get("window_stamp"):
            return False
        if not all(_watch_valid(w, x, when, t, barriers) for w in watches):
            return False
        # 原 memo 命中不记容量次数。存在留卡时原路径每次都试放，须逐机补回原因。
        for _, _, _, m, _, _ in watches:
            if isinstance(m, HeldFailure):
                s["why"] = m.why
                if self.reasons:
                    _add_cap(s["r_caps"], m.code)
        count(self.work, "wake_hits" if when == t else "wake_skips")
        return True


def memo_hit(v, m, t):
    return m and m[0] == v.ver and t < m[1]


def needs_audit(wake, barrier, res_hosts, dyn_cands, pref):
    return wake and wake.audit and not barrier and res_hosts is None and not dyn_cands and not pref


def _watch_valid(watch, x, when, t, barriers):
    h, v, mk, m, mask, version = watch
    if v.ver != m[0] or t >= m[1] or v.versions.watch(mask) != version:
        return False
    if not isinstance(m, HeldFailure):
        return not v.reserved and v.memo.get(mk) is m
    if (barriers and h in barriers) or v.reserved != m.holds or x["key"] in v.reserved:
        return False
    if when == t:
        return True
    return not m.same_tick and all(_P.fits_before(when, x["dur"], r["until"]) == _P.fits_before(t, x["dur"], r["until"])
                                   for r in v.reserved.values())


def failure(v, x, t, mk, hold):
    if hold or not v.firm:
        return None
    if not v.reserved:
        return v.memo.get(mk)
    if not v.versions or x["key"] in v.reserved or v.code == "cut" or x.get("durk"):
        return None
    # 留卡由选举整项替换。观察窗秒数、截止与未来任务重叠会随时间改变，只在同刻复用。
    last = v.S["par_t"].get(x["lane"])
    transient = (v.S["cut"] or (last is not None and t < last + _C.PAR_STEP_S)
                 or any(y["t0"] is not None and y["t0"] > t for y in v.own))
    return HeldFailure(v.ver, v.versions.until(v, t), v.res, v.code, v.why, v.reserved.copy(), bool(transient))


def _can_reuse(runner, x, pref, options, wake):
    return (runner.exact and not runner.has_repairs and not pref and not options.get("dyn_cands")
            and x["ngpu"] and not x["hold"] and not x.get("per_host") and not x.get("gpar")
            and x.get("wpar_lim") is None and not (wake and wake.audit))


def _can_watch(rooms, hosts, x, res_hosts):
    return (res_hosts is None and not _P.effective_excl(x["ngpu"], x["excl"], x.get("share_gpu"))
            and not _P.is_hold(x["name"]) and all(not rooms[h].waiters for h in hosts))


def _reuse_memos(old, t, res_hosts):
    if not old or not all(memo_hit(v, m, t) and v.memo.get(mk) is m for _, v, mk, m in old):
        return False
    if res_hosts is not None:
        res_hosts.update((h, None) for h, _, _, m in old if m[2])
    return True


def _save_proof(runner, book, key, t, proof, s, barriers, hosts):
    if book:
        # 受屏障直接拦截的主机不产出试放证据，不能把其余几台的失败当成全体失败。
        if not barriers or len(proof) == len(hosts):
            book.remember(key, t, proof, s.get("window_stamp"))
    elif all(m is not None and (not runner.wake_book or m[3] in CHANNELS) for _, _, _, m in proof):
        runner.failures[key] = proof


def try_fit(self, best, x, t, barriers, res_hosts, pref, scope, **options):
    """无预约副作用才按清单和规格合并。需选举时沿用逐行证明，仍按原顺序选举。"""
    s, i = best["s"], best["i"]
    hosts = s["hosts"] if scope is None else scope
    key = proof = book = None
    wake = self.wake_book
    if _can_reuse(self, x, pref, options, wake):
        if wake and _can_watch(self.H, hosts, x, res_hosts):
            book = wake
            # 限时、豁免、试跑和依赖已由选窗处理，沿用窗口代次，不在这里重算资格。
            key = (best["lkey"], s["sk"][i], tuple(hosts), id(x.get("durk")))
            if book.skip(key, s, x, t, barriers):
                return None
            proof = []
        elif not barriers and not any(self.H[h].reserved for h in hosts):
            key = (best["lkey"], i, tuple(hosts))
            if _reuse_memos(self.failures.get(key), t, res_hosts):
                return None
            proof = []
    end = max(t, best["d"]) if x["hold"] and best["dk"] else None
    got = self._fit(s, x, t, s["sk"][i], end, barriers=barriers or None, res_hosts=res_hosts,
                    pref=pref, scope=scope, proof=proof, **options)
    if got is None and proof:
        _save_proof(self, book, key, t, proof, s, barriers, hosts)
    return got
