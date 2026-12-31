"""单遍推演的资源索引。只缩小搜索范围，准入和拼卡倍率仍由原求解器决定。"""
from bisect import bisect_left, bisect_right
from contextvars import ContextVar

from .. import common as _C
from .. import pure as _P
from .. import sched as _S
from ..pure import _rel_t1


enabled = ContextVar("resource_index", default=False)
_INF = float("inf")


class CardRuns:
    """按原任务序登记。多卡交集以行号去重，浮点求和也保持原序。"""

    def __init__(self):
        self.card_runs = {}
        self.rows = []

    def sync(self, jobs, reset=False):
        n = len(self.rows)
        if n and (reset or n > len(jobs) or self.rows[-1] is not jobs[n - 1] or self.rows[0] is not jobs[0]):
            self.clear()
            n = 0
        for i in range(n, len(jobs)):
            y = jobs[i]
            self.rows.append(y)
            for u in y.get("gpus") or ():
                self.card_runs.setdefault(u, {})[i] = y

    def clear(self):
        self.rows.clear()
        self.card_runs.clear()

    def affected(self, cards):
        if len(cards) == 1:
            return self.card_runs.get(next(iter(cards)), {}).values()
        indices = {i for u in cards for i in self.card_runs.get(u, ())}
        return [self.rows[i] for i in sorted(indices)]


def _last_release(jobs, default):
    return max((at for y in jobs if (at := _rel_t1(y)) is not None), default=default)


def runs():
    return CardRuns() if enabled.get() else None


