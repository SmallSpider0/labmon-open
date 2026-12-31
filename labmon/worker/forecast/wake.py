"""一遍精确推演的失败订阅和可改期事件。时钟仍由 pure.event_clock 推进。"""
import heapq
import os
from typing import NamedTuple, Optional

from . import res_index as _R
from .. import common as _C
from .. import pure as _P, sched as _S
from .base import _add_cap, _forecast_work, _util_gate_mode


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
    "xgpu_wait": GPU | CARDS, "xhost_wait": HOST,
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

    def retime(self, job, end, tail, notify=True):
        key = job.get("_own_i", job.get("_ea_i"))
        self.events.set((key, "end"), end)
        if tail is not None:
            for ev in job.get("reclaim") or ():
                if ev[1] == "vram":
                    self.events.set((key, "vram", id(ev)), tail)
                    break
        if notify:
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
    reservation: Optional[dict] = None
    stamp: Optional[tuple] = None


class WakeBook:
    """只记录原试放读到的失败。资格和依赖先经原窗口，屏障和动态让核不走合并。"""

    def __init__(self, runner):
        self.work, self.failures = runner.work, runner.failures
        self.elections = {}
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
            self.audit = t >= last and bool(self.failures or self.elections) and any(runner._hl(s) for s in runner.st)
            if self.audit:
                self.failures.clear()
                self.elections.clear()
                count(self.work, "audit_fallbacks")
            return tick(t, schedule)
        return step

    def remember(self, key, t, proof, window=None, election=False):
        watches = []
        for h, v, mk, m in proof:
            if not m or m[3] not in CHANNELS:
                return
            mask = COMMON | CHANNELS[m[3]]
            if isinstance(m, HeldFailure) and m.stamp:
                mask &= ~RESERVE
            ver = v.versions
            watches.append((h, v, mk, m, mask, ver.watch(mask)))
        if watches:
            store = self.elections if election else self.failures
            store[key] = t, watches, window

    def skip(self, key, s, x, t, barriers, res_hosts=None, early=False):
        old = (self.elections if res_hosts is not None else self.failures).get(key)
        if not old or (res_hosts is not None and old[0] == t):
            return False
        when, watches, window = old
        if window is not s.get("window_stamp") and not (early and _complete(key, watches)):
            return False
        if early and any(w[1].waiters for w in watches):
            return False
        if not all(_watch_valid(w, x, when, t, barriers) for w in watches):
            return False
        # 原 memo 命中不记容量次数。存在留卡时原路径每次都试放，须逐机补回原因。
        self._replay(watches, s, res_hosts)
        count(self.work, "wake_hits" if when == t else "wake_skips")
        return True

    def early(self, best, scope, t, barriers, res_hosts, pref, dyn, runner=None, hits=None, owner=None):
        if self.audit or pref or dyn:
            return False
        x = best.get("_job")
        if runner and x and x.get("_simple") and not runner.has_repairs:
            hosts = best["s"]["hosts"] if scope is None else scope
            if hosts and cached(runner, x, hosts, t, barriers, res_hosts, hits, owner, best["s"]):
                count(self.work, "wake_hits")
                return True
        # 同一对象已重新通过选窗。必须逐机覆盖，换窗不能把上一窗的部分失败当作全体失败。
        old = best.get("_watch")
        if not old or res_hosts is not None:
            return False
        s = best["s"]
        hosts = tuple(s["hosts"] if scope is None else scope)
        key = old.get(hosts)
        return key and self.skip(key, s, best["_job"], t, barriers, early=True)

    def _replay(self, watches, s, res_hosts):
        for h, _, _, m, _, _ in watches:
            if isinstance(m, HeldFailure):
                if res_hosts is not None and m.resource:
                    res_hosts[h] = m.reservation
                s["why"] = m.why
                if self.reasons:
                    _add_cap(s["r_caps"], m.code)
            elif res_hosts is not None and m[2]:
                res_hosts[h] = None


def _complete(key, watches):
    return len(watches) == len(key[2]) and not any(isinstance(w[3], HeldFailure) for w in watches)