class HostResIndex(CardRuns):
    """粗版本兼容原失败记账。卡上占用、预约、策略与未来释放另行记录。"""

    def __init__(self, room):
        super().__init__()
        self.bits = {u: 1 << i for i, u in enumerate(dict.fromkeys(c["uuid"] for c in room.S["cards"]))}
        self.physical_mask = (1 << len(self.bits)) - 1
        self.card_version = dict.fromkeys(self.bits, 0)
        self.resource_version = self.hold_version = self.policy_version = self.timeline_version = 0
        self.starts = sorted(y["t0"] for y in room.own if y["t0"] is not None)
        self.snapshots, self.confirmed, self.releases = {}, {}, {}
        self.stamp = self.line = self.holds = self.policy = None
        self.capacity_key = self.at = self.base = None
        self.boundaries = ()
        self.dirty = set(self.bits)
        self._capacity(room.S, room.own)
        self.sync(room.own)
        self.reserve(room.repairs)

    def mask(self, cards):
        mask = 0
        for u in cards:
            mask |= self.bits.get(u, 0)
        return mask

    def _capacity(self, S, jobs):
        snap = dict(S, jobs=jobs, holds={}, gholds={})
        self.free_vram = _S.card_free(snap)
        self.max_free_vram = max(self.free_vram.values(), default=0)
        self.blocked_mask = self.mask(S["owner"] | S["unacct"])
        self._exclusive(jobs)
        self.idle = self.mask("c%d" % i for i in _P.idle_gpu_cards(snap))

    def _exclusive(self, jobs):
        self.exclusive_mask = self.mask(u for y in jobs if y.get("excl") == "gpu" for u in y["gpus"])
        if any(y.get("excl") == "host" for y in jobs):
            self.exclusive_mask = self.physical_mask
            self.idle = 0

    def reserve(self, holds):
        if self.holds != holds:
            self.holds = holds.copy()
            self.hold_version += 1
            self.boundaries = tuple(sorted(h["until"] for h in holds.values() if h.get("until") is not None))
        cards = {u for h in holds.values() for u in h["cards"]}
        self.reserved_mask = self.physical_mask if "*" in cards else self.mask(cards)
        self.idle_mask = self.idle & ~self.reserved_mask
        self.idle_count = bin(self.idle_mask).count("1")

    def changed(self, cards, reset=False):
        self.resource_version += 1
        self.dirty.update(self.bits if reset else cards)
        for u in cards:
            self.card_version[u] = self.card_version.get(u, 0) + 1
        self.line = None
        self.snapshots.clear()
        if reset:
            self.clear()

    def snapshot(self, v, t, end, skip, readonly=False):
        # end 只影响本机未来计划。新启动的行也可能恰在 end，故同刻零时长单独处理。
        if self.stamp != v.ver:
            self.snapshots.clear()
            self.stamp = v.ver
        if end is None or (end > t and (not v.jobs or (v.jobs[-1]["t0"] or t) <= t)):
            bound = len(self.starts) if end is None else bisect_left(self.starts, end)
        else:
            bound = (end,)
        # 行的结束和回收只在事件点改变。不同试放时刻落在同一区间就共用快照。
        line = self.line if self.line and self.line[0][0] == v.ver else None
        slot = (bisect_right(line[1], t), bisect_right(line[1], t + 1e-9)) if line else t
        key = bool(line), slot, bound, tuple(skip)
        jobs = self.snapshots.get(key)
        if jobs is None:
            if len(self.snapshots) >= 32:
                self.snapshots.clear()
            jobs = self.snapshots[key] = _S._CardJobs(v._jobs_at(t, end, skip))
        return jobs if readonly else jobs.copy()

    def timeline(self, v):
        stamp = v.ver, v.ext_t, v.renew_resume, tuple(h["until"] for h in v.repairs.values())
        if self.line is None or self.line[0] != stamp:
            self.timeline_version += 1
            self.snapshots.clear()
            self.line = stamp, sorted(set(v._times()))
        return self.line[1]

    def until(self, v, t):
        line = self.timeline(v)
        i = bisect_right(line, t)
        return line[i] if i < len(line) else _INF

    def prepare(self, v, t):
        policy = v.S["pol"], v.S["cut"], v.ext_t
        if policy != self.policy:
            self.policy_version += 1
            self.policy = v.S["pol"].copy(), v.S["cut"], v.ext_t
            self.confirmed.clear()
        line = self.timeline(v)
        key = self.resource_version, self.policy_version, bisect_right(line, t), self.timeline_version
        if key != self.capacity_key:
            self.capacity_key = key
            jobs = self.snapshot(v, t, None, ())
            self._update_capacity(v, t, jobs)
            self.simple = not v.S["ext"] and not any(_rel_t1(y) is None or (y["t0"] or t) > t for y in jobs)
            self.simple = self.simple and not any(y.get("reclaim") and (_rel_t1(y) or _INF) <= t for y in v.own)
            self.busy = [y for y in jobs if not _C.is_hold(y["name"]) and not _C.idle_job(y)]
        self.reserve({**v.repairs, **v.reserved} if v.repairs else v.reserved)

    def _update_capacity(self, v, t, jobs):
        # 同一时刻追加放行只更新涉及的卡。跨事件回收、外占变化从准入快照重新取数。
        S = v._base_snap(t)
        if self.at != t or self.base is not S or self.starts and self.starts[-1] > t or self.exclusive_mask == self.physical_mask:
            self._capacity(S, jobs)
        elif self.dirty:
            self._refresh_cards(S, jobs)
        self.at, self.base = t, S
        self.dirty.clear()

    def _refresh_cards(self, S, jobs):
        changed = self.mask(self.dirty)
        cards = [c for c in S["cards"] if c["uuid"] in self.dirty]
        subset = dict(S, jobs=jobs, cards=cards, holds={}, gholds={})
        self.free_vram.update(_S.card_free(subset))
        self.max_free_vram = max(self.free_vram.values(), default=0)
        idle = self.mask("c%d" % i for i in _P.idle_gpu_cards(subset))
        self.idle = (self.idle & ~changed) | idle
        self._exclusive(jobs)

    def retime(self, y):
        self.line = None
        self.snapshots.clear()
        for u in y.get("gpus") or ():
            self.dirty.add(u)
            self.card_version[u] = self.card_version.get(u, 0) + 1

    def hold_stamp(self, hold):
        # 其他卡只改结束时间，不改变当前可用容量和这几张预约卡的排空时刻。
        return self.resource_version, self.policy_version, tuple(self.card_version[u] for u in hold["cards"])

    def release(self, u):
        version = self.card_version[u]
        prev = self.releases.get(u)
        if not prev or prev[0] != version:
            end = _last_release((y for y in self.busy if u in y["gpus"]), -_INF)
            self.releases[u] = version, end
            return end
        return prev[1]

    def floor(self, x, t):
        """独占必须等到在跑行退出。显存尾段回收不等于独占可用。"""
        mode = _P.effective_excl(x["ngpu"], x["excl"], x.get("share_gpu"))
        if mode == "host":
            return _last_release(self.busy, t)
        if mode != "gpu" or not x["ngpu"]:
            return t
        times = sorted(self.release(u) for u in self.bits)
        return times[x["ngpu"] - 1] if len(times) >= x["ngpu"] else _INF

    def _eligible(self, v, x):
        if x["dur"] is not None and (not _P._fin(x["dur"]) or x["dur"] <= 0):
            return False
        if (v.skip(x) or v.repairs or v.renew_resume or x.get("hold") or v.card_cap and not v._cc_ready
                or len(self.bits) != len(v.S["cards"])):
            return False
        return True

    def _complex(self, v, t):
        if self.starts and self.starts[-1] > t:
            return True
        return (any(y["t1"] is None or y.get("reclaim") and y["t1"] <= t for y in v.own)
                or any(y["t1"] is None for y in v.jobs))

    def window(self, v, x, t, limit):
        """返回可以试放的事件区间。未知结束和有依赖反馈的行保留原来的完整前瞻。"""
        if not self._eligible(v, x):
            return None
        if not x["excl"] and not v.reserved and not v.S["ext"] and not self._complex(v, t):
            line = self.timeline(v)
            start, stop = bisect_right(line, t), bisect_right(line, limit)
            if x["ngpu"] and x["dur"] is not None:
                while start < stop and not self._fits_memory(v, x, line[start], self.physical_mask):
                    start += 1
            return line[start:stop]
        self.prepare(v, t)
        if not self.simple:
            return None
        line = self.timeline(v)
        start = max(bisect_right(line, t), bisect_left(line, self.floor(x, t)))
        stop = bisect_right(line, limit)
        if v.reserved or not x["excl"]:
            while start < stop and not self.possible(v, x, line[start]):
                start += 1
        return line[start:stop]

    def possible(self, v, x, at):
        """只排除显存必不足或必被别人的留卡拦住的事件。"""
        if not x["ngpu"] or not _P._fin(x["dur"]) or x["dur"] <= 0:
            return True
        mask = self._available(v, x, at)
        if _P.effective_excl(x["ngpu"], x["excl"], x.get("share_gpu")) == "gpu":
            mask &= self.mask(u for u in self.bits if self.release(u) <= at)
        if bin(mask).count("1") < x["ngpu"]:
            return False
        if x["excl"]:
            return True
        return self._fits_memory(v, x, at, mask)

    def _available(self, v, x, at):
        # 预约界线只改变回填资格，不能凭空增加一次旧路径不存在的试放。
        if x["key"] not in v.reserved and (not self.boundaries or not _P.fits_before(at, x["dur"], self.boundaries[-1])):
            return self.physical_mask & ~self.reserved_mask
        mask = self.physical_mask
        for k, h in v.reserved.items():
            if k != x["key"] and not _P.fits_before(at, x["dur"], h["until"]):
                if "*" in h["cards"]:
                    return 0
                mask &= ~self.mask(h["cards"])
        return mask

    def _fits_memory(self, v, x, at, mask):
        S = v._base_snap(at)
        free = _S._free(dict(S, jobs=self.snapshot(v, at, None, (), True)))
        n = x["ngpu"]
        for c in S["cards"]:
            if mask & self.bits[c["uuid"]] and free[c["uuid"]] >= _S.card_need(x, c):
                n -= 1
                if not n:
                    return True
        return False

    def witness(self, v, x, at):
        """无截止和回填时，独占试放只依赖该点仍占资源的行，排空前的改期不影响它。"""
        if (not _P.effective_excl(x["ngpu"], x["excl"], x.get("share_gpu")) or v.reserved or v.S["cut"] or v.card_cap or v.ext_reg
                or x.get("per_host") or x.get("gang") or x.get("durk")):
            return None
        last = v.S["par_t"].get(x.get("lane"))
        if last is not None and at < last + _C.PAR_STEP_S:
            return None
        jobs = self.snapshot(v, at, None, ())
        live = tuple((y.get("_own_i"), y.get("_ea_i"), y["cpu"], y["ram"], y.get("vrel")) for y in jobs)
        return self.policy_version, self.hold_version, x["key"], x["project"], live


def index(room):
    return HostResIndex(room) if enabled.get() else None