def memo_hit(v, m, t):
    return m and m[0] == v.ver and t < m[1]


def needs_audit(wake, barrier, res_hosts, dyn_cands, pref):
    return wake and wake.audit and not barrier and res_hosts is None and not dyn_cands and not pref


def _same_version(v, m):
    if v.ver == m[0]:
        return True
    return isinstance(m, HeldFailure) and m.stamp and m.stamp == v.index.hold_stamp(m.reservation)


def _watch_valid(watch, x, when, t, barriers):
    h, v, mk, m, mask, version = watch
    if not _same_version(v, m) or t >= m[1] or v.versions.watch(mask) != version:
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
    if not v.firm or (hold and not v.index):
        return None
    if not v.reserved and not hold:
        return v.memo.get(mk)
    if not v.versions or x["key"] in v.reserved or v.code == "cut" or x.get("durk"):
        return None
    # 留卡由选举整项替换。观察窗秒数、截止与未来任务重叠会随时间改变，只在同刻复用。
    return _held(v, x, t, hold)


def _held(v, x, t, hold):
    last = v.S["par_t"].get(x["lane"])
    transient = (v.S["cut"] or (last is not None and t < last + _C.PAR_STEP_S)
                 or any(y["t0"] is not None and y["t0"] > t for y in v.own))
    if hold and (transient or hold.get("until") is None or hold["until"] <= t):
        return None
    stamp = v.index.hold_stamp(hold) if hold and v.code == "xgpu_wait" else None
    return HeldFailure(v.ver, v.versions.until(v, t), v.res, v.code, v.why, v.reserved.copy(), bool(transient), hold, stamp)


def _can_reuse(runner, x, pref, options, wake, hosts):
    if x.get("_simple") and not any(runner.H[h].reserved for h in hosts):
        return False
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


def _save_proof(runner, book, key, t, proof, s, barriers, hosts, election):
    if book:
        # 受屏障直接拦截的主机不产出试放证据，不能把其余几台的失败当成全体失败。
        if not barriers or len(proof) == len(hosts):
            book.remember(key, t, proof, s.get("window_stamp"), election)
        if not election or any(runner.H[h].reserved for h in hosts):
            return
    if all(m is not None and not isinstance(m, HeldFailure) and (not runner.wake_book or m[3] in CHANNELS) for _, _, _, m in proof):
        runner.failures[key] = proof


def _watch_key(rooms, hosts, best, x, res_hosts, barriers):
    s, i = best["s"], best["i"]
    if _can_watch(rooms, hosts, x, res_hosts):
        key = best["lkey"], s["sk"][i], tuple(hosts), id(x.get("durk"))
        if "_job" in best:
            best.setdefault("_watch", {})[key[2]] = key
        return key
    # 只复用上一拍同一行的逐机结果，本轮仍经原选举建立留卡和屏障。
    if (_R.enabled.get() and res_hosts is not None and not barriers and not x.get("durk")
            and _P.effective_excl(x["ngpu"], x["excl"], x.get("share_gpu"))
            and not any(rooms[h].waiters for h in hosts)):
        return best["lkey"], i, tuple(hosts)


def _unreserved(rooms, hosts, barriers):
    return not barriers and not any(rooms[h].reserved for h in hosts)


def _reserved_cap(runner, s, hosts, x, t, barriers, res_hosts):
    # 留卡期间原路径不写 memo，每次试放都计容量原因。仍逐行过策略，重放同一原因。
    if not runner.wake_book or barriers or res_hosts is not None or len(hosts) != 1:
        return False
    v = runner.H[hosts[0]]
    why = v.reserved and v.cap_wait(x, t)
    if not why or _P.job_block(v.S["pol"], x):
        return False
    s["why"] = why
    if runner.reasons is not None:
        _add_cap(s["r_caps"], "card_cap")
    count(runner.work, "wake_hits")
    return True


def prepare(c, rooms):
    x, s = c["_job"], c["s"]
    if (x["ngpu"] == 1 and not x["hold"] and not x.get("durk") and not x["excl"] and not x.get("per_host")
            and not x.get("gpar") and x.get("wpar_lim") is None
            and x["allowed"] is None and not _P.is_hold(x["name"]) and not s["L"].get("_priv")
            and all(rooms[h].index and not rooms[h].waiters for h in s["hosts"])):
        c["_simple"] = x["_simple"] = s["sk"][c["i"]], (), x["lane"], None


def _pressure(v, x, t):
    # 仅对没有时间门槛、没有未来占位的当前快照证明不足。成功选卡仍走原路径。
    if v.card_cap or v.ext_reg or x["lane"] in v.S["par_t"] and v.S["par_t"][x["lane"]] + _C.PAR_STEP_S > t:
        return
    if not _P._fin(x["dur"]) or t + x["dur"] * 60 <= t or v.index.starts and v.index.starts[-1] > t:
        return
    if not _S._plain_gpu(x, v.S):
        return
    S = v.at(t, readonly=True)
    gate = _util_gate_mode(x, S["jobs"])
    rejected = _S._plain_place(dict(x, _util_gate=gate) if gate else x, S, bound=True)
    if rejected:
        return S["code"], rejected[1]


def _reject(runner, state, h, x, t, votes):
    v = runner.H[h]
    failure = _pressure(v, x, t)
    if not failure:
        return False
    code, why = failure
    v.code, v.why, v.firm, v.res = code, why, True, True
    v.memo[x["_simple"]] = v.ver, v.until(t), True, code
    state["why"] = why
    if runner.reasons is not None:
        _add_cap(state["r_caps"], code)
    if votes is not None:
        votes[h] = None
    return True


def _foreign_barrier(hits, barrier, owner, pol):
    return hits is not None and barrier[1] and _S.reason_owner(pol, barrier[1]) != owner


def cached(runner, x, hosts, t, barriers, votes, hits, owner, state):
    # 依次检查单机策略、失败记录和屏障。多机全部失败才提交预约票。
    if runner.has_limits:
        hosts = runner._policy_hosts(x, hosts)
    passed = []
    key = x["_simple"]
    for h in hosts:
        v = runner.H[h]
        if v.reserved or not v.S["cards"]:
            return False
        m = v.memo.get(key)
        if memo_hit(v, m, t):
            if votes is not None and m[2]:
                passed.append(h)
            continue
        b = barriers.get(h)
        if not b or _P.fits_before(t, x["dur"], b[0]):
            return len(hosts) == 1 and _reject(runner, state, h, x, t, votes)
        if _foreign_barrier(hits, b, owner, runner.by_host[h].pol):
            return False
        if votes is not None:
            passed.append(h)
    if votes is not None:
        votes.update(dict.fromkeys(passed))
    return True


def try_fit(self, best, x, t, barriers, res_hosts, pref, scope, **options):
    """无预约副作用才按清单和规格合并。需选举时沿用逐行证明，仍按原顺序选举。"""
    s, i = best["s"], best["i"]
    hosts = s["hosts"] if scope is None else scope
    key = proof = book = None
    wake = self.wake_book
    if _can_reuse(self, x, pref, options, wake, hosts):
        if _reserved_cap(self, s, hosts, x, t, barriers, res_hosts):
            return None
        if wake and (key := _watch_key(self.H, hosts, best, x, res_hosts, barriers)):
            book = wake
            # 限时、豁免、试跑和依赖已由选窗处理，沿用窗口代次，不在这里重算资格。
            if book.skip(key, s, x, t, barriers, res_hosts):
                return None
            proof = []
        elif _unreserved(self.H, hosts, barriers):
            key = (best["lkey"], i, tuple(hosts))
            if _reuse_memos(self.failures.get(key), t, res_hosts):
                return None
            proof = []
    end = max(t, best["d"]) if x["hold"] and best["dk"] else None
    got = self._fit(s, x, t, s["sk"][i], end, barriers=barriers or None, res_hosts=res_hosts,
                    pref=pref, scope=scope, proof=proof, **options)
    if got is None and proof:
        _save_proof(self, book, key, t, proof, s, barriers, hosts, res_hosts is not None)
    return got
