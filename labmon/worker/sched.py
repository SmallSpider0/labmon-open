"""worker 资源估计、时长估计、记账与准入（place / admit）、公平份额与 CPU 诊断。"""
import glob
import heapq
import json
import itertools
import math
import os
import re
import statistics
from typing import Optional, Union

from . import common as _C
from . import crash as _CR
from . import queue as _Q
from . import measure as _M
from . import keepalive as _K
from . import deps as _DP
from . import osutil as _OS
from . import ops as _OP
from . import pure as _P
from . import runtime as _RT
from .pure import _fin as _num_ok, fits_before, person_use
from .pure import card_share  # noqa: F401 — 供推演和包入口复用


def same_pool(row, pool):
    """旧状态缺键时沿用主机口径，显式空值只属于池外。旧快照和池内旧账过期后可删缺键回退。"""
    return (row.get("pool", pool) or None) == (pool or None)


def wait_gpu_projs(reqs):
    """提取待调度请求/等待项中参与 GPU 竞争的项目集合（非占位、未被 held/dep 挡住且 ngpu > 0 或 excl == "host"，#797）。
    Worker.is_contended、Worker.peer_wait_projs、Worker.write_status、forecast.simulate、FitHost.queue_block 与 admit 共用。"""
    out = set()
    for r in reqs or ():
        if not isinstance(r, dict):
            continue
        p = r.get("project") or (r["q"]["project"] if isinstance(r.get("q"), dict) else None)
        n = r.get("name")
        if r.get("joint") or (isinstance(r.get("q"), dict) and r["q"].get("joint")):
            continue
        if r.get("code") in _P.JOB_LIMIT_CODES or not p or not n or r.get("held") or r.get("dep") or r.get("hold") or _C.is_hold(n):
            continue
        if r.get("ngpu", 1) > 0 or r.get("excl") == "host":
            out.add(p)
    return out


def _person(own, project, cache):
    if cache is None:
        return _P.fair_person(own, project)
    if project not in cache:
        cache[project] = _P.fair_person(own, project)
    return cache[project]


def contended_from(pol, runs=(), wait_projs=(), now=None, *, charged_runs=False, people_cache=None):
    """竞争态唯一判定（#797；真放行 Worker.is_contended、推演 forecast.simulate、FitHost.queue_block 与 admit 共用）：
    口径内存在 >= 2 个不同人员键（pol["own"]，未写归 None）在跑非占位 GPU 任务或排队要非占位 GPU 卡时返回 True；
    真正 1 人独用（含单人多项目或未配置 owner）时为 False。
    - runs：在跑非占位 GPU 任务列表，元素为 (proj, cards[, t0, end, ...])（cards > 0 生效；传入 now 时跳过 end <= now 的已结束同行）；
    - wait_projs：排队要非占位 GPU 卡的项目集合（经 wait_gpu_projs 或 share.wait 提取）。"""
    own = pol.get("own") or {}
    people = {_P.fair_person(own, p) for p in wait_projs or () if p and _P.fair_chargeable(pol, p)}
    if len(people) >= 2:
        return True
    for row in runs or ():
        if isinstance(row, str):
            if row and _P.fair_chargeable(pol, row):
                people.add(_P.fair_person(own, row))
        elif isinstance(row, (list, tuple)) and len(row) >= 2 and row[0] and row[1] > 0:
            if now is not None and len(row) >= 4 and row[3] is not None and row[3] <= now:
                continue
            if len(row) >= 11:
                if row[8] is True and row[10] == pol.get("pool"):
                    people.add(row[9] or _P.fair_person(own, row[0]))
            elif charged_runs or _P.fair_chargeable(pol, row[0], legacy=True):
                people.add(_person(own, row[0], people_cache))
        if len(people) >= 2:
            return True
    return False


def charge_hours(cards, dur_min):
    """请求放行时先记的预计卡·时（Worker.prep 与 forecast.simulate 共用唯一实现，#797）：
    dur_min 为 None（无估时且无同类历史）时按保守默认时长 DEFAULT_CHARGE_MIN（30 分钟）充电，杜绝无估时单轮扫空全池；
    cards <= 0（纯 CPU / 占位任务）不充电，返回 0.0。"""
    c = float(cards or 0.0)
    if c <= 0.0:
        return 0.0
    d = _C.DEFAULT_CHARGE_MIN if dur_min is None else float(dur_min)
    return max(0.0, c * max(0.0, d) / 60.0)


def run_row(j, cards, end, now):
    """保留 share.run 的前五项，采过样的任务追加卡秒、积分截止与竞争卡秒。"""
    u = j.get("use") or {}
    cs = u.get("c_spans", j.get("c_spans")) or []
    row = (j.get("project"), cards, j["t0"] if "gpu_s" in u else round(j["t0"]), end, cs)
    if "gpu_s" in u or "fair_charge" in j:
        row += (_M.gpu_seconds(j, now, cards), now, u.get("c_gpu_s"))
    if "fair_charge" in j:
        row += (j["fair_charge"], j.get("fair_owner"), j.get("pool"), j.get("fair_epoch"), j.get("attempt_id") or j.get("fair_id"))
    return row


def fair_run(row, pol):
    """在积分入口完成旧行过滤与转让归属，物理快照保留原项目。"""
    if len(row) >= 11:
        if row[8] is not True:
            return None
        p = _P.fair_project(pol, row[0], row[9])
        return row if p == row[0] else (p,) + tuple(row[1:])
    return row if _P.fair_chargeable(pol, row[0], legacy=True) else None


def run_contended(row, local):
    """外池在跑行末尾附该源池的竞争态，本池使用调用方正在推演的状态。"""
    if isinstance(local, dict):
        return local.get(row[10] if len(row) >= 11 else None, False)
    return row[13] if len(row) > 13 and local is not None else local


def same_source(job, pol):
    """迁池或同名重建后旧运行仍占资源，只能在原代次参与竞争。"""
    return same_pool(job, pol.get("pool")) and job.get("fair_epoch") == pol.get("fair_epoch")


def same_scope(sh, pol):
    scope = pol.get("fair_scope") or {}
    epoch = (scope.get("epochs") or {}).get(pol.get("pool"), pol.get("fair_epoch"))
    return (same_pool(sh, pol.get("pool")) and (not scope or sh.get("pool") == pol.get("pool"))
            and sh.get("fair_scope") == pol.get("fair_scope")
            and sh.get("fair_epoch") == epoch)


def run_parts(row):
    """新在跑行拆成已计量段与预计段，后者才按瞬时卡数预记。旧四、五元组保持原义。"""
    if len(row) >= 9 and not row[8]:
        return
    p, n, a, b = row[:4]
    if len(row) >= 7:
        seconds, end = row[5:7]
        if end > a:
            yield p, seconds / (end - a), a, end
            a = end
    yield p, n, a, b


def _competition(spans, n, seconds):
    """竞争切片按竞争期卡秒折算，缺计量值的旧行沿用原卡数。"""
    valid = [(s[0], s[1]) for s in spans if isinstance(s, (tuple, list)) and len(s) == 2 and s[1] > s[0]]
    if seconds is not None and valid:
        n = seconds / sum(b - a for a, b in valid)
    return [(n, a, b) for a, b in valid]


def usage(rows, t, hl, base=None, default_min=0.0):
    """各项目衰减后的 GPU 用量（卡·时）：rows [(项目, 卡数, 开始, 结束[, …])]，t 之前跑的部分按半衰期 hl（秒）衰减；
    结束在 t 之后的（在跑的、刚放行的）把预计还要跑的整段照记（开跑先记一笔，免得几台主机同时偏向同一个项目）；
    结束为 None 的按 t + default_min × 60 预记未来段（缺省 0 只记已跑的，公平份额在跑任务传 DEFAULT_CHARGE_MIN，#797）。
    base 给了时在它（各项目已算好的用量，如 DecayAcc.value）上接着加。"""
    k, out = math.log(2) / hl, dict(base or {})
    for row in rows:
        for p, n, a, b in ((row,) if len(row) == 4 else run_parts(row)):
            if not p:
                continue
            b = t + default_min * 60.0 if b is None else b
            e = b if b < t else t
            past = (math.exp(-k * (t - e)) - math.exp(-k * (t - a))) / k if e > a else 0.0
            start = a if a > t else t
            out[p] = out.get(p, 0.0) + n * (past + (b - start if b > start else 0.0)) / 3600
    return out


def usage_cuse(runs, t, hl, base=None, contended: Optional[Union[bool, dict]] = False, default_min=0.0):
    """在跑任务的人层竞争期衰减 GPU 用量（卡·时，与 usage 共用唯一指数衰减公式，#797）：
    - runs 每条为 (项目, 卡数, 开始, 预计结束[, c_spans])：
      - 过去段（<= t）：带 c_spans 列表（新 worker，含 []）时逐段截断至 min(e, t) 积分；无 c_spans（旧 worker 4 元组）时兼容按 [a, min(t, b)] 自然衰减过渡；
      - 未来预计段（> t）：仅当全池此刻处于竞争态（contended=True）时预记 [max(a, t), b_eff]（b 为 None 按 default_min 兜底）；独用时不预记未来进人层。"""
    crows = []
    for row in runs:
        p, n, a, b = row[:4]
        if not p or (len(row) >= 9 and not row[8]):
            continue
        cs = row[4] if len(row) > 4 else None
        if isinstance(cs, list):
            avg = row[5] / (row[6] - a) if len(row) >= 7 and row[6] > a else n
            for rate, s, e in _competition(cs, avg, row[7] if len(row) >= 8 else None):
                if t > s:
                    crows.append((p, rate, s, min(e, t)))
        else:
            e = t if b is None else min(b, t)
            if e > a:
                crows.append((p, n, a, e))
        if run_contended(row, contended) and n:
            b_eff = t + default_min * 60.0 if b is None else b
            s_fut = max(a, t)
            if b_eff > s_fut:
                crows.append((p, n, s_fut, b_eff))
    return usage(crows, t, hl, base)


class DecayAcc:
    """usage 的增量版（份额里各主机跑完的那部分，#612；同时序库的增量聚合）：加入时已结束的行按 n·(e^{k(b−t0)} − e^{k(a−t0)}) 累加到各项目，
    取值时乘 e^{−k(t−t0)}/(k·3600)，与 usage 逐行算的一样；加入时还没结束的（主机时钟偏差）留在 late 里每次照 usage 算。
    参考时刻 t0 在 k·(t−t0) 超过 50 时挪到 t（各项目同乘一个因子），指数不溢出。
    window（秒）给了时只算结束在 t − window 之后的行。按到期时刻维护小顶堆，取值时扣除过期行，项目所有行过期后不再列出。"""

    def __init__(self, hl, t0, window=None):
        self.hl, self.k, self.t0, self.s, self.late = hl, math.log(2) / hl, t0, {}, []
        self.window, self.q, self.cnt, self.max_b = window, [], {}, 0.0
        self.raw_h, self.late_h = {}, 0.0

    def _w(self, n, a, b):
        return n * (math.exp(self.k * (b - self.t0)) - math.exp(self.k * (a - self.t0))) if b > a else 0.0

    def add(self, p, n, a, b, now, expires=None):
        # 单条记录可提前到期，积分仍用原始起止时间。
        if self.window is not None:
            expires = min(expires, b + self.window) if expires is not None else b + self.window
        if expires is not None and expires <= now:
            return
        if b > self.max_b:
            self.max_b = float(b)
        gh = n * (b - a) / 3600.0 if b > a else 0.0
        if b > now:
            self.late.append((expires, (p, n, a, b)))
            if gh > 0.0:
                self.late_h += gh
            return
        self.s[p] = self.s.get(p, 0.0) + self._w(n, a, b)
        self.cnt[p] = self.cnt.get(p, 0) + 1
        if gh > 0.0:
            self.raw_h[p] = self.raw_h.get(p, 0.0) + gh
        if expires is not None:
            heapq.heappush(self.q, (expires, p, n, a, b))

    def interval(self, rows, pt, t):
        """竞争期按原行序逐笔入账，同一事件区间共用指数差。只用于无过期窗口的推演账本。"""
        weight = self._w(1, pt, t)
        for row in rows:
            p, n, a, b = row[:4]
            if a > pt or b is not None and b < t:
                start, end = max(pt, a), t if b is None else min(t, b)
                if end > start:
                    self.add(p, n, start, end, t)
            else:
                self.s[p] = self.s.get(p, 0.) + n * weight
                self.cnt[p] = self.cnt.get(p, 0) + 1
                if n > 0:
                    self.raw_h[p] = self.raw_h.get(p, 0.) + n * (t - pt) / 3600.
                if t > self.max_b:
                    self.max_b = float(t)

    def sig(self):
        """份额历史变更的累计卡·时签名（免疫半衰期衰减，供 plan_key 套死区防短任务打穿，#877/#1595）。"""
        return (tuple(sorted((p, round(v, 4)) for p, v in self.raw_h.items() if v > 0.0)), round(self.late_h, 4))

    def value(self, t):
        if self.q or self.late:
            while self.q and self.q[0][0] <= t:
                _, p, n, a, b = heapq.heappop(self.q)
                self.s[p] -= self._w(n, a, b)
                self.cnt[p] -= 1
                gh = n * (b - a) / 3600.0 if b > a else 0.0
                if gh > 0.0:
                    self.raw_h[p] = max(0.0, self.raw_h.get(p, 0.0) - gh)
                if not self.cnt[p]:
                    del self.s[p], self.cnt[p]
                    self.raw_h.pop(p, None)
            n_late = len(self.late)
            self.late = [x for x in self.late if x[0] is None or x[0] > t]
            if len(self.late) != n_late:
                self.late_h = sum(n * (b - a) / 3600.0 for _, (_, n, a, b) in self.late if b > a)
        if self.k * (t - self.t0) > 50:
            f = math.exp(-self.k * (t - self.t0))
            self.s, self.t0 = {p: v * f for p, v in self.s.items()}, t
        f = math.exp(-self.k * (t - self.t0)) / (self.k * 3600)
        base = {p: v * f for p, v in self.s.items()}
        return usage((row for _, row in self.late), t, self.hl, base) if self.late else base


def cut_min(x):
    """place 认的任务 x 截止前的准入用的时长（分钟，已含余量；job_spec 的 cut）：不知道为 None。"""
    return x["cut"] if "cut" in x else x["dur"] and x["dur"] * _C.DUR_MARGIN


def acct_job(x, cs, t, t1, cap, cards=()):
    """开跑的（推演里）或留着资源的（成组成员，place）任务在快照 jobs 里的记账：显存按估计值记在选中的卡 cs 上（MB）、内存（GiB）、核数（cpu_give 封顶到该任务的上限）。
    t、t1 是开始与预计结束（不知道为 None）。simulate 的 launch、place 的成组留资源、fit 与调 par 提示（forecast.par_more）共用。"""
    excl = _P.effective_excl(x["ngpu"], x.get("excl"), x.get("share_gpu"))
    d = {"key": x["key"], "lane": x.get("lane") or x["key"], "name": x["name"], "project": x["project"], "t0": t, "t1": t1, "gpus": [c["uuid"] for c in cs],
         "vram": {c["uuid"]: x["vram"] * 1024 for c in cs}, "ram": x["ram"], "cpu": float(cpu_give(x["cpus"], cap, x["ngpu"], cards)),
         "excl": excl, "tag": x["tag"], "hold": x["hold"], "ngpu": x["ngpu"], "use": {}, "cards": x.get("cards", x["ngpu"])}
    if x.get("list_id"):
        d["list_id"] = x["list_id"]
    if x.get("scratch"):
        d["scratch"] = x["scratch"]
    u = x.get("util")
    if not x["hold"] and x["ngpu"] > 0 and _num_ok(u) and u > 0:
        d["util"] = float(u)
    if not x["hold"] and is_hint_src(x.get("ram_src")):
        d["ram_src"] = x["ram_src"]
    return d


def vram_kinds(r):
    """显存让出看的同类分档（与 estimate 同一套 hist_key）：同 tag 同名 › 同 tag › 同名，没有 tag 只看同名。"""
    return (["tag_name", "tag"] if r.get("tag") else []) + ["name"]


def _vram_tail_done(hist, r, resets=None):
    ix = hist_index(hist, resets, dur=True)
    for kind in vram_kinds(r):
        rows = [h for h in ix.rows(_C.hist_key(r, kind)) if h.get("v_back") is not None][-_C.VRAM_REL_HIST:]
        if rows:
            done = [h for h in rows if h.get("rc") == "0" and not h.get("requeued")]
            return done if (len(done) >= _C.VRAM_REL_N and not any(h["v_back"] for h in rows)) else None
    return None


def vram_tail_ok(hist, r):
    """运行中任务 r 离卡后能否让出显存（#582，Worker.vram_release 用）。"""
    return _vram_tail_done(hist, r) is not None


def vram_tail_min(hist, r, resets=None):
    """满足 vram_tail_ok 时的保守纯 CPU 尾段下界（分钟，#920）。"""
    done = _vram_tail_done(hist, r, resets)
    if not done:
        return None
    ts = [float(h["v_tail"]) for h in done if _num_ok(h.get("v_tail"))]
    return min(ts) if len(ts) == len(done) and ts and min(ts) > _C.VRAM_REL_S / 60.0 + 1e-6 else None


_UTIL_UNSET = object()


class _CardJobs(list):
    """只供一次资源快照读取。拼接留卡、替换任务后自动回到普通列表。"""

    free_vram: Optional[tuple] = None
    full: set

    peak: float

    def available(self, S, ram, cpu):
        if not hasattr(self, "exclusive"):
            self.exclusive = any(y["excl"] for y in self)
            self.ram, self.cpu = ram_free(S), cpu_free(S)
        return (not self.exclusive and (self.ram is None or ram + S["margin"] <= self.ram)
                and (self.cpu is None or cpu <= 0 or cpu <= self.cpu + 1e-6))

    @property
    def tag_counts(self):
        counts = {}
        for y in self:
            if not y.get("hold"):
                tag = y.get("tag")
                counts[tag] = counts.get(tag, 0) + 1
        return counts

    def loads(self):
        if not hasattr(self, "util_by_gpu"):
            loads = {}
            for y in self:
                util = y.get("util")
                if not util or y.get("hold") or y.get("vrel"):
                    continue
                value = float(util) if _num_ok(util) and util > 0 else 0.
                cards = y.get("gpus") or ()
                for u in cards if len(cards) < 2 else dict.fromkeys(cards):
                    loads[u] = loads.get(u, 0.) + value
            self.util_by_gpu = loads
        return self.util_by_gpu


def card_util_load(jobs, u):
    """卡 u 上当前活跃非占位 GPU 任务（未 vrel 离卡）的单跑利用率之和（%，#920）。"""
    if isinstance(jobs, _CardJobs):
        return jobs.loads().get(u, 0.)
    return _load(j for j in jobs if not j.get("hold") and not j.get("vrel") and u in (j.get("gpus") or ()))


def _load(rows):
    return sum(float(j["util"]) for j in rows if _num_ok(j.get("util")) and j["util"] > 0)


def card_util_full(jobs, u, *, live_util=_UTIL_UNSET, was_full=False, init_n=0):
    """卡 u 算力吃满（UTIL_FULL）唯一判定（local_cards 与推演共用，#920）：
    init_n > 0 时仅当 t0 实测满载的初始占卡集合尚未缩减（全员仍在卡未 vrel）维持初始满载保护，
    一旦有任一初始任务退出或离卡立即回落到活跃任务单跑利用率之和统一重判。"""
    if live_util is not _UTIL_UNSET:
        return _M.util_full(was_full, live_util)
    if isinstance(jobs, _CardJobs):
        loads = jobs.loads()
        if init_n > 0 and _initial(jobs, u) >= init_n:
            return True
        return u in loads and _M.util_full(False, loads[u])
    return _util_full(jobs, u, init_n)


def _initial(jobs, u):
    return sum(1 for j in jobs if j.get("_uf_init") and not j.get("hold") and not j.get("vrel") and u in (j.get("gpus") or ()))


def _util_full(jobs, u, init_n):
    if init_n > 0 and _initial(jobs, u) >= init_n:
        return True
    return any(not j.get("hold") and not j.get("vrel") and u in (j.get("gpus") or ()) for j in jobs) and _M.util_full(False, card_util_load(jobs, u))


def _vram_release_blocked(kind, mb):
    """真放行和推演都不能提前让出未核实的显存，含低于底噪门槛的不可测卡。"""
    return kind in _P.UNVERIFIED_VRAM or (mb or 0.0) >= _C.UNACCT_VRAM_MB


def job_reclaim_events(j, now, S, *, live_ram=None, vrel_ok=False, tail_min=None, end_t=None, is_new=False):
    """推演稳态回收事件 [[ev_t, kind, val], ...]（复用 cpu_warm/ram_acct/vram_release，#920）。"""
    if not isinstance(j, dict) or j.get("hold") or _C.is_hold(j.get("name")):
        return []
    evs, u = [], j.get("use") or {}
    ok_t = lambda et: et > now + 1e-9 and (end_t is None or et < end_t - 1e-6)
    if not is_new and float(j.get("cpu") or 0.0) > 1.0 and not cpu_warm(u) and u.get("pks") and _num_ok(u.get("pk0")):
        t_c = float(u["pk0"]) + _C.CPU_WARM_S
        pks = [float(x[1]) for x in u["pks"] if isinstance(x, (list, tuple)) and len(x) >= 2 and _num_ok(x[1])]
        if pks and ok_t(t_c):
            nc = max(1.0, round(max(pks + ([float(u["cores"])] if _num_ok(u.get("cores")) else [])), 2))
            if float(j["cpu"]) - nc >= 0.5:
                evs.append([t_c, "cpu", nc])
    mem_s = {"oom_kill": S.get("oom_kill")} if S.get("oom_kill") is not None else None
    lim, anon = S.get("limit"), S.get("mem_anon")
    if (not S.get("ram_shrink_off") and not S.get("ram_oom_cool") and not S.get("kept") and not S.get("guest") and not ram_in_oom_cool(S, now)
            and _num_ok(lim) and float(lim) > 0 and _num_ok(anon) and float(anon) / float(lim) < _C.RAM_SHRINK_STOP - 1e-9
            and not j.get("ram_shrunk") and ram_job_can_shrink(j, mem_s)):
        jram = float(j.get("ram") or 0.0)
        if not is_new and not u.get("sus_on") and _num_ok(u.get("ram_peak")) and _num_ok(u.get("ram_pk0")) and _num_ok(u.get("ram_peak_t")):
            cur_r = float(u.get("ram") or 0.0)
            tgt = ram_shrink_target(jram, max(float(u["ram_peak"]), cur_r))
            sus = max(0.0, float(u.get("sus_s") or 0.0)) if _num_ok(u.get("sus_s")) else 0.0
            if _num_ok(j.get("t0")):
                sus = min(max(0.0, now - float(j["t0"])), sus)
            t_r = max(float(u["ram_pk0"]) + sus + _C.RAM_SHRINK_WARM_S, float(u["ram_peak_t"]) + _C.RAM_STABLE_S)
            if jram - tgt >= _C.RAM_SHRINK_MIN_DROP_GB - 1e-9 and tgt >= cur_r and ok_t(t_r):
                evs.append([t_r, "ram", tgt])
        elif is_new and live_ram and j.get("project") and j.get("name"):
            pk = live_ram.get(_C.hist_key(j, "tag_name" if j.get("tag") else "name"))
            if _num_ok(pk):
                tgt, t_r = ram_shrink_target(jram, float(pk)), float(now) + _C.RAM_SHRINK_WARM_S
                if jram - tgt >= _C.RAM_SHRINK_MIN_DROP_GB - 1e-9 and ok_t(t_r):
                    evs.append([t_r, "ram", tgt])
    gs = j.get("gpus") or ()
    if (not u.get("vram_estimated") and not j.get("vrel") and not j.get("excl") and not S.get("kept") and not S.get("guest") and str(S.get("os") or "").lower() != "windows"
            and len(gs) == 1 and float((j.get("vram") or {}).get(gs[0], 0.0)) > 0.0):
        c0 = next((c for c in S.get("cards") or () if c["uuid"] == gs[0]), None)
        if (c0 is not None and c0.get("backend") != "mps" and gs[0] not in (S.get("unacct") or ())
                and not c0.get("unacct_busy") and not _vram_release_blocked(c0.get("unacct_kind"), c0.get("unacct_mb"))):
            if not is_new and _num_ok(u.get("v_off")):
                if vrel_ok and ok_t(float(u["v_off"]) + _C.VRAM_REL_S):
                    evs.append([float(u["v_off"]) + _C.VRAM_REL_S, "vram", 0.0])
            elif _num_ok(tail_min) and float(tail_min) > _C.VRAM_REL_S / 60.0 + 1e-6 and _num_ok(end_t):
                vs = float(tail_min) * 60.0 - _C.VRAM_REL_S
                if ok_t(float(end_t) - vs):
                    evs.append([float(end_t) - vs, "vram", 0.0])
                    j["_vtail_s"] = vs
    evs.sort(key=lambda x: x[0])
    return evs


def apply_reclaims(jobs, t):
    """原地应用 <= t 的稳态回收事件，返回 (有变动, 释放显存卡集)（#920）。"""
    ch, vrs = False, set()
    for y in jobs:
        recs = y.get("reclaim")
        if not recs:
            continue
        left = []
        for ev in recs:
            et, kd, val = ev[0], ev[1], ev[2]
            if et <= t + 1e-9:
                ch = True
                if kd == "cpu" and float(y.get("cpu") or 0.0) > val:
                    y["cpu"] = float(val)
                elif kd == "ram" and float(y.get("ram") or 0.0) > val:
                    y["ram"], y["ram_shrunk"] = float(val), True
                elif kd == "vram":
                    if y.get("vram"):
                        y["vram"] = {u: 0.0 for u in y["vram"]}
                    y["vrel"] = float(et)
                    vrs.update(y.get("gpus") or ())
            else:
                left.append(ev)
        if len(left) != len(recs):
            y["reclaim"] = left
    return ch, vrs


def reclaimed_job(y, t):
    """时刻 t 应用稳态回收后的只读视图（无到期事件零拷贝，#920）。"""
    recs = y.get("reclaim")
    if not recs or not any(ev[0] <= t + 1e-9 for ev in recs):
        return y
    y2 = dict(y, vram=dict(y["vram"])) if y.get("vram") else dict(y)
    apply_reclaims([y2], t)
    return y2


def need_mb(vram_gib):
    """一张卡上要有这么多空闲显存（MB）才放：估计值另留 1 GiB。准入、推演、放不下的判断与 fit 共用这一处。"""
    return (vram_gib + 1) * 1024


def card_fit(totals, count, floor):
    return sum(1 for v in totals if v and (not floor or v >= need_mb(floor))) >= count


def _card_cap(c):
    """单张卡的有效显存上限（MB）：配置了 vram_quota_gb（vram_cap）时取 min(total, vram_cap)，card_need 与 nofit 共用。"""
    vcap = c.get("vram_cap")
    if vcap and c["total"]:
        return min(c["total"], vcap)
    return vcap or c["total"]


def is_hint_src(src):
    """资源估计来源是否属于清单提示值（含无自身 tag_name 精确历史时触发粗粒度保守保护的提示值，#785）。
    card_need、ram_need、cpu_need、ram_acct、ram_held、ram_fit、FitHost.open、par_more 与 cpu_fit 共用这一唯一判定入口。"""
    return bool(src) and (src == "提示值" or src.startswith("提示值（"))


def is_ram_hint_guard(src):
    """内存来源是否命中跨模型粗粒度历史保守保护（_hint_guard_hit，#785/#873）。"""
    return bool(src) and src.startswith("提示值（")


from .measure import ram_shrink_gate_step  # 唯一实现在 measure.py，复出保持 sched.ram_shrink_gate_step 口径（#873）


def ram_warm(u, now=None, *, t0=None):
    """运行中任务内存峰值是否已过稳定观察期（ram_acct/ram_fit/live_ram_peaks 共用，#873）：
    非挂起、扣除 SIGSTOP 有效观察满 RAM_SHRINK_WARM_S 且近 RAM_STABLE_S 未显著攀升。"""
    if not isinstance(u, dict) or u.get("sus_on"):
        return False
    pk, pk0, pkt = u.get("ram_peak"), u.get("ram_pk0"), u.get("ram_peak_t")
    t = u.get("t") if now is None else now
    if pk is None or pk0 is None or pkt is None or t is None:
        return False
    t = float(t)
    sus = max(0.0, float(u.get("sus_s") or 0.0))
    if t0 is not None:
        sus = min(max(0.0, t - float(t0)), sus)
    return (t - float(pk0) - sus >= _C.RAM_SHRINK_WARM_S - 1e-9
            and t - float(pkt) >= _C.RAM_STABLE_S - 1e-9)


def ram_in_oom_cool(room, now=None):
    """主机是否正处于容器 OOM 6 小时禁缩冷却期的唯一判定（#873）。"""
    if not isinstance(room, dict):
        return False
    if room.get("ram_shrink_off") == "近期容器 OOM 冷却中":
        return True
    ou = room.get("ram_oom_until")
    if _num_ok(ou):
        return ou > 0 if now is None else (_num_ok(now) and float(ou) > float(now))
    return False


def ram_job_oom_locked(j, mem=None):
    """单任务是否因本次运行期间容器 OOM 永久禁缩（#873）。"""
    if not isinstance(j, dict):
        return False
    if j.get("ram_no_shrink"):
        return True
    oom_now, oom0 = (mem.get("oom_kill") if isinstance(mem, dict) else None), j.get("oom0")
    return _num_ok(oom_now) and _num_ok(oom0) and oom_now > oom0


def ram_job_can_shrink(j, mem=None):
    """单任务手写 ram= 可收缩资格唯一判定（#873，ram_acct / ram_held / shared_room / ram_fit 共用）：
    非占位、声明内存 > 0、来源为手写提示（is_hint_src），且未因本次运行期间容器 OOM 永久禁缩（ram_job_oom_locked）。"""
    if not isinstance(j, dict) or _is_hold_req(j):
        return False
    e = j.get("est") if isinstance(j.get("est"), dict) else {}
    ram_val = float(e["ram"]) if e.get("ram") is not None else float(j.get("ram") or 0.0)
    ram_src = j.get("ram_src") if "ram_src" in j else e.get("ram_src")
    if ram_val <= 0.0 or not is_hint_src(ram_src):
        return False
    return not ram_job_oom_locked(j, mem)


def ram_shrink_target(est_ram, peak):
    """运行中手写 ram= 保守收缩目标 GiB 唯一公式（#873，ram_acct 与 ram_held 共用）。"""
    return round(max(float(peak) * _C.RAM_SHRINK_MULT + _C.RAM_SHRINK_PAD_GB,
                     _C.RAM_SHRINK_MIN_GB,
                     float(est_ram) * _C.RAM_SHRINK_FLOOR_FRAC), 2)


def ram_acct(j, mem=None, now=None, *, allow_shrink=True):
    """运行中任务内存记账唯一实现（#873，Worker.acct 调用）：返回 (记账 GiB, 收缩摘要或 None)。
    默认保守口径 max(est.ram, use.ram)；手写 ram= 提示满足全部 7 道防 OOM 护栏时按单调峰值有界保守收缩。"""
    e, u = j.get("est") or {}, j.get("use") or {}
    est_ram, cur_ram = float(e.get("ram") or 0.0), float(u.get("ram") or 0.0)
    base = max(est_ram, cur_ram)
    if not allow_shrink or not ram_job_can_shrink(j, mem):
        return base, None
    if not isinstance(mem, dict):
        return base, None
    lim, anon = mem.get("limit"), mem.get("anon")
    if not (_num_ok(lim) and lim > 0 and _num_ok(anon)) or float(anon) / float(lim) >= _C.RAM_SHRINK_STOP - 1e-9:
        return base, None
    if not ram_warm(u, now, t0=j.get("t0")):
        return base, None
    pk = max(float(u["ram_peak"]), cur_ram)
    target = ram_shrink_target(est_ram, pk)
    if est_ram - target < _C.RAM_SHRINK_MIN_DROP_GB - 1e-9 or target < cur_ram:
        return base, None
    return target, {"from": round(est_ram, 2), "to": target, "peak": round(pk, 2)}


def ram_held(S, room_gib, req_gib):
    """内存记账不够时识别假性等内存（place 用）：返回 (code, held 说明)。
    物理水位 < RAM_SHRINK_STOP 且未禁缩时，加回在跑尚未收缩且具备收缩资格（ram_job_can_shrink）手写 ram= 的潜在水分即可放行返 ram_est，否则 ram。"""
    if S.get("ram_shrink_off"):
        return "ram", ""
    lim, anon = S.get("limit"), S.get("mem_anon")
    if not (_num_ok(lim) and lim > 0 and _num_ok(anon) and float(anon) / float(lim) < _C.RAM_SHRINK_STOP - 1e-9):
        return "ram", ""
    mem_s = {"oom_kill": S.get("oom_kill")} if S.get("oom_kill") is not None else None
    over, spare = [], 0.0
    for j in S.get("jobs") or ():
        if j.get("ram_shrunk") or not ram_job_can_shrink(j, mem_s):
            continue
        u = j.get("use") or {}
        if u.get("ram_peak") is None and u.get("ram") is None:
            continue
        pk = max(float(u.get("ram_peak") or 0.0), float(u.get("ram") or 0.0))
        jram = float(j["ram"])
        target = ram_shrink_target(jram, pk)
        drop = jram - target
        if drop >= _C.RAM_SHRINK_MIN_DROP_GB - 1e-9:
            over.append((jram, pk))
            spare += drop
    if not over or room_gib + spare < req_gib - 1e-6:
        return "ram", ""
    held = ("；实际物理内存充裕，是在跑的 %d 个手写 ram= 任务记账共 %.0f GiB（实测峰值共 %.1f GiB），"
            "稳定满 %d 分钟后将按实测安全收缩" % (len(over), sum(x[0] for x in over), sum(x[1] for x in over), _C.RAM_SHRINK_WARM_S // 60))
    return "ram_est", held


def live_ram_peaks(running, peer_st=None, pol=None, now=None, *, mem=None, skip_local=False):
    """提取本机与同份额口径新鲜同伴状态中满稳定观察期任务的实测内存峰值 {变体键: 最大峰值 GiB}（#873）。
    自动排除因容器 OOM 永久禁缩的单任务（ram_job_oom_locked）及正处于 OOM 冷却期的主机，防止失真峰值误导内存回收预测。"""
    out = {}

    def _collect(jobs, t_ref, m_ref):
        for j in jobs or ():
            if not isinstance(j, dict) or _is_hold_req(j) or not j.get("project") or not j.get("name"):
                continue
            if ram_job_oom_locked(j, m_ref):
                continue
            u = j.get("use") or {}
            if not ram_warm(u, t_ref, t0=j.get("t0")):
                continue
            pk = max(float(u["ram_peak"]), float(u.get("ram") or 0.0))
            vk = _C.hist_key(j, "tag_name" if j.get("tag") else "name")
            if vk not in out or pk > out[vk]:
                out[vk] = pk

    if not skip_local:
        _collect(running, now, mem)
    sc = (pol or {}).get("pool_hosts")
    sc_set = None if sc is None else set(sc)
    for h, st in (peer_st or {}).items():
        if sc_set is not None and h not in sc_set:
            continue
        if isinstance(st, dict):
            if ram_in_oom_cool(st.get("room"), st.get("t")):
                continue
            pmem = (st.get("info") or {}).get("mem") if isinstance(st.get("info"), dict) else None
            _collect(st.get("running"), None, pmem)
    return out


def ram_fit(j, now=None, *, hist_peak=None, mem=None, oom_cool=False):
    """运行中手写 ram= 虚高检测（#873，对标 cpu_fit）：满 30 分钟稳定且峰 <= ram*0.5、差 >= 4 GiB 返 {peak, ram, sug}。
    容器处于 OOM 冷却或该任务因本次运行经历过容器 OOM 永久禁缩（ram_job_can_shrink 为 False）时抑制误导性降额建议。"""
    u, e = j.get("use") or {}, j.get("est")
    if oom_cool or not e or not ram_job_can_shrink(j, mem):
        return None
    est_ram = float(e.get("ram") or 0.0)
    if est_ram <= 0.0 or not ram_warm(u, now, t0=j.get("t0")):
        return None
    pk = max(float(u["ram_peak"]), float(u.get("ram") or 0.0))
    eff_pk = max(pk, float(hist_peak)) if hist_peak is not None else pk
    if eff_pk <= est_ram * _C.RAM_HIGH_FRAC + 1e-9 and est_ram - eff_pk >= _C.RAM_SHRINK_MIN_DROP_GB - 1e-9:
        sug = max(1, int(math.ceil(pk * 1.25 + 1.0)))
        if sug < est_ram:
            return {"peak": round(pk, 2), "ram": round(est_ram, 2), "sug": sug}
    return None


def vram_fit(j, now, *, hist=(), resets=None):
    """只提醒仍影响占用或联合准入的手写单卡显存，不改记账。"""
    u, e = j.get("use") or {}, j.get("est") or {}
    cards, hint = j.get("gpus") or (), j.get("vram") or 0
    if (j.get("kind") != "queue" or j.get("ext") or job_ngpu(j) != 1 or len(cards) != 1
            or j.get("excl") in ("gpu", "host") or j.get("vrel") or not hint
            or str(cards[0]).startswith("mps-") or u.get("vram_estimated") or u.get("sus_on")
            or not u.get("vram") or u.get("vram_pk0") is None or u.get("vram_peak_t") is None
            or now - u["t"] > _C.STATUS_STALE_S
            or now - u["vram_pk0"] < _C.VRAM_FIT_WARM_S or now - u["vram_peak_t"] < _C.VRAM_STABLE_S):
        return None
    joint = (j.get("q") or {}).get("joint") or j.get("joint")
    if not (is_hint_src(e.get("src")) and e.get("vram") == hint) and not (joint and hint > e.get("vram", 0)):
        return None
    peak = _peak_val(u, "vram_peak")
    limit = min(hint * _C.VRAM_HIGH_FRAC, hint - _C.VRAM_HIGH_GAP_GB)
    if not peak or peak > limit:
        return None
    if hist:
        ix = hist_index(hist, resets)
        _, _, vpeak, floor, _, _ = _resource_history(ix, _resource_keys(j, queue=False), j, tuning=True)
        if floor["vram"][0]:
            return None
        if vpeak:
            peak = max(peak, max(_peak_val(h, "vram_peak") for h in vpeak[1]))
            if peak > limit:
                return None
    out = {"peak": round(peak, 2), "vram": hint}
    util = u.get("util_mean")
    if _P.solo_gpu(u) and isinstance(util, (int, float)) and not isinstance(util, bool) and _num_ok(util) and 0 <= util < 20:
        out["util_mean"] = util
    return out


def _hint_guard_hit(r, kind, hist_val, hint_val, min_diff):
    """是否触发跨模型粗粒度历史保守保护（#785）：仅当任务声明了 tag、无自身 tag_name 精确历史而回退到粗粒度历史档（tag / name），
    且清单显式申报的提示值显著高于旧历史估算值（hint >= HINT_GUARD_MULT * hist 且 hint - hist >= min_diff）时生效。
    无 tag 任务以 name 档为最细粒度自身历史，不触发（避免无法收敛）；跑出首条自身实测即命中 tag_name 档，自动切回实测。"""
    return (bool(r.get("tag")) and kind in ("tag", "name") and hint_val > 0
            and hint_val >= hist_val * _C.HINT_GUARD_MULT - 1e-9
            and hint_val - hist_val >= min_diff - 1e-9)


def _card_avail_cap(c):
    """卡 c 扣除停不掉保活、软配额 vram_cap 与给对方预留 keep 后的可用显存上限（MB，card_need 与 _place_pick_excl_gpu 唯一实现，#922）：
    既尊重 sim_snapshot 写入 c['total'] 的 vram_cap / ka_stuck 扣减，又按物理总显存 hw_total 扣 keep，杜绝 vram_cap + keep 双重扣减。"""
    cap_tot = _card_cap(c)
    if not cap_tot:
        return 0.0
    hw = float(c.get("hw_total") if c.get("hw_total") is not None else (c.get("total") or 0.0))
    return max(0.0, min(cap_tot, hw - float(c.get("keep") or 0.0)))


def card_need(x, c):
    """请求 x 在卡 c 上要有多少空闲显存（MB）才放（place、nofit 用）：need_mb；按历史估的（不是清单写的提示值）超过这张卡腾空后能给的
    （物理总显存 − 给对方留的与配额取小 − 1 GiB，1 GiB 盖过驱动保留的几百 MB），按整卡算：卡上没有别的任务就放，不因为 ×1.1 的余量永远排不上
    （一次 OOM 的峰值就是整张卡）；配置没改的会再 OOM 一次、记失败。运行中的记账照估计值（整卡以上），这张卡上不再放别的。"""
    # 仅推演快照持有。外部占用回落可改静态上限，动态 free 仍由准入逐次比较。
    cache = c.get("_need_cache")
    if cache is not None:
        key = (x["vram"], x.get("vram_floor"), x["src"], c["total"], c.get("hw_total"), c.get("vram_cap"), c.get("keep"))
        if key in cache:
            return cache[key]
    n = need_mb(x["vram"])
    avail = _card_avail_cap(c)
    need = n if is_hint_src(x["src"]) or not avail else min(n, avail - 1024)
    if x.get("vram_floor"):
        need = max(need, need_mb(x["vram_floor"]))
    if cache is not None:
        cache[key] = need
    return need


def ram_need(x, S):
    """请求 x 放行要记多少内存（GiB）与原因里写的来源（place、nofit、fit 用；与 card_need、cpu_need 同理）：estimate 给的 ram；
    按历史估的（不是清单写的 ram=，含 OOM 后的下限）超过 labmon 全停时能给的减去余量（room − margin）时按这整份算：labmon 别的任务都没在跑就放，
    不因为翻倍后比容器还大永远“放不下”（#62）；来源里写明估计与封顶后的量。运行中的记账照估计值，跑着时不再放别的。读不到上限、整份不到 0 时不封顶。"""
    n, src = x["ram"], x["ram_src"]
    if is_hint_src(src) or S["room"] is None:
        return n, src
    m = S["room"] - S["margin"]
    return (n, src) if n <= m or m <= 0 else (m, "%s；估计 %.1f GiB，封顶为 %.1f GiB（labmon 全停时能给的减去余量）" % (src, n, m))


def ram_margin(limit_gib):
    """放行时内存另留的余量（GiB）：64 GiB 及以上为上限的 5% 且至少 8 GiB；小于 64 GiB 的机器按上限 12.5%（封顶 8、保底 1 GiB，16 GiB→2、32 GiB→4）。"""
    if limit_gib < 64.0:
        return min(8.0, max(1.0, 0.125 * limit_gib))
    return max(8.0, 0.05 * limit_gib)


def busy_cards(S):
    """快照里有别的任务的卡 {UUID}：labmon 在跑的（占位任务不算）与唯一外部占卡集合 pure.ext_busy_cards(S)（旧 gpu_queue.sh、外部 GPU 进程、
    外部显存/未归因占卡与推演快照保留的 ext_busy，#922）。估计只有提示值（没有实测）的 GPU 行只放不在这里面的卡、不与别的任务同卡：
    fit 开车道与调 par 提示（forecast.par_more）同一口径。"""
    return ({u for j in S["jobs"] if not j["hold"] for u in j["gpus"]}
            | {g["uuid"] for g in S.get("gp") or () if g.get("uuid") and g.get("owner") != "keepalive"}
            | _P.ext_busy_cards(S))


def solo_cards(S, x, hint, allowed, solo):
    """估计只有提示值（没有实测，hint）的行与别的任务双向隔离（fit 开车道与调 par 提示（forecast.par_more）共用，#671 PR3）：
    要卡的：hint 行只放空卡（busy_cards 之外）；谁都不放到这一次已分给 hint 行的卡上（solo {UUID: 任务名}，solo_note 记）；
    不用卡的 hint 行只在这台没有 labmon 任务时放；这一次已有不用卡的 hint 行占了整台（solo 的 "" 键）就什么都不再放。
    提示值可能远小于真用量，按它把几行叠到一张卡（或一台）上，真跑起来会爆显存、内存。返回这一行能用的卡号（None 不限、[] 放不了）。"""
    if "" in solo:
        return []
    if x["ngpu"] > 0:
        busy = busy_cards(S) if hint else ()
        return [c["i"] for c in S["cards"] if (allowed is None or c["i"] in allowed) and c["uuid"] not in solo and c["uuid"] not in busy]
    return [] if hint and any(not j["hold"] for j in S["jobs"]) else allowed


def solo_note(solo, x, cs, name):
    """solo_cards 的另一半：把这一次分给只有提示值的行 x 的卡（不用卡的记整台，"" 键）记进 solo。"""
    if x["ngpu"] > 0:
        solo.update({c["uuid"]: name for c in cs})
    else:
        solo[""] = name


def _merge_unseen_vram(u, jobs, gap, guest):
    """把已含在物理占用里的显存并入本轮任务记账，返回可加回卡容量的 MiB。
    声明中尚未实测的部分抵掉一次差额。超出部分随预计最晚结束的任务释放，只改快照，不写实测。"""
    if gap <= 0:
        return 0.0
    pending = sum(j["vram"][u] - (j["use"].get("vram_by") or {}).get(u, 0.0) for j in jobs)
    # 借用机仅给刚启动的任务保留原推演回补，等额增加记账，不扩大当前准入余量。
    if guest:
        gap = min(gap, pending)
    extra = gap if guest else gap - pending
    if extra > 0:
        last = max(jobs, key=lambda j: j["t1"] or float("inf"))
        last["vram"][u] += extra
    return gap


def _free(S):
    """快照里各卡此刻还能给新任务的显存 {UUID: MB}：卡的 free 减去在跑任务的记账。"""
    jobs, cards = S["jobs"], S["cards"]
    if isinstance(jobs, _CardJobs) and jobs.free_vram and jobs.free_vram[0] is cards:
        return jobs.free_vram[1]
    out = {c["uuid"]: c["free"] for c in cards}
    for j in jobs:
        for u, mb in j["vram"].items():
            if u in out:
                out[u] -= mb
    if isinstance(jobs, _CardJobs):
        jobs.free_vram = cards, out
        jobs.peak = max(out.values(), default=0)
    return out


def card_free(S):
    free = _free(S)
    return free.copy() if isinstance(S["jobs"], _CardJobs) else free


def ram_free(S):
    """快照里容器内存还能给新任务多少（GiB）：labmon 任务全停时的余量减去在跑任务的记账；读不到上限为 None。"""
    return None if S["room"] is None else S["room"] - sum(j["ram"] for j in S["jobs"])


def job_ngpu(j):
    """任务或请求用几张 GPU（占位任务为 0）：优先读显式 ngpu；否则有 gpus 字段时按其长度认；都没写时按默认 1 张 GPU。"""
    if j.get("hold") or _C.is_hold(j.get("name")):
        return 0
    if "ngpu" in j and j["ngpu"] is not None:
        return int(j["ngpu"])
    if "gpus" in j and j["gpus"] is not None:
        return len(j["gpus"])
    return 1


def snap_ngpus(S):
    """快照对应主机的实际 GPU 卡数（#225）：优先读 S["ngpus"]（即使本轮全纯 CPU 请求未查显存使 S["cards"] 为空，仍保留主机 GPU 数），
    未写时回退 len(S["cards"])。"""
    n = S.get("ngpus")
    return len(S.get("cards") or ()) if n is None else int(n)


def gpu_cpu_reserve(cards, cap):
    """有 GPU 的主机为 GPU 任务预留的保底 CPU 核数（真放行、推演、fit、开跑导出与记账共用，#225）：
    无 CPU 配额或无 GPU（cards 为空或 0）为 0；有卡为 min(max(2, 卡数 × 2), cap // 4)。"""
    if cap is None or cap <= 0:
        return 0
    n = cards if isinstance(cards, int) else len(cards or ())
    return min(max(_C.GPU_CPU_RESERVE_PER_CARD, n * _C.GPU_CPU_RESERVE_PER_CARD), cap // _C.GPU_CPU_RESERVE_DIV) if n > 0 else 0


def cpu_limit(cap, ngpu=1, cards=()):
    """任务在这台主机上的 CPU 核数封顶上限（#225）：没设配额为 None；GPU 任务（ngpu > 0）取配额上限 cap；
    纯 CPU 任务（ngpu == 0）在有 GPU 的主机上扣掉 GPU 保底核数（gpu_cpu_reserve），至少为 1。"""
    if cap is None:
        return None
    if (ngpu or 0) > 0:
        return cap
    return max(1, cap - gpu_cpu_reserve(cards, cap))


def cpu_only_nice(ngpu, cards, hold=False):
    """GPU 主机上启动非占位纯 CPU 任务时的 nice 增量（清单 Worker.start 与单元 Worker.grant / slot_main 共用，#225）：
    有 GPU 且不用卡返回 CPU_ONLY_NICE（10）；无 GPU 机、GPU 任务与占位任务返回 0。"""
    if hold or (ngpu or 0) > 0:
        return 0
    n = cards if isinstance(cards, int) else len(cards or ())
    return _C.CPU_ONLY_NICE if n > 0 else 0


def cpu_free(S):
    """快照里还能给新任务多少核（同 ram_free）：labmon 任务全停时还能给的（cpu_room）减去在跑任务的记账；读不到配额为 None（不记 CPU）。"""
    return None if S["cpu_room"] is None else S["cpu_room"] - sum(j["cpu"] for j in S["jobs"])


def cpu_room_for(x, S):
    """labmon 全停时能给请求 x 的核数（nofit、cpu_need 共用，#225）：读不到配额为 None；
    GPU 任务取 S["cpu_room"]；纯 CPU 任务在有 GPU 的主机上扣除 GPU 保底核数（gpu_cpu_reserve）。"""
    if S["cpu_room"] is None:
        return None
    if job_ngpu(x) > 0:
        return S["cpu_room"]
    return S["cpu_room"] - gpu_cpu_reserve(snap_ngpus(S), S["cpu_cap"])


def needs_cpu_yield(x):
    """纯 CPU 整机任务不能与后排 GPU 同跑，只扣静态保底。"""
    ngpu = job_ngpu(x)
    return not ngpu and not _is_hold_req(x) and _P.effective_excl(ngpu, x.get("excl"), x.get("share_gpu")) != "host"


def _cpu_yield_reserve(x, S):
    return max(0.0, float(S.get("gpu_cpu_dyn") or 0.0)) if needs_cpu_yield(x) else 0.0


def cpu_free_for(x, S):
    """快照里此刻还能给请求 x 多少核与尚未填满的 GPU 保底/动态预留核数 (cores, rsv_left)（place、fit、推演共用，#225）：
    读不到配额为 (None, 0.0)。GPU 任务沿用 cpu_free(S)；纯 CPU 任务在有 GPU 保底或本轮存在待跑 GPU 动态预留
    （S["gpu_cpu_dyn"]，由 gpu_dyn_reserve 算得）时，取 max(static_rsv - gpu_used, min(dyn, cpu_room - gpu_used))
    作为纯 CPU 的临时预留核数 rsv_left：无待跑 GPU 时在跑 GPU 已用满 static_rsv 即不重复扣、不浪费余核；
    有待跑 GPU 时保护其所需核数，避免交接间隙被纯 CPU 长任务抢占。"""
    cores = cpu_free(S)
    if cores is None:
        return None, 0.0
    if job_ngpu(x) > 0:
        return cores, 0.0
    rsv = gpu_cpu_reserve(snap_ngpus(S), S["cpu_cap"])
    dyn = _cpu_yield_reserve(x, S)
    if rsv <= 0 and dyn <= 0:
        return cores, 0.0
    gpu_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) > 0)
    static_left = max(0.0, rsv - gpu_used) if rsv > 0 else 0.0
    dyn_left = min(dyn, max(0.0, S["cpu_room"] - gpu_used)) if dyn > 0 else 0.0
    rsv_left = max(static_left, dyn_left)
    return cores - rsv_left, rsv_left


def gpu_dyn_reserve(S, reqs, t, check=None):
    """本轮剩余待跑非占位 GPU 请求此刻的动态核预留（真放行与 simulate 推演共用）：
    只计入此刻除 CPU 核外其余条件（卡数、显存、内存、独占、tag、截止、成组、并行门槛等）均满足、且与已在跑及
    已计入的待跑 GPU 合计不超过 S["cpu_room"] 的待跑 GPU 请求所需核数。无 GPU 配额、无可用卡或无满足条件的
    待跑 GPU 时返回 0.0，避免纯 CPU 白白浪费核。
    check(r, S_probe) 可选：将请求 r 转为 _place 认的 job_spec 并做真放行侧只读前置检查（缺文件、par_gate、
    磁盘/内存闸门、本地依赖未就绪等），不满足返回 None。"""
    if not reqs or S["cpu_cap"] is None or S["cpu_room"] is None or snap_ngpus(S) <= 0 or not S["cards"]:
        return 0.0
    cands = [r for r in reqs if not _is_hold_req(r) and job_ngpu(r) > 0]
    if not cands:
        return 0.0
    gpu_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) > 0)
    max_want = max(0.0, S["cpu_room"] - gpu_used)
    if max_want <= 1e-6:
        return 0.0
    S_probe = probe_snapshot(S, jobs=list(S["jobs"]), par_t=dict(S.get("par_t") or {}),
                             par_hi=dict(S.get("par_hi") or {}), cpu_cap=None, cpu_room=None, brief=True, gpu_cpu_dyn=0.0)
    want = 0.0
    for r in cands:
        if check is not None:
            x = check(r, S_probe)
            if x is None:
                continue
        else:
            if r.get("gpar") and sum(1 for y in S_probe["jobs"] if (y.get("lane") or y["key"]) == (r.get("lane") or r["key"])) >= r["gpar"]:
                continue
            x = r
        if x.get("hold") or job_ngpu(x) <= 0:
            continue
        if x.get("gang") and _DP.gang_until(S, x, t) is None:
            continue
        n, _ = cpu_need(x, S)
        if n <= 0 or n > S["cpu_room"] + 1e-6:
            continue
        if want + n > max_want + 1e-6:
            continue
        cs, _, _ = _place(x, S_probe, t)
        if cs is None:
            continue
        want += float(n)
        S_probe["jobs"].append(apply_charge(x, S=S_probe, cs=cs, t=t))
        if want >= max_want - 1e-6:
            return max_want
    return min(want, max_want)


def gpu_cpu_flex(x, S, n, blocked=()):
    """纯 CPU 实测超核挤满 cpu_free 且 GPU 空闲时的有限弹性放行（真放行、推演、fit 共用，#225）：
    纯 CPU 任务在 GPU 主机已自动降 nice，若其超核把记账挤满而 GPU 空着，允许低核 GPU 任务在保底核范围内放行。
    返回 (可用空闲卡 UUID 集合, 原因说明)，不满足为 (None, None)。硬护栏：
    - 仅限非占位、非整机独占的 GPU 任务（ngpu > 0, n > 0），且主机有配额与保底核（rsv > 0）；
    - 确实存在纯 CPU 任务挤占 GPU 保底区（cpu_only_used > max(0, cpu_room - rsv)）；
    - 按启动后实际分配并记账的核数（cpu_give）校验：在跑与新放行 GPU 任务总记账核数不超过保底核（gpu_used + need <= rsv，防无限超卖），
      且不超过 cpu_room（不挤占外部进程或借来主机预留，也避免 cpu_need 封顶后的 n 把高核 GPU 任务误当低核任务放行）；
    - 至少有 ngpu 张真正空闲且显存够的卡（无非占位 labmon 任务、无旧 gpu_queue.sh、无外部 GPU 进程、不在 owner/blocked 中）。"""
    ngpu = job_ngpu(x)
    eff_excl = _P.effective_excl(ngpu, x.get("excl"), x.get("share_gpu"))
    if ngpu <= 0 or eff_excl == "host" or n <= 0:
        return None, None
    cap, room = S["cpu_cap"], S["cpu_room"]
    ngpus = snap_ngpus(S)
    rsv = gpu_cpu_reserve(ngpus, cap)
    if cap is None or room is None or rsv <= 0:
        return None, None
    gpu_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) > 0)
    cpu_only_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) == 0)
    if cpu_only_used <= max(0.0, room - rsv) + 1e-6:
        return None, None
    need = max(float(n), float(cpu_give(x["cpus"], cap, ngpu, ngpus)))
    if gpu_used + need > rsv + 1e-6 or gpu_used + need > room + 1e-6:
        return None, None
    busy = ({u for j in S["jobs"] if not j["hold"] for u in j["gpus"]}
            | _P.ext_busy_cards(S)
            | set(S["owner"]) | set(S.get("unacct") or ()) | set(blocked))
    free = card_free(S)
    idle = {c["uuid"] for c in S["cards"]
            if (x["allowed"] is None or c["i"] in x["allowed"])
            and c["uuid"] not in busy
            and free.get(c["uuid"], 0.0) >= card_need(x, c)}
    if len(idle) < x["ngpu"]:
        return None, None
    note = "纯 CPU 实测占 %.1f 核挤满配额，GPU 空闲：按保底 %d 核弹性放行（GPU 共 %g/%d 核）" % (cpu_only_used, rsv, round(gpu_used + need, 1), rsv)
    return idle, note


def cpu_need(x, S):
    """请求 x 放行要几个核与原因里写的来源（place、nofit、fit 用）：estimate 给的 cpus；
    写了 cpus=0 的（与占位任务）是 0：不记账，CPU 再紧也不挡它。
    有 GPU 主机上的纯 CPU 任务（ngpu == 0）：清单写的提示值若未超容器总配额 cpu_cap、仅超扣除 GPU 保底核后的纯 CPU 上限
    cpu_only_cap，像 cpu_give 一样自动封顶为 cpu_only_cap（不会因写 cpus=16 永远 nofit_cpu 卡死，#225）；超过 cpu_cap 仍不封顶（报 nofit_cpu）。
    按历史估的（不是 cpus= 写的）超过 labmon 全停时能给该任务的核数（cpu_room_for），按这整份封顶（不超过 cpu_limit），来源里写明估计与封顶后的核数。"""
    n, src = x["cpus"], x["cpu_src"]
    if n <= 0 or S["cpu_room"] is None:
        return n, src
    ngpu, cap, ngpus = job_ngpu(x), S["cpu_cap"], snap_ngpus(S)
    rsv = 0 if ngpu > 0 else gpu_cpu_reserve(ngpus, cap)
    lim = cpu_limit(cap, ngpu, ngpus)
    if is_hint_src(src):
        if rsv > 0 and lim is not None and cap is not None and lim < n <= cap:
            return lim, "%s；声明 %d 核，为 GPU 保底留 %d 核，封顶为 %d 核" % (src, n, rsv, lim)
        return n, src
    room = cpu_room_for(x, S)
    m = max(1, int(room + 1e-6))
    if lim is not None:
        m = min(m, lim)
    if n <= m:
        return n, src
    note = "为 GPU 保底留 %d 核，纯 CPU 上限" % rsv if rsv > 0 and lim is not None and m == lim and int(room + 1e-6) >= lim else "labmon 全停时能给的"
    return m, "%s；估计 %d 核，封顶为 %d 核（%s）" % (src, n, m, note)


def cpu_held(S, cores, n, rsv_left=0.0):
    """因记账不够放不下时：原因代码与“核被谁记着”的说明（place、fit 用）。返回 (code, held 文字)。
    还没回收的在跑任务（开跑不满 CPU_WARM_S，记的是估计）记账比此刻实测多出的核（多 0.5 核以上的才列）加回去就够 n 核的是 cpu_est
    （记账挡住、实际空着，满 10 分钟会回收，要告警），否则 cpu（核真被用着，正常排队）。已回收的记账就是近期窗口核数的峰值，
    此刻在两次冒尖之间低于它也不算“记得多”（#86）。推演里开跑的任务没有实测，原因只要短的、也不告警，口径不影响。
    S 要 jobs[{cpu 记账核数, use}]、cpu_cap、cpu_room、kept；rsv_left 是为 GPU 留着、尚未被 GPU 任务用满的保底核数（纯 CPU 被挡时写明）。"""
    run = [j for j in S["jobs"] if j["cpu"] > 0]
    over = [j for j in run if (j.get("use") or {}).get("cores") is not None and not cpu_warm(j["use"])
            and j["cpu"] - j["use"]["cores"] >= 0.5]   # 还没量到核数的（刚开跑、推演里的）与已回收的不算
    spare = sum(j["cpu"] - j["use"]["cores"] for j in over)
    out = S["cpu_cap"] - S["cpu_room"]
    held = "：在跑 %d 个记 %g 核" % (len(run), round(sum(j["cpu"] for j in run), 1)) if run else ""
    if over:
        held += "，其中 %d 个记账比实测多（实测共 %.1f 核）" % (len(over), sum(j["use"]["cores"] for j in over))
    if out >= 0.1:
        held += "%slabmon 之外%s占 %.1f" % ("；" if held else "：", "与给对方的预留" if S["kept"] else "", out)
    if rsv_left >= 0.1:
        held += "%s为 GPU 预留 %g 核" % ("；" if held else "：", round(rsv_left, 1))
    return ("cpu_est" if over and cores + spare >= n - 1e-6 else "cpu"), held


def cpu_warm(u, win=None):
    """运行中任务从开始量窗口核数（use 的 pk0）起满 win（默认 CPU_WARM_S=180 秒；cpu_fit 与在跑收敛传 CPU_FIT_WARM_S=600 秒）且量到了 pks。
    Worker.acct（回收）、cpu_held（只把没回收的算“记账比实测多”）、cpu_fit 与 live_cpu_rows 共用这一个判断。"""
    w = _C.CPU_WARM_S if win is None else win
    return bool(u.get("pks") and u.get("t") and u.get("pk0") and u["t"] - u["pk0"] >= w)


def cpu_threads(e):
    """估计 e（estimate 的结果）开跑时给几个核（导出 LABMON_CPUS、缺省线程数，判给多给少与超核都按它）：按实测收小了记账的（cpus_set，#91）
    仍给清单写的 cpus=，项目的线程数、DataLoader 进程数不因记账收小而变；其余同记账的 cpus。"""
    return e.get("cpus_set") or e.get("cpus", _C.CPU_DEFAULT)


def cpus_export(cpus, cap, ngpu=1, cards=()):
    """开跑时导出的 LABMON_CPUS（给这个任务的核数）：cpu_give 再至少 1。Worker.cpus_for 与判开跑核数给多给少（cpu_fit）共用。"""
    return max(1, cpu_give(cpus, cap, ngpu, cards))


def cpu_give(cpus, cap, ngpu=1, cards=()):
    """开跑后给任务的核数：估计（estimate 的 cpus）封顶到该任务在这台主机上的上限（cpu_limit：GPU 任务为 cpu_cap，
    纯 CPU 任务在有 GPU 的主机上扣掉 GPU 保底核数，#225；读不到配额不封顶）。运行中的记账（Worker.acct、
    推演与 fit 的 acct_job）与导出的 LABMON_CPUS（再至少 1）都取它：历史是各主机一起看的，在核多的主机上量到的峰值可能比这台的配额还大，
    照原样导出等于又让任务按宿主机的核数开进程。"""
    lim = cpu_limit(cap, ngpu, cards)
    return cpus if lim is None else min(cpus, lim)


def live_excl_holds(holds, live, now):
    """按完整调度窗口清理独占预约，保留有效修复窗。"""
    excl = {r["key"] for r in live if r["excl"] and not r.get("no_hold") and not r.get("skip_reservation")}
    return {k: v for k, v in holds.items() if k in excl or (v.get("crash") and v["until"] > now)}


def hold_until(S, cards, t, *, request=None):
    """为独占任务留着的卡（cards 为 None 是整台）预计何时腾空：上面 labmon 任务的预计结束取最晚的；这之前跑得完的任务可以回填。
    有一个时长不明的（t1 为 None）就不知道（None），不回填。占位任务与不用卡、不占 CPU 的任务不算。"""
    ts = [j["t1"] for j in S["jobs"] if not j["hold"] and not _C.idle_job(j) and (cards is None or set(j["gpus"]) & set(cards))]
    if None in ts:
        return None
    until = max(ts, default=t)
    # 重试又遇到在跑的回填任务时，排空预约不能把修复窗的允许回填时间拉长。
    repair = request and _CR.match(S["holds"], request, t)
    return min(until, repair["until"]) if repair else until


# 放不了的原因：同一个判定两种说法。真放行写全（给看板的等待表与事件），推演只要一句短的（plan 里 stuck 的“一直排不上，…”）。
WHY = {
    **{code: (info["label"], info["why"]) for code in (*_P.JOB_LIMIT_CODES, _P.CANARY_WAIT) for info in [_P.wait_state_info(code)]},
    "job_policy": ("等待调度策略同步", "等待调度策略同步"),
    "pool_pause": ("%(note)s", "%(note)s"),
    "nofit_ram": ("放不下（要的比容器内存还大）",
                  "放不下：要内存 %(ram).0f GiB（%(src)s，另留 %(margin).0f），这台容器上限 %(limit).0f GiB%(taken)s，labmon 的任务全停也不够；换内存大的主机或拆小"),
    "nofit_joint": ("%(note)s", "%(note)s"),
    "nofit_gpu_count": ("放不下（GPU 卡数不足：要 %(ngpu)d 张，只有 %(count)d 张）",
                        "放不下：要 %(ngpu)d 张 GPU，%(available)s；%(advice)s或减少用卡数"),
    "nofit_vram_count": ("放不下（显存够的卡数不足：要 %(ngpu)d 张，只有 %(count)d 张）",
                         "放不下：要 %(ngpu)d 张 GPU，每张要显存 %(vram).0f GiB（%(src)s，另留 1 GiB），只有 %(count)d 张满足；换有足够显存和卡数的主机或拆小"),
    "nofit_vram": ("放不下（要的比卡的显存还大）",
                   "放不下：要每张卡显存 %(vram).0f GiB（%(src)s，另留 1 GiB）× %(ngpu)d 张，这台的卡最大 %(max).0f GiB；换显存大的主机或拆小"),
    "cut": ("截止前跑不完", "截止前跑不完"),
    "tag": ("tag %(tag)s 已到上限", "tag %(tag)s 已有 %(n)d 个在跑（上限 %(lim)d）"),
    "xhost_run": ("等独占整机的任务", "独占整机的 %(name)s 在跑"),
    "crash_hold": ("修复缓冲期至 %(at)s，可回填短任务", "为%(owner)s预留修复缓冲期至 %(at)s，可回填此前能跑完的短任务"),
    "xhost_hold": ("等独占整机的任务", "主机留给等腾空的独占任务（%(note)s）"),
    "xhost_theirs": ("独占整机：等%(who)s用完", "独占整机：%(who)s在用（%(names)s），等用完；不为它留主机，别的任务照常放"),
    "xhost_wait": ("独占整机：等主机腾空", "独占整机：等主机腾空（还在跑：%(names)s）"),
    "ram": ("内存不够", "内存不够：要 %(ram).0f GiB（%(src)s，另留 %(margin).0f），按记账只剩 %(left).0f GiB"),
    "ram_est": ("内存不够（在跑手写 ram= 记账虚高）",
                "内存不够：要 %(ram).0f GiB（%(src)s，另留 %(margin).0f），按记账只剩 %(left).0f GiB%(held)s"),
    "nofit_scratch": ("暂存空间不足或未知", "放不下：%(note)s"),
    "scratch": ("等暂存空间", "等待在跑任务释放暂存空间，需要 %(need)g GiB，当前可申请 %(left)g GiB"),
    "nofit_cpu": ("放不下（要的核数比容器配额还多）",
                  "放不下：要 %(cpus)d 核（%(src)s），这台容器配额只有 %(cap)d 核；换配额大的主机或少开进程"),
    "cpu_other": ("CPU 不够（labmon 之外占着）",
                  "CPU 不够：要 %(cpus)d 核（%(src)s），配额 %(cap)d 核里 labmon 之外与给对方的预留此刻占 %(busy).1f 核%(note)s，labmon 的任务全停也不够；"
                  "先等它们退下，一直占着再换主机或少开进程"),
    "cpu": ("CPU 不够", "CPU 不够：要 %(cpus)d 核（%(src)s），按记账只剩 %(left).1f 核（配额 %(cap)d%(held)s）"),
    "cpu_est": ("CPU 不够（记账比实测多）", "CPU 不够：要 %(cpus)d 核（%(src)s），按记账只剩 %(left).1f 核（配额 %(cap)d%(held)s）；"
                "实际空着的够，是在跑的记账比实测多，开跑满 %(warm)d 分钟后按实测回收"),
    "xgpu_none": ("独占：没有可用的卡", "独占：没有可用的卡"),
    "xgpu_theirs": ("独占：等%(who)s用完", "独占：%(who)s在用卡（%(names)s），等用完；不为它留卡，别的任务照常放"),
    "xgpu_nofit": ("独占：没有放得下的卡", "独占：没有放得下的卡（要显存 %(vram).0f GiB，另留 1 GiB%(kept)s）"),
    "xgpu_wait": ("独占：等卡腾空", "独占：等卡 %(idx)s 腾空（还在跑：%(names)s）"),
    "gpu_blocked": ("GPU 采样不可用，等待下轮复查", "GPU 采样不可用，等待下轮复查"),
    "no_gpu": ("看不到可用 GPU", "看不到可用 GPU"),
    "no_gpu_darwin": ("本机无可用 GPU（仅支持 gpus=0 纯 CPU 任务）", "本机无可用 GPU（仅支持 gpus=0 纯 CPU 任务）"),
    "mps_busy": ("MPS 逻辑卡被占用（默认单卡互斥）", "Apple Silicon MPS 逻辑卡默认单卡互斥，卡 %(idx)s 上正在跑 %(names)s，等跑完再放"),
    "ext_gpu": ("外部（如宿主机）占卡暂停放行",
                "卡 %(idx)s 有外部（如宿主机）占卡（%(note)s），默认整卡暂停放新任务；释放后自动恢复"),
    "gang_hold": ("成组 %(gang)s：已留好资源，等一起开跑",
                  "成组 %(gang)s：资源已留好，等同组的一起开跑（预计 %(at)s）；这之前跑得完的任务照样用这份资源"),
    "gang_unk": ("成组 %(gang)s：同组有成员不知道何时能放行", "成组 %(gang)s：放得下，但同组有成员说不出何时能放行，先不留资源"),
    "pool_hold_pending": ("等待空卡", "联合预约尚未确认，等待空卡"),
    "pool_hold_other": ("由主机 %(host)s 预约排空", "由主机 %(host)s 预约排空%(eta)s，本机不陪等、照常运行其他任务"),
    "card_cap": ("卡算力已吃满", f"各卡算力利用率已达吃满门槛（>= {_C.UTIL_FULL}%%），暂不继续拼卡"),
    "vram": ("显存不够%(ka_s)s", "没有可用显存够 %(vram).0f GiB 的卡（%(src)s，另留 1 GiB%(kept)s）%(left)s%(held)s%(ka)s%(owner)s%(note)s"),
}

SKIP = _C.SKIP


def why_text(code, brief, **kw):
    if code == "pool_hold_other" and kw.get("joint"):
        return "已在其他主机预约排空"
    if code == "ext_gpu" and kw.get("retained"):
        return "卡 %(idx)s：%(retained)s" % kw
    return WHY[code][0] % kw if brief else WHY[code][1] % kw


def why_of(S, code, **kw):
    """place 里给出一个原因：按快照要短的还是全的拼文字（why_text），同时把原因代码记进快照的 code
    （Worker.place 据此认“因 CPU 被挡”，不按文字认；每次 place 开头清掉，缺文件、pre 这类不经它的为 None）。"""
    S["code"] = code
    return why_text(code, S["brief"], **kw)


def scratch_fields(S, jobs):
    """按发布顺序编码。释放时刻沿用同一行的 t1 / est_t1。"""
    table = {str(i): j["scratch"] for i, j in enumerate(jobs) if j.get("scratch")}
    return {"scratch_room": S.get("scratch_room"), "scratch_margin": S.get("scratch_margin"),
            **({"scratch": table} if table else {})}


def scratch_room(free, running):
    """余量回升可能来自已删除的暂存文件，加回占用时以扫描当轮的余量为上限。"""
    if not _P._fin(free) or free < 0:
        return None
    base, used = free, 0.0
    for j in running:
        snap = j.get("_scratch_free")
        if j.get("scratch") and j.get("_scratch_used") and _P._fin(snap) and snap >= 0:
            base = min(base, snap)
            used += j["_scratch_used"]
    return max(free, base + used)


def scratch_block(x, S):
    """实余已扣实际占用。只把本机在跑占用加回一次，再按声明与实测较大值扣账。"""
    need = x.get("scratch")
    if x.get("scratch_error"):
        return why_of(S, "nofit_scratch", note=x["scratch_error"])
    if not need:
        return None
    room, margin = S.get("scratch_room"), S.get("scratch_margin")
    if not _P._fin(room) or not _P._fin(margin):
        return why_of(S, "nofit_scratch", note="本机暂存余量未知，需支持 scratch= 的 worker 和有效临时盘采样")
    if need + margin > room:
        return why_of(S, "nofit_scratch", note="暂存需要 %g GiB，扣除停止线后本机最多可申请 %g GiB" % (need, max(0, room - margin)))
    left = room - sum(j.get("scratch", 0.0) for j in S["jobs"])
    if need + margin > left:
        return why_of(S, "scratch", need=need, left=max(0, left - margin))
    return None


def nofit(x, S, needs=None):
    """labmon 的任务全停也放不下（估计值加余量超过容器内存、卡数或总显存不够、或要的核数超过全停时能给的）：返回原因。
    这类请求每轮照样再试，但不算“卡在资源上”，不会成为不让越过的那一个，免得整台主机的所有项目都停住。"""
    if x.get("joint_error"):
        return why_of(S, "nofit_joint", note=x["joint_error"])
    ram, rsrc = ram_need(x, S)
    if S["room"] is not None and ram + S["margin"] > S["room"]:
        return why_of(S, "nofit_ram", ram=ram, src=rsrc, margin=S["margin"], limit=S["limit"],
                      taken="，labmon 之外与给对方的预留占 %.0f" % (S["limit"] - S["room"]) if S["limit"] - S["room"] >= 1 else "")
    # prep 首次采样前也会传空卡表，普通请求留到放行时再判无卡。
    if x["ngpu"] > 0 and (S["cards"] or "vram_floor" in x):
        # 总显存未知也能按卡号计数、按空闲显存放行；联合请求仍须核实规格。
        cards = [c for c in S["cards"] if c["total"]] if "vram_floor" in x else S["cards"]
        cs = [c for c in cards if x["allowed"] is None or c["i"] in x["allowed"]]
        if not cs and "vram_floor" in x:
            return why_of(S, "nofit_joint", note="本机没有可核实规格的 GPU")
        ngpu = x["ngpu"]
        if len(cs) < ngpu:
            if len(cards) < ngpu:
                count, available, advice = len(cards), f"这台只检测到 {len(cards)} 张", "换有足够卡数的主机"
            else:
                count = len(cs)
                available = f"这台检测到 {len(cards)} 张，清单限制后只有 {count} 张可选"
                advice = "调整清单的选卡范围"
            return why_of(S, "nofit_gpu_count", ngpu=ngpu, count=count, available=available, advice=advice)
        enough = sum(not c["total"] or _card_cap(c) >= (needs[id(c)] if needs else card_need(x, c)) for c in cs)
        if enough < ngpu:
            if x.get("vram_floor") and sum(_card_cap(c) >= need_mb(x["vram_floor"]) for c in cs) < ngpu:
                return why_of(S, "nofit_joint", note="显存不足：需要 %d 张卡，每卡至少 %g GiB，另留 1 GiB" % (ngpu, x["vram_floor"]))
            if enough:
                return why_of(S, "nofit_vram_count", vram=x["vram"], src=x["src"], ngpu=ngpu, count=enough)
            return why_of(S, "nofit_vram", vram=x["vram"], src=x["src"], ngpu=ngpu, max=max(_card_cap(c) for c in cs) / 1024)
    room_cpu = cpu_room_for(x, S)
    n, src = cpu_need(x, S) if room_cpu is not None else (0, None)
    if n > 0 and n > room_cpu + 1e-6:           # 要的比配额还多才是真放不下；没超配额、只是 labmon 之外、预留或 GPU 保底核占着的另说（cpu_other：等它们退下）
        rsv = 0 if job_ngpu(x) > 0 else gpu_cpu_reserve(snap_ngpus(S), S["cpu_cap"])
        return why_of(S, "nofit_cpu" if n > S["cpu_cap"] else "cpu_other", cpus=n, src=src, cap=S["cpu_cap"],
                      busy=S["cpu_cap"] - S["cpu_room"], note="，另为 GPU 保底留 %d 核" % rsv if rsv > 0 else "")
    return None


def tag_full(x, S):
    """同 tag 在跑的已到上限（limits.json 的 tags；占位任务不算）：返回原因。"""
    lim = S["tags"].get(x["tag"] or "")
    if lim is None:
        return
    jobs = S["jobs"]
    n = jobs.tag_counts.get(x["tag"], 0) if isinstance(jobs, _CardJobs) else sum(j["tag"] == x["tag"] for j in jobs if not j["hold"])
    if n >= lim:
        return why_of(S, "tag", tag=x["tag"], n=n, lim=lim)
    return None


def quota_fields(q):
    """本机按车道，跨机在同一共享盘内按项目与清单路径匹配。"""
    if not q or not q.get("per_host"):
        return {}
    pk = _P.list_key(q["root"], q["jobs"]) if q.get("root") and q.get("jobs") else q["key"]
    return dict(per_host=q["per_host"], lane=q["key"], list_id=pk)


def quota_wait(x, S):
    limit = x.get("per_host")
    if not limit:
        return None
    if S.get("unknown_lanes"):
        return "缺少运行清单身份，请等待新版 worker 更新快照"
    lane = x.get("lane") or x["key"]
    jobs = S["jobs"]
    if x.get("gang") and S.get("gholds"):
        group = (x["project"], x["gang"])
        jobs = jobs + [h["job"] for k, h in S["gholds"].items() if k != x["key"] and h["gang"] == group]
    n = sum(1 for y in jobs if (y.get("project") in (None, x.get("project"))) and
            (y.get("list_id") == x["list_id"] if y.get("list_id") and x.get("list_id")
             else (y.get("lane") or y.get("key")) == lane))
    return _P.per_host_wait(limit, n) if _P.per_host_full(limit, n) else None


def release_excl_hold(holds, key):
    if not (holds.get(key) or {}).get("crash"):
        holds.pop(key, None)


def release_quota_holds(x, S):
    key = x["key"]
    release_excl_hold(S.get("holds", {}), key)
    S.get("gholds", {}).pop(key, None)


def place(x, S, t, pre=None):
    """放不放一个请求 x：真放行（Worker.place）与推演（simulate）都调这一个，返回同 _place。在准入核心 _place 外面只多成组（#180）这一层：
    - 成组成员（x 的 gang，S["gangs"] 里有它的组）留着的资源（S["gholds"]：真放行就是 Worker.gang_hold，跨轮留着）当在跑的任务扣（acct_job 的记账），
      x 预计在留到的时刻（until）之前跑得完的不扣（回填，同独占留卡）；同组别的成员留的总扣：它们要同时占着，彼此不算回填；
    - 成员自己放得下时不开跑，留下这份资源（选中的卡与记账、留到组里预计一起开跑的时刻 gang_until），返回 (None, 原因, False)：不算卡在资源上、不成屏障；
      推演里 S["gfirst"] 记下它最早何时放得下（Worker.gang_eta，写进 gang.json 给同伴）。组里有成员说不出何时能放行（until 为 None）的不留；放不下的放掉。
      一起开跑由 Worker.gang_commit（真放行）与 simulate（推演）在一轮 admit 之后看；
    - 两组在两台主机上互相留着对方要的资源时（各自先留了一个成员），按 (项目, 组名) 的先后，排在后面的组留的让给前面的组，两台判法一样，不会互相卡死。"""
    if x.get("per_host") and (why := quota_wait(x, S)):
        S["code"] = "per_host"
        release_quota_holds(x, S)
        return None, why, False
    code = _P.job_block(S.get("pol") or S, x)
    if code:
        S["code"] = code
        S.get("gholds", {}).pop(x.get("key"), None)
        return None, WHY[code][1], False
    if not x.get("gang") and not S.setdefault("gholds", {}):
        return _place(x, S, t, pre)
    gh, gk = S["gholds"], (x["project"], x["gang"]) if x.get("gang") else None
    mine = gh.get(x["key"])
    held = [h for k, h in gh.items() if k != x["key"] and (h["gang"] == gk or not fits_before(t, x["dur"], h["until"]))]
    until = _DP.gang_until(S, x, t) if gk else None

    def try_(hs, scratch_retry=False):
        S2 = dict(S, jobs=S["jobs"] + [h["job"] for h in hs]) if hs else S
        if scratch_retry:
            S2 = dict(S2, holds=dict(S["holds"]))
        got = _place(x, S2, t, pre)
        if scratch_retry and got[0] is None:
            return got
        S["code"] = S2["code"]
        S["flex"] = S2.get("flex")
        return got
    cs, why, res = try_(held)
    low = [h for h in held if gk and until is not None and h["gang"] != gk and h["gang"] > gk]
    # 暂存等待不设屏障。只在排序靠后的组预约了暂存时试让位，试放失败保留原等待码和留卡状态。
    scratch_retry = S["code"] == "scratch" and any(h["job"].get("scratch") for h in low)
    if cs is None and low and (res or scratch_retry):
        got = try_([h for h in held if h not in low], scratch_retry)
        if got[0] is not None:
            for h in low:
                gh.pop(h["key"], None)
            cs, why, res = got
    if not gk:
        return cs, why, res
    if cs is None:
        gh.pop(x["key"], None)
        return cs, why, res
    S.setdefault("gfirst", {}).setdefault((x["key"], x["name"]), t)
    if until is None:
        gh.pop(x["key"], None)
        return None, why_of(S, "gang_unk", gang=x["gang"]), False
    gh[x["key"]] = {"key": x["key"], "gang": gk, "name": x["name"], "x": x, "cards": cs, "until": until, "seen": t,
                    "t": mine["t"] if mine and mine["name"] == x["name"] else t,
                    "job": acct_job(x, cs, t, until + x["dur"] * 60 if x["dur"] is not None else None, S["cpu_cap"], snap_ngpus(S))}
    return None, why_of(S, "gang_hold", gang=x["gang"], at=_C.short_tz(until)), False


def pick_cards(cands, ngpu, key_fn, tier_fn=None, *, sim_prefer=None):
    """从满足条件的候选卡中选出 ngpu 张卡（唯一实现，#889）：
    - ngpu == 2 且存在同优层级（tier_fn）的相邻偶对 (2k, 2k+1) 时优先选偶对（4 卡机优先 (0,1)/(2,3)，兼容 2/4/8 卡）；
    - 任意 ngpu >= 2 最终均按物理序号 c["i"] 升序返回，保证 CUDA_VISIBLE_DEVICES 物理卡序稳定不漂移。"""
    n = int(ngpu or 0)
    if n <= 0:
        return []
    ranked = sorted(cands, key=lambda c: (key_fn(c), c["i"]))
    picked = ranked[:n]
    pairs = []
    if n == 2 and len(ranked) >= 2:
        by_i = {c["i"]: c for c in cands}
        base_tiers = sorted(tier_fn(c) for c in picked) if tier_fn else None
        for idx in sorted(by_i):
            if idx % 2 == 0 and (idx + 1) in by_i:
                c0, c1 = by_i[idx], by_i[idx + 1]
                if base_tiers is None or sorted((tier_fn(c0), tier_fn(c1))) <= base_tiers:
                    pairs.append((c0, c1))
        if pairs:
            picked = list(min(pairs, key=lambda p: (sorted((key_fn(p[0]), key_fn(p[1]))), p[0]["i"])))
    if sim_prefer:
        # 推演只在整组仍合法、偶对与预约层级不降、空闲显存差在容差内时沿用原卡。
        indices, margin, no_slower = sim_prefer
        old = [c for c in ranked if c["i"] in indices]
        if len(old) == n and (not pairs or any({a["i"], b["i"]} == set(indices) for a, b in pairs)):
            keys = zip(map(key_fn, old), sorted(map(key_fn, picked)))
            if all(a[:-1] == b[:-1] and abs(a[-1] - b[-1]) <= margin for a, b in keys) and no_slower(old, picked):
                picked = old
    return sorted(picked, key=lambda c: c["i"])


def _retained_pause(cs):
    """进程表查询失败时沿用原暂停，等待原因不把旧数据说成本轮外占。"""
    return next((_M.unacct_note(c, True) for c in cs if c.get("unacct_kind") == "unavailable"), "")


def _place_ext_detail(cs):
    """格式化未归因外部占卡（unacct）的详细说明，供 _place 复用。"""
    bits = []
    for c in cs:
        mb = c.get("unacct_mb") or 0.0
        why = c.get("unacct_why") or ""
        if mb >= _C.UNACCT_VRAM_MB:
            bits.append("约 %.1f GiB，本环境不可见其进程" % (mb / 1024.0))
        elif "（" in why and "）" in why:
            bits.append(why.split("（", 1)[1].rsplit("）", 1)[0])
        else:
            bits.append("本环境不可见其进程")
    return "；".join(dict.fromkeys(bits))


def _other_reservation(x, S, w):
    S["holds"].pop(x["key"], None)
    if x.get("skip_reservation"):
        return None, w("pool_hold_pending"), False
    return None, w("pool_hold_other", host=x["no_hold"], eta=x.get("hold_eta") or "", joint=x.get("joint")), False


def _place_check_host_excl(x, S, t, all_jobs, unacct_info, w):
    """检查整机独占（excl == 'host'）的前置打扰与留机；通过返回 None，拦截返回 (None, 原因, res)。
    建立或刷新预约时总是写入新字典对象，供 admit 识别本轮是否重新确认预约。"""
    ours, theirs = _C.intruders("host", (), all_jobs, S["gp"], S["cpu"], unacct=unacct_info, ext_busy=S.get("ext_theirs"))
    if theirs:
        S["holds"].pop(x["key"], None)
        return None, w("xhost_theirs", who=S["who"], names="、".join(theirs[:3])), False
    if ours:
        if x.get("no_hold") or x.get("skip_reservation"):
            return _other_reservation(x, S, w)
        S["holds"][x["key"]] = {"cards": ["*"], "until": hold_until(S, None, t, request=x)}
        return None, w("xhost_wait", names="、".join(ours)), True
    S["holds"].pop(x["key"], None)
    return None


def _place_pick_excl_gpu(x, S, t, mine, pool, all_jobs, unacct_info, flex_note, kept, w, needs):
    """卡级独占（excl == 'gpu' 且 ngpu > 0）选卡与留卡；建立或刷新预约时总是写入新字典对象，供 admit 识别本轮是否重新确认预约。"""
    free = card_free(S)                                  # MB
    ext_th = S.get("ext_theirs")
    occ = {c["uuid"]: _C.intruders("gpu", [c["uuid"]], all_jobs, S["gp"], None, unacct=unacct_info, ext_busy=ext_th) for c in pool}
    # 本机独占或拼卡都能等到腾空，立即启动仍只从本轮准入允许的卡里选。
    cand = [c for c in pool if not occ[c["uuid"]][1] and _card_avail_cap(c) >= needs[id(c)]]
    usable = {c["uuid"] for c in cand}
    keep = [u for u in (S["holds"].get(x["key"]) or {}).get("cards", []) if u in usable]
    empty = [c for c in mine if c["uuid"] in usable and not occ[c["uuid"]][0] and free[c["uuid"]] >= needs[id(c)]]
    if len(empty) >= x["ngpu"]:
        S["holds"].pop(x["key"], None)
        S["flex"] = flex_note
        return pick_cards(empty, x["ngpu"], lambda c: (c["uuid"] not in keep, c["keep"], -free[c["uuid"]]),
                          tier_fn=lambda c: (c["uuid"] not in keep, c["keep"]),
                          sim_prefer=x.get("_sim_prefer") if S.get("sim_util_gate") else None), None, False
    if len(cand) < x["ngpu"]:
        S["holds"].pop(x["key"], None)
        theirs = sorted({n for _, names in occ.values() for n in names})
        return None, (w("xgpu_theirs", who=S["who"], names="、".join(theirs[:3])) if theirs else w("xgpu_nofit", vram=x["vram"], kept=kept)), False
    if x.get("no_hold") or x.get("skip_reservation"):
        return _other_reservation(x, S, w)
    if len(keep) < x["ngpu"]:             # 留下上面任务最少、最快能腾空的卡
        keep = [c["uuid"] for c in sorted(cand, key=lambda c: (len(occ[c["uuid"]][0]), c["keep"]))[:x["ngpu"]]]
    S["holds"][x["key"]] = {"cards": keep, "until": hold_until(S, keep, t, request=x)}
    return None, w("xgpu_wait", idx=",".join(str(c["i"]) for c in S["cards"] if c["uuid"] in keep),
                   names="、".join(sorted({n for u in keep for n in occ[u][0]})) or "刚启动的任务"), True


def _vram_free_note(x, mine, free):
    ng = int(x.get("ngpu") or 1)
    if len(mine) < ng:
        return ""
    ref = sorted(mine, key=lambda c: free[c["uuid"]], reverse=True)[ng - 1]
    need, acct = card_need(x, ref) / 1024, max(0.0, free[ref["uuid"]])
    hw = sorted((max(0.0, c["hw_free"] if c.get("hw_free") is not None else free[c["uuid"]]) for c in mine), reverse=True)[ng - 1]
    tag, tail = ("按峰值预留记账后", "（硬件实测空 %.1f GiB）" % (hw / 1024)) if hw - acct >= 512 else ("", "")
    head = "，需 %.1f GiB，各卡" % need if ng == 1 else "，每卡需 %.1f GiB（共 %d 卡），第 %d 张卡" % (need, ng, ng)
    return "%s%s%s %.1f GiB%s" % (head, tag, "最多剩" if ng == 1 else "仅剩", acct / 1024, tail)


def _below_full(S, enough):
    init = S.get("ufull_init") or {}
    jobs = S["jobs"]
    if isinstance(jobs, _CardJobs) and isinstance(init, dict):
        if not hasattr(jobs, "full"):
            jobs.full = {c["uuid"] for c in S["cards"] if card_util_full(jobs, c["uuid"], init_n=init.get(c["uuid"], 0))}
        return [c for c in enough if c["uuid"] not in jobs.full]
    return [c for c in enough if not card_util_full(jobs, c["uuid"], init_n=init.get(c["uuid"], 0)
                                                    if isinstance(init, dict) else int(c["uuid"] in init))]


def _shared_cards(x, S, mine, needs, flex_note=None, *, bound=False, free=None):
    if free is None:
        free = _free(S)
    enough = [c for c in mine if free[c["uuid"]] >= needs[id(c)]]
    ug = x.get("_util_gate") if S.get("sim_util_gate") else False
    ok = _below_full(S, enough) if ug and len(enough) >= x["ngpu"] else enough
    if len(ok) < x["ngpu"] and ug == "prefer":
        ok = enough
    if len(ok) >= x["ngpu"]:
        if bound:
            return False
        S["flex"] = flex_note
        return pick_cards(ok, x["ngpu"], lambda c: (-free[c["uuid"]],),
                          sim_prefer=x.get("_sim_prefer") if S.get("sim_util_gate") else None), None, False
    if len(enough) >= x["ngpu"]:
        return None, why_of(S, "card_cap"), True


def _place_pick_shared_gpu(x, S, mine, jobs, allowed_cards, blocked, mps_busy, ext_cards, unacct_set, flex_note, kept, w, needs):
    """非独占 GPU 请求选卡、利用率门控与显存不足归因。"""
    picked = _shared_cards(x, S, mine, needs, flex_note)
    if picked:
        return picked
    if S["brief"] and not mps_busy and not S["owner"]:
        return None, w("vram", ka_s=""), True
    mps_hit = [c for c in allowed_cards if c["uuid"] in mps_busy]
    if mps_hit and len(allowed_cards) - len(mps_hit) < x["ngpu"]:
        names = sorted({j["name"] for j in jobs if set(j["gpus"]) & mps_busy})
        return None, w("mps_busy", idx=",".join(str(c["i"]) for c in mps_hit), names="、".join(names) or "在跑任务"), True
    ka = ",".join(str(c["i"]) for c in S["cards"] if c["uuid"] in S["owner"] and c["ka"])        # 停不了的保活不是对方在用，分开说
    owner = ",".join(str(c["i"]) for c in S["cards"] if c["uuid"] in S["owner"] and not c["ka"])
    ext_s = "；卡 %s %s" % (",".join(str(c["i"]) for c in ext_cards),
                           _retained_pause(ext_cards) or "有外部（如宿主机）占卡暂停放行") if ext_cards else ""
    return None, w("vram", vram=x["vram"], src=x["src"], kept=kept, left="" if S["brief"] else _vram_free_note(x, mine, _free(S)),
                   held="；有卡留给独占任务" if blocked - S["owner"] - unacct_set else "",
                   ka="；卡 %s 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）" % ka if ka else "", ka_s="（卡 %s 有停不了的保活）" % ka if ka else "",
                   owner="；对方在用卡 %s（超出预留或刚回落，%d 分钟内不放）" % (owner, _C.GUEST_QUIET_S / 60) if owner else "", note=ext_s), True


def _repair_block(x, S, repairs, t):
    """只拦可能占用预约卡的长任务。不能再立全机屏障，否则短任务也无法回填。"""
    cards = {c["uuid"] for c in S["cards"] if x["allowed"] is None or c["i"] in x["allowed"]}
    for h in sorted(repairs, key=lambda h: h["until"]):
        cards.difference_update(h["cards"])
        if h["cards"] == ["*"] or x["excl"] == "host" or len(cards) < x["ngpu"]:
            until = h["until"]
            owner = "%s/%s" % (h["project"], h["queue"]) if x["project"] == h["project"] else "其他项目的队列"
            return why_of(S, "crash_hold", owner=owner, at=_C.now_str(until)[11:16])
    return None


def _place_capacity(x, S, blocked, w):
    """检查内存与核数。卡也要排空时，先由独占选卡判定能否预约。"""
    room_gib = ram_free(S)
    ram, rsrc = ram_need(x, S)
    if room_gib is not None and ram + S["margin"] > room_gib:
        code, held_s = ram_held(S, room_gib, ram + S["margin"])
        return None, None, (None, w(code, ram=ram, src=rsrc, margin=S["margin"], left=max(0.0, room_gib), held=held_s), True)
    cores, rsv_left = cpu_free_for(x, S)
    if cores is None:
        return None, None, None
    n, src = cpu_need(x, S)
    if n <= 0 or n <= cores + 1e-6:
        return None, None, None
    idle_u, flex_note = gpu_cpu_flex(x, S, n, blocked)
    if idle_u is not None:
        return idle_u, flex_note, None
    code, held_s = cpu_held(S, cores, n, rsv_left)
    # 普通纯 CPU 为待跑 GPU 让核时不能反过来挡住它。
    gpu_yield = _cpu_yield_reserve(x, S) > 0 and rsv_left > 0 and n <= cores + rsv_left + 1e-6
    why = w(code, held=held_s, cpus=n, src=src, left=max(0.0, cores), cap=S["cpu_cap"], warm=_C.CPU_WARM_S // 60)
    return None, None, (None, why, not gpu_yield)


def _place_needs(x, cards):
    if not x["ngpu"]:
        return x, {}
    if cards and is_hint_src(x["src"]):
        return x, dict.fromkeys(map(id, cards), card_need(x, cards[0]))
    needs = {id(c): card_need(x, c) for c in cards}
    if needs and min(needs.values()) < need_mb(x["vram"]):
        x = dict(x, src=x["src"] + "，超过整卡按整卡算")
    return x, needs


def _paused(x, S, t, w):
    if S.get("target_pause"):
        pause = _P.target_pause_hit(S["target_pause"], x.get("project"), t, x.get("shared"))
        if pause:
            return None, w("pool_pause", note=_C.ovr_text(pause)), False
    if x["hold"]:
        return [], None, False
    if S.get("gpu_blocked") and (x["ngpu"] or x.get("excl")):
        if S.get("gpu_pause"):
            return None, w("ext_gpu", idx=S["gpu_pause"][0], retained=S["gpu_pause"][1]), False
        return None, w("gpu_blocked"), False


def _plain_gpu(x, S):
    return (x["ngpu"] == 1 and not x["hold"] and not x["excl"] and not _C.is_hold(x["name"]) and not S["holds"] and not S["cut"]
            and not x.get("miss") and not x.get("scratch") and not x.get("scratch_error") and not x.get("joint_error")
            and not S["tags"] and not S["owner"] and not S["unacct"] and not S["gpu_blocked"] and not S.get("target_pause"))


def _plain_place(x, S, *, bound=False):
    # 同一房间的物理上限不随放行变化。动态占用不足时仍由原路径区分让核、内存和独占。
    cards, jobs = S["cards"], S["jobs"]
    key = (id(cards), x["src"], x["vram"], x.get("vram_floor"), "vram_floor" in x,
           x["ram"], x["ram_src"], x["cpus"], x["cpu_src"], None if x["allowed"] is None else tuple(x["allowed"]))
    cache = S.setdefault("_demands", {})
    demand = cache.get(key)
    if demand is None:
        if not cards or any(c.get("backend") == "mps" for c in cards):
            return
        spec, needs = _place_needs(x, cards)
        if nofit(spec, S, needs):
            return
        mine = [c for c in cards if x["allowed"] is None or c["i"] in x["allowed"]]
        demand = cache[key] = mine, needs, ram_need(x, S)[0], cpu_need(x, S)[0], min(needs.values())
    mine, needs, ram, cpu, floor = demand
    if not jobs.available(S, ram, cpu):
        return
    S["code"] = S["flex"] = None
    free = _free(S)
    if jobs.peak >= floor:
        if bound and not x.get("_util_gate"):
            return
        picked = _shared_cards(x, S, mine, needs, bound=bound, free=free)
        if picked is not None:
            return picked
    return None, why_of(S, "vram", ka_s=""), True


def _place(x, S, t, pre=None):
    """准入核心：放不放一个请求 x（Worker.as_job / job_spec 的形状）：按资源快照 S 定，规则只有这一份，只经 place（外面一层是成组）调。
    返回 (给哪几张卡, 原因, 是否卡在资源上)：放行时卡是快照里的卡（不用卡为 []）、原因 None；不放时卡为 None。
    S（Worker.snapshot 从实时采样拼，simulate 在模拟的时间轴上维护；字段见 Worker.snapshot）：
    - cards [{i, uuid, total, free, keep, other, ka}]：total 总显存（放不下看它），keep 给对方留着、对方还没用上的，free 扣掉 keep 与
      labmon 之外的占用、还没扣在跑任务记账的空闲（记账在 jobs 里，card_free 再扣）；单位 MB；ka：这一轮卡上有借来主机的对方另起、ka.sh 停不了的保活
      （真放行经 guest_scan 记进 owner，推演由 sim_snapshot 照它挡，#45）；
    - room / margin / limit：labmon 任务全停时容器能放多少、另留的余量、上限（GiB；读不到上限都为 None；labmon 之外按收不回的内存算，不算页缓存）；
    - cpu_cap / cpu_room：CPU 记账上限（配额向下取整）、labmon 任务全停时还能给多少核（已扣 labmon 之外的与给对方留的；读不到配额都为 None，不记 CPU）；
    - jobs：labmon 在跑的 [{key, project, name, t0, t1（预计结束，不知道为 None）, gpus, vram {UUID: MB 记账}, ram（GiB 记账）, cpu（核，记账）, excl, tag, hold, ngpu, use, cards}]；
      ext：旧 gpu_queue.sh 的任务，只算打扰、不记账（用量已在 nvidia-smi 与容器用量里）；gp：GPU 进程（sample 认过归属）；cpu：labmon 之外占的核；
    - holds {请求 key: {cards: 留着的卡（整台为 ["*"]）, until: 预计腾空}}：独占任务轮到时在这里留卡，放行或不再等时清掉（真放行就是 excl_hold）；
    - tags：tag 上限；owner：借来的主机上对方超出预留（或刚回落）、有停不了的保活的卡，不放；who / kept：原因里怎么称呼对方、有没有扣给对方的预留；
    - cut：(截止时刻, 没估时的放不放)，截止前跑不完的不放；真放行里截止由 override_hit 在排队前挡住，这里 None；brief：原因只要短的；
    - code：place 写回的这一次的原因代码（WHY 的键，why_of 记；放行或缺文件、pre 时为 None）。
    pre：真放行在看资源前另要做的（拷本地依赖、内存闸门），返回原因或 None；推演不模拟这些，不传。
    独占任务轮到时先留住要腾空的卡（整机独占留住整台），记下预计何时腾空（hold_until）：别的任务预计在那之前跑完的照放（回填）；
    因为别的原因放不了（缺文件、放不下、截止、tag 上限、pre）时不留。
    挡着的是 labmon 之外的进程（借来的主机上多半是对方）时不留、也不算卡在资源上：留着它们也不会走，只会把别的任务一起堵住。"""
    if pre is None and isinstance(S["jobs"], _CardJobs) and S["brief"] and _plain_gpu(x, S):
        result = _plain_place(x, S)
        if result:
            return result
    w = lambda code, **kw: why_of(S, code, **kw)
    S["code"] = S["flex"] = None
    paused = _paused(x, S, t, w)
    if paused:
        return paused
    eff_excl = _P.effective_excl(x.get("ngpu"), x.get("excl"), x.get("share_gpu"))
    if eff_excl != x.get("excl"):
        x = dict(x, excl=eff_excl)
    x, needs = _place_needs(x, S["cards"])
    cut = S["cut"]
    why = x.get("miss") or scratch_block(x, S) or nofit(x, S, needs)
    if not why and x["ngpu"] and not S["cards"]:
        code = "no_gpu_darwin" if S.get("os") == "darwin" else "no_gpu"
        why = w("gpu_blocked" if snap_ngpus(S) else code)
    why = (why or (w("cut") if cut and _P.cut_block(t, cut, cut_min(x), known=x.get("dur") is not None) else None)
           or tag_full(x, S) or (pre() if pre else None))
    if why:                                   # 缺文件、放不下、截止前跑不完、tag 到上限、在拷本地依赖、内存闸门：走不到留卡这一步，留着的也放掉
        S["holds"].pop(x["key"], None)
        return None, why, False
    jobs = [j for j in S["jobs"] if not j["hold"]]
    repair = _CR.match(S["holds"], x, t)
    rsv = {k: v for k, v in S["holds"].items() if k != x["key"] and v is not repair
           and (not v.get("crash") or v["until"] > t) and not fits_before(t, x["dur"], v["until"])}
    xh = next((j["name"] for j in jobs if j["excl"] == "host"), None)
    if xh:
        return None, w("xhost_run", name=xh), True
    repairs = [h for h in rsv.values() if h.get("crash")]
    if repairs:
        fail = _repair_block(x, S, repairs, t)
        if fail:
            return None, fail, False
    until = [v["until"] for v in rsv.values() if v["cards"] == ["*"]]
    if until:
        return None, w("xhost_hold", note="预计 %s 腾空，这之前跑得完的才放" % _C.short_tz(max(until)) if None not in until
                       else "上面有任务不知道要跑多久，不回填"), True
    held = {u for v in rsv.values() for u in v["cards"] if u != "*"}
    unacct_set = set(S.get("unacct") or ())
    unacct_info = S.get("unacct_info") or {}
    mps_uuids = {c["uuid"] for c in S["cards"] if c.get("backend") == "mps"}
    mps_busy = mps_uuids and {u for j in jobs for u in j["gpus"] if u in mps_uuids}
    unavailable = held | S["owner"] | unacct_set
    blocked = unavailable | mps_busy | {u for j in jobs if j["excl"] == "gpu" for u in j["gpus"]}
    allowed_cards = [c for c in S["cards"] if x["allowed"] is None or c["i"] in x["allowed"]]
    mine = [c for c in allowed_cards if c["uuid"] not in blocked]
    all_jobs = S["jobs"] + S["ext"]
    if x["excl"] == "host":
        hit = _place_check_host_excl(x, S, t, all_jobs, unacct_info, w)
        if hit is not None:
            return hit
    ext_cards = [c for c in allowed_cards if c["uuid"] in unacct_set] if x["ngpu"] > 0 else []
    # 外部占卡导致可用卡数不足：先于内存/CPU 检查返回，避免与内存/CPU 紧缺叠加时变成 bar=True 屏障挡住后续纯 CPU 任务
    if x["ngpu"] > 0 and S["cards"] and ext_cards and len(allowed_cards) - len(ext_cards) < x["ngpu"]:
        S["holds"].pop(x["key"], None)
        return None, w("ext_gpu", idx=",".join(str(c["i"]) for c in ext_cards), note=_place_ext_detail(ext_cards),
                       retained=_retained_pause(ext_cards)), False

    idle_u, flex_note, wait = _place_capacity(x, S, blocked, w)
    if idle_u is not None:
        mine = [c for c in mine if c["uuid"] in idle_u]
    kept = "，已扣给对方的预留" if S["kept"] else ""
    if x["excl"] == "gpu" and x["ngpu"] > 0:
        pool = [c for c in allowed_cards if c["uuid"] not in unavailable]
        if not pool and all(c["uuid"] in held for c in allowed_cards):
            return None, w("xgpu_none"), True
        picked = _place_pick_excl_gpu(x, S, t, mine, pool, all_jobs, unacct_info, flex_note, kept, w, needs)
        return picked if picked[0] is None or wait is None else wait
    if wait:
        return wait
    if x["ngpu"] == 0:
        return [], None, False
    return _place_pick_shared_gpu(x, S, mine, jobs, allowed_cards, blocked, mps_busy, ext_cards, unacct_set, flex_note, kept, w, needs)


def _person_weight(pol, pk):
    """取人员键 pk 的调度权重（pol["pw"] 没写或非法时缺省 1.0，Python 3.8 兼容）。"""
    if pk is None:
        return 1.0
    v = (pol.get("pw") or {}).get(pk, 1.0)
    if _num_ok(v) and v > 0:
        return float(v)
    return 1.0


def fair_key(r, focus, pol, use, tot=None):
    """放行的先后（admit 逐个比；真放行、推演、算力池挑机与全局均衡共用这一份，#23/#455/#481）：
    (机主非抢占优先位, 这人的用量 ÷ 人员权重, 项目不在 focus 里, 项目的用量 ÷ 项目权重, 开始等的时刻)，小的先。
    - 非抢占优先位：共有池的优先管理员项目或个人共享机的机主项目列入 owner_projects，命中为 0，其余为 1；
      仅影响有空资源时的放行顺序，绝不抢占已在跑任务；未配置 owner_projects 时全为 0，退化为完全公平份额；
    - 这人的用量：pol["own"] 里同一个人员键的各项目的 use（衰减后的卡·时）之和。先比人：
      未配人员权重（pol["pw"] 缺省 1.0）时一人一份均分；算力池配了 member_weights 时按 mine / pw 竞争；
      看板给它上的每个项目都写人员键，没写的（看板上没有的项目、旧看板没写 owner）合起来算一份（权重 1.0）；
    - 同一人的项目之间：focus 的先（维护者 2026-11-17 定：优先只在同一人的项目之间排前，不越过别人），再比用量 ÷ 权重（pol["w"] 里没写的为 1）；
    - 项目内先来先跑。所有项目属于同一人（或都没写人员键）时前两项都相同，顺序与按项目比时（#23 之前）一样。
    tot：person_use(pol, use) 先算好的（admit 一次挑选里各请求共用），不给时现算。"""
    p = r["project"]
    op = pol.get("owner_projects")
    not_owner = (0 if p in op else 1) if op else 0
    pk = (pol.get("own") or {}).get(p)
    mine = (person_use(pol, use) if tot is None else tot).get(pk, 0.0)
    pw = _person_weight(pol, pk)
    return (not_owner, mine / pw, p not in focus, use.get(p, 0.0) / (pol["w"].get(p) or 1.0), r["since"])


def reason_owner(pol, project):
    """ETA 等待原因归因按主体归并的唯一键：
    - 已配置人员归属（pol["own"][project] 非空）时按人员归并 ("p", pk)；
    - 未配置人员归属（单人池 / 旧配置 / 未绑定项目）时按项目键 ("j", project) 独立区分；
    - project 为空时返回 None。"""
    if not project:
        return None
    pk = (pol.get("own") or {}).get(project)
    return ("p", pk) if pk else ("j", project)


def _is_hold_req(r):
    """请求或任务是否为占位任务（不占卡、不建屏障）。"""
    if not isinstance(r, dict):
        return False
    if r.get("hold"):
        return True
    name = r.get("name")
    return bool(name and _C.is_hold(name))


def _is_gpu_req(r):
    """请求或任务是否为非占位 GPU 任务（占卡或整机独占）。"""
    if not isinstance(r, dict) or _is_hold_req(r):
        return False
    if r.get("excl") == "host":
        return True
    if "cards" in r and r["cards"] is not None:
        try:
            if float(r["cards"]) > 0:
                return True
        except (TypeError, ValueError):
            pass
    return job_ngpu(r) > 0


def shared_claim_fresh(who, ct0, now, peer_st=None, sc_set=None, gone=(), self_host=None, allow_self=False):
    """共享清单 current 认领行是否在当前份额口径内且未过期（独立新鲜度与作用域判定）。"""
    if who and who in (gone or ()):
        return False
    if self_host and who == self_host:
        return bool(allow_self)
    if sc_set is not None and who and who not in sc_set:
        return False
    if who and who not in (peer_st or {}):
        if not (ct0 and now is not None and now - ct0 <= _C.STATUS_STALE_S):
            return False
    return True


PEER_SHARE_PLAN_STEP = 0.05  # 推演瞬时卡份额的独立死区，单位为卡


def peer_runs_plan_key(peer_runs, prev=()):
    """按项目、起跑时刻和同组顺序对齐正份额。沿用已发布份额作锚，零份额直接退出竞争。"""
    anchors = {}
    for project, share, start, *meta in prev:
        anchors.setdefault((project, start, tuple(meta)), []).append(share)
    items = []
    for row in peer_runs or ():
        if not (isinstance(row, (list, tuple)) and len(row) >= 3):
            continue
        p, cards, t0 = row[0], row[1], row[2]
        if not p or not isinstance(cards, (int, float)) or isinstance(cards, bool) or cards <= 0:
            continue
        start = round(float(t0)) if isinstance(t0, (int, float)) and not isinstance(t0, bool) else None
        meta = tuple(str(v) for v in row[8:]) if len(row) >= 9 else ()
        items.append((str(p), float(cards), start, meta))
    out = []
    for p, cards, start, meta in sorted(items, reverse=True):
        group = anchors.get((p, start, meta))
        if group:
            old = group.pop()
            if abs(cards - old) < PEER_SHARE_PLAN_STEP - 1e-9:
                cards = old
        out.append((p, cards, start) + meta)
    return tuple(sorted(out))


def forecast_identity(r):
    """公平顺序和入窗时刻相同时，沿用私有车道在前的登记顺序，再按清单键和行序排。"""
    return (not r.get("_priv"), str(r.get("lkey") or r.get("lane") or r.get("key") or ""), r.get("i", r.get("_i", 0)),
            r.get("project") or "", r.get("name") or "")


def _fair_bands(values):
    """按本组最低用量分档，避免固定桶边界抖动和两两近似比较不传递。"""
    bands = {}
    start = -math.inf
    for value in sorted(set(values)):
        if value - start >= 0.005 - 1e-12:
            start = value
        bands[value] = start
    return bands


def candidate_order(reqs, focus, pol, use, cuse=None, repair=None, *, forecast=False, people=None):
    """同一份额下只排一次。修复窗优先，其次按 fair_key。真放行完全平手保留入窗次序。"""
    tot = person_use(pol, use if cuse is None else cuse, people)
    # 同项目只有入窗时间不同。只缓存本次排序，下一次放行后的份额仍重算。
    keys = {}
    ranked = []
    for r in reqs:
        p = r["project"]
        if p not in keys:
            keys[p] = fair_key(r, focus, pol, use, tot)[:4]
        ranked.append((r, (*keys[p], r["since"])))
    if forecast and len(ranked) > 1:
        people = _fair_bands(k[1] for _, k in ranked)
        projects = _fair_bands(k[3] for _, k in ranked)
        def order(pair):
            r, (owner, mine, normal, ratio, since) = pair
            return (not repair(r) if repair else False, owner, people[mine], normal, projects[ratio], since, r.get("_identity") or forecast_identity(r))
        ranked.sort(key=order)
        return ranked
    ranked.sort(key=(lambda pair: (not repair(pair[0]), pair[1])) if repair else lambda pair: pair[1])
    return ranked


def eligible_hosts(hosts, need, count, *, tie=None, repair=None, explain=False, policy=None, project=None, joint=False):
    """在可用主机中筛卡数、按装箱顺序试放。fit 还需逐机解释卡数不足。"""
    if need and not explain:
        hosts = [h for h in hosts if not _P.card_fit_rank(count(h), need)[0]]
    if len(hosts) < 2:
        return hosts

    def rank(h):
        return (not repair(h) if repair else False, _P.card_fit_rank(count(h), need), tie(h) if tie else 0)
    return sorted(hosts, key=rank)


def select_placement(hosts, probe):
    """按序试放到第一个可行位置，失败由各快照撤销试探状态。"""
    for h in hosts:
        got = probe(h)
        if got is not None:
            return got
    return None


def probe_snapshot(S, **updates) -> dict:
    """只隔离试放会修改的预约表，任务与卡按需由调用方提供。"""
    return dict(S, holds=dict(S["holds"]), gholds=dict(S.get("gholds") or {}), gfirst={}, **updates)


def evaluate_candidate(x, S, t, pre=None, *, probe=False, dyn=None):
    """试放仅隔离 place 会写的预约表。动态让核只对当前候选生效。"""
    if probe:
        S = probe_snapshot(S)
    if dyn is None:
        return place(x, S, t, pre)
    old = S.get("gpu_cpu_dyn")
    S["gpu_cpu_dyn"] = dyn
    try:
        return place(x, S, t, pre)
    finally:
        if old is None:
            S.pop("gpu_cpu_dyn", None)
        else:
            S["gpu_cpu_dyn"] = old


def _barrier_due(r, now, pol):
    return now - r["since"] >= pol["cap"] and not r.get("no_hold") and not r.get("skip_reservation") and not _is_hold_req(r)


def reserve_barrier(r, now, pol, blocked, current):
    """只为本轮首个等满上限且因资源受阻的请求建屏障。"""
    return blocked and current is None and _barrier_due(r, now, pol)


def barrier_blocks(r, now, until):
    return not _is_hold_req(r) and not fits_before(now, r.get("dur"), until)


def needs_reservation(r, now, pol):
    """独占请求可以提前留卡，只有等满上限才能拦住其他卡上的回填。"""
    if r.get("_simple"):
        return now - r["since"] >= pol["cap"] and not r["no_hold"] and not r.get("skip_reservation")
    return _barrier_due(r, now, pol) or (not r.get("no_hold") and not r.get("skip_reservation") and not _is_hold_req(r) and
            _P.effective_excl(r.get("ngpu"), r.get("excl"), r.get("share_gpu")) in ("gpu", "host"))


def reservation_hosts(cands, project, policy):
    """联合推演在全部合格主机中选预约点。"""
    return cands


def pool_reservation(waits, holders):
    """只在能承接的主机间选一个排空点，返回主机和预计等待秒数。"""
    h = _P.pool_hold_pick(waits, holders, _C.POOL_HOLD_HYST_S, _C.POOL_HOLD_BUCKET_S)
    return h, waits[h][1] if h is not None and waits[h][0] == 0 else None


def par_level(hi, lane, now):
    n, t = hi.get(lane, (0, 0))
    return n if now - t <= _C.PAR_REFILL_S else 0


def note_parallel(hi, steps, lane, now, n, added):
    """补位刷新高水位，只有提高并行数才重开观察窗。"""
    level = par_level(hi, lane, now)
    if added and n > level:
        steps[lane] = now
    if n and n >= level:
        hi[lane] = (n, now)


def ramp_wait(n, level, last, now):
    """首行与补位免等。观察窗内仍可由调用方限定落到纯空卡。"""
    if not n or n < level or last is None:
        return 0
    return max(0, last + _C.PAR_STEP_S - now)


def apply_charge(x, use=None, cuse=None, *, pol=None, S=None, cs=None, t=None, end=None, cards=None):
    """提交一次资源或份额记账。admit 在回调确认后才扣份额，推演按落机记资源。"""
    charge = _P.fair_chargeable(pol or {}, x.get("project"), x)
    if charge and use is not None and x.get("project"):
        p = x["project"]
        ch = x.get("charge") or 0.0
        if cards is not None:
            ch = charge_hours(cards, None if end is None else max(0.0, (end - t) / 60.0))
        use[p] = use.get(p, 0.0) + ch
        if cuse is not None:
            cuse[p] = cuse.get(p, 0.0) + ch
    if S is None:
        return x
    job = acct_job(x, cs, t, end, S["cpu_cap"], snap_ngpus(S))
    if not charge:
        job["fair_charge"] = False
    if cards is not None:
        job["cards"] = cards
    if x.get("cap_new"):
        job["cap_new"] = True
    if (x.get("par") or 1) > 1:
        lane = job["lane"]
        n = 1 + sum(1 for y in S["jobs"] if (y.get("lane") or y["key"]) == lane and (y.get("t0") is None or y["t0"] <= t))
        hi = S.setdefault("par_hi", {})
        if lane not in hi and x.get("par_lvl"):
            hi[lane] = (x["par_lvl"], t)
        note_parallel(hi, S.setdefault("par_t", {}), lane, t, n, True)
    return job


def admit(reqs, focus, pol, use, now, place, shadow=lambda r: None, before=None, cuse=None, contended=None, holds=None, *, forecast=False):
    """一轮放行的规则（tick 真放行、simulate 推演与 FitHost.queue_block 共用，规则只在这一处）。"""
    use, left, barrier, until, out = dict(use), list(reqs), None, False, []
    rejected = []
    if has_job_limits(pol) or pol.get("job_limit_error"):
        left = []
        for r in reqs:
            code = _P.job_block(pol, r)
            if code:
                r["code"] = code
                rejected.append((r, WHY[code][1], {}))
            else:
                left.append(r)
        reqs = left[:]
    if holds is None:
        holds = {}
    pending = {k: h for k, h in holds.items() if not h.get("crash")}
    repairs = _CR.active(holds, now)
    hold = _is_hold_req
    if cuse is None:
        cuse_map, charge_c = dict(use), True
    else:
        cuse_map = dict(cuse)
        if contended is None:
            charge_c = contended_from(pol, (), wait_gpu_projs(reqs))
        else:
            charge_c = bool(contended)
    bpos = None                                    # 屏障的排位：推出 until 后记进去
    owners = set(pol.get("owner_projects") or ())
    has_owner_prio = bool(owners)
    ordinary = {r["key"] for r in left if r["project"] not in owners} if pending and pol.get("admin_prio") else set()
    ranked = None
    while left:
        if ranked is None:
            repair = (lambda r: _CR.match(repairs, r, now)) if repairs else None
            ranked = iter(candidate_order(left, focus, pol, use, cuse_map, repair, forecast=forecast))
        r, (not_owner, puse, not_focus, ratio, _) = next(ranked)
        left.remove(r)
        pk = (pol.get("own") or {}).get(r["project"])
        pw = _person_weight(pol, pk)
        pos = {"n": len(out) + 1, "puse": round(puse, 3), "focus": not not_focus, "ratio": round(ratio, 3)}
        if has_owner_prio and not_owner == 0:
            pos["owner_prio"] = True
        if abs(pw - 1.0) >= 1e-9:
            pos["pw"] = round(pw, 3)
        bar_act = bool(barrier and not hold(r))
        if bar_act:
            if until is False:
                until = shadow(barrier)            # 后面有请求才推（推演里只排屏障一个时不再往下推）
                bpos["until"] = until and round(until)
            if barrier_blocks(r, now, until):
                out.append((r, "让位：%s 的 %s 已等 %d 分钟（等了 %d 分钟以上的不再被越过%s）" % (
                    barrier["project"], barrier["name"], (now - barrier["since"]) / 60, pol["cap"] / 60,
                    "；它预计 %s 能放行，这之前跑得完的才放" % _C.short_tz(until) if until else ""),
                    dict(pos, behind=[barrier["project"], barrier["name"]])))
                continue
            r["_bar_until"] = until
        mine = pending.pop(r["key"], None) if pending else None
        can_bar = not barrier and _barrier_due(r, now, pol)
        defer = pending if can_bar else {}
        if mine and pending and not can_bar:
            cards = set(mine["cards"])
            defer = {hk: hv for hk, hv in pending.items()
                     if "*" in cards or "*" in hv["cards"] or not cards.isdisjoint(hv["cards"])}
        if ordinary and has_owner_prio and not_owner == 0 and not can_bar:
            # 只在本次试放绕过普通项目上轮的独占预约。修复窗不在 pending 里。
            defer.update((k, h) for k, h in pending.items() if k in ordinary)
        if before is not None:
            before(r, left)
        try:
            for hk in defer:
                holds.pop(hk, None)
            res = place(r)
        finally:
            if defer:
                holds.update(defer)
            if bar_act:
                r.pop("_bar_until", None)
        if bar_act and res is not None and r.get("code") == "bar_ps":
            out.append((r, res[0], dict(pos, behind=[barrier["project"], barrier["name"]])))
            continue
        if res is SKIP:
            continue
        if res is None or r.get("code") == "gang_hold":
            apply_charge(r, use, cuse_map if charge_c else None, pol=pol)
            ranked = None
        if res is None:
            if repairs:  # 启动阶段失败也会返回 None，只有确认启动才会从 holds 取走预约
                repairs = _CR.active(holds, now)
            continue
        why, is_res = res
        if mine and is_res and holds.get(r["key"]) is mine:
            holds.pop(r["key"])
        if r.get("no_hold"):
            pos["hold_host"] = r["no_hold"]
            if is_res and r.get("code") != "pool_hold_other":
                if (r.get("q") or {}).get("joint"):
                    why += "，" + why_text("pool_hold_other", True, joint=True)
                else:
                    why = "%s；已由主机 %s 预约排空%s，本机不陪等" % (why, r["no_hold"], r.get("hold_eta") or "")
        if reserve_barrier(r, now, pol, is_res, barrier):
            for hk in pending:
                holds.pop(hk, None)
            pending.clear()
            barrier, pos["barrier"], bpos = r, True, pos
        out.append((r, why, pos))
    return out + rejected


def live_cpu_rows(running, cap, cards=()):
    """从运行中任务（本机 running 或 peer_st 的 running）提取满稳定观察期（CPU_LIVE_SHRINK_S）的实测峰值轨迹，供 estimate 的 cpu_shrink 使用（#292）：
    过滤占位任务、无 est 或未满观察期的任务；峰值取整段 1 分钟峰值 cores_peak（不因后段回落丢失开头加载峰）；give 按所在主机配额算（#99）。"""
    out = []
    for j in running or ():
        e, u = j.get("est"), j.get("use") or {}
        if not j.get("name") or _C.is_hold(j["name"]) or not e or not cpu_warm(u, _C.CPU_LIVE_SHRINK_S):
            continue
        pk = u.get("cores_peak")
        if pk is None:
            pk = max(x[1] for x in u["pks"])
        give = cpus_export(cpu_threads(e), cap, job_ngpu(j), cards)
        out.append({"project": j.get("project"), "name": j["name"], "tag": j.get("tag"),
                    "cores_peak": pk, "give": give, "live": True})
    return out


_IXN = itertools.count(1)   # HistIndex 的编号：缓存键认“换了一份索引”（id 会被复用）
_HIDX = {}           # 用量历史的索引缓存（hist_index）：{(id(hist), id(resets), 时长): (签名, hist, resets, HistIndex)}
_EST_MAX = 20000
_HIDX_MAX = 8        # 最多留几份（几台 Worker、fit 各一份历史；多了丢最早的）


class HistIndex:
    """一份用量历史（load_hist 的结果，按结束时刻排好）的分组索引（#598）：estimate、cpu_hist_rows 与 duration 按同类的键取行，
    不再每次调用把整份历史扫一遍（全池几万行 × 每轮每个请求、推演里每个新的同卡并行数各扫一遍，共享模式下一轮要几分钟）。
    各组里的行保持原来的先后（同整份过滤），结果与逐行过滤一样。新行经 add 归并进各组（#612），不整份重建。
    - by：hist_keys 的四种键（tag_name、tag、name、queue）→ 行；
    - ok：项目 → duration 认的行（有用时、跑成功、没被停下重排）；ok_cls：(项目, 同类名) → 其中的同类；
    - interrupts：按 tag_name 保留最近 HIST_N 次租约中断；completed：同变体最近的合格成功时刻；
    - split(项目, 型号)：duration 的同型号 / 别的型号两份（缓存，ratio_dur 的分档 tiers 也挂在它们上面）；
    - est：每个静态规格只存一版估计，按历史组版本和同变体在跑样本核对；
    - kv：各组最后一次有新行时的版本（四种键，加 ("ok", 项目)、("cls", 项目, 同类名)），推演的缓存键按本机排队行用到的组取（ver）。"""

    def __init__(self, rows, v=0, base=None):
        self.admit, self.interrupts, self.completed, self.trials = {}, {}, {}, {}
        self.trial_ends, self.recoveries = {}, {}
        self.by, self.ok, self.ok_cls, self.ok_all, self.ok_host = {}, {}, {}, [], {}
        self._split, self._tiers, self._sr = {}, {}, {}
        self.est, self.kv = {}, {}
        self.v, self.base = v, base            # 跟到的 HistRows 版本（整份历史的 v、base；普通列表为 None）
        self.uid = next(_IXN)
        for h in rows:
            ks = _C.hist_keys(h)
            self._index_time(ks[0], h)
            for k in ks:
                self.by.setdefault(k, []).append(h)
            _, proj, bn = ks[2]                    # name 键：(name, 项目, 同类名)
            if _P._fin(h.get("min")) and h["min"] > 0 and ran_ok(h):
                self.ok.setdefault(proj, []).append(h)
                self.ok_cls.setdefault((proj, bn), []).append(h)
                if not _C.is_hold(h.get("name")):
                    self.ok_all.append(h)
                    if h.get("host"):
                        self.ok_host.setdefault(h["host"], []).append(h)

    def add(self, rows, v):
        """新行归并进各组（按结束时刻，同一时刻排在已有的后面，与 HistRows.add 一致）；碰到的组记版本 v，用到它们的估计与分档缓存失效。"""
        touched, projs = set(), set()
        for h in rows:
            ks = _C.hist_keys(h)
            self._index_time(ks[0], h)
            for k in ks:
                _ins(self.by.setdefault(k, []), h)
            touched.update(ks)
            touched.update(_P.admit_keys(h))
            _, proj, bn = ks[2]
            if _P._fin(h.get("min")) and h["min"] > 0 and ran_ok(h):
                _ins(self.ok.setdefault(proj, []), h)
                _ins(self.ok_cls.setdefault((proj, bn), []), h)
                if not _C.is_hold(h.get("name")):
                    _ins(self.ok_all, h)
                    if h.get("host"):
                        _ins(self.ok_host.setdefault(h["host"], []), h)
                touched.update((("ok", proj), ("cls", proj, bn), ("sr",)))
                projs.add(proj)
        for k in touched:
            self.kv[k] = v
        if projs:
            self._sr.clear()
        for sk in [sk for sk in self._split if sk[0] in projs]:
            for hs in self._split.pop(sk):
                self._tiers.pop(id(hs), None)
        self.v = v

    def _index_time(self, key, h):
        """按 tag_name 分开记中断和最近成功时刻，迟到的中断不能越过成功水印。"""
        at = h.get("overrun_at")
        if _num_ok(at) and h.get("kind") != "overrun" and _num_ok(h.get("t1")):
            key_end = _P.trial_event(h, at, "overrun")
            self.trial_ends[key_end] = max(self.trial_ends.get(key_end, at), h["t1"])
        if h.get("stop_reason") == _P.STOP_LEASE:
            t = _P.sample_end(h)
            if t is not None and t > self.completed.get(key, -1):
                _P.keep_recent(self.interrupts.setdefault(key, []), t, h)
            return
        t = _P.add_admit_sample(self.admit, h, self.trials)
        if t is not None:
            self._recover(h, t)
        if t is not None and t > self.completed.get(key, -1):
            self.completed[key] = t
            if key in self.interrupts:
                newer = [row for row in self.interrupts.pop(key) if row[0] > t]
                if newer:
                    self.interrupts[key] = newer

    def _recover(self, h, t):
        m = h.get("equiv_run_min")
        if (h.get("rc") == "0" and _P.limit_pool(h) and not h.get("overrun_triggered") and not h.get("proxy")
                and not h.get("migration") and _num_ok(m) and m >= _P.MIN_RECOVER_MIN):
            key = h.get("attempt_id") or h.get("fair_id") or (h.get("host"), h["project"], h["name"], h.get("t0"), t)
            self.recoveries.setdefault(_P.trial_owner(h), {}).setdefault(key, (t, m))

    def interrupt_floor(self, r, model, deps):
        """同变体只取实跑分钟数。异型号仅按已有共同任务的速度比换算。"""
        if not r.get("project"):
            return 0
        key = _C.hist_key(r, "tag_name")
        if deps is not None:
            deps.add(key)
        floor = 0
        for _, h in self.interrupts.get(key, ()):
            minutes, src = h["min"], h.get("gpu")
            if model and src and model != src:
                if not job_ngpu(r):
                    continue
                if deps is not None:
                    deps.add(("sr",))
                ratio = self.speed_ratio(model, src)
                if ratio is None:
                    continue
                minutes *= ratio
            floor = max(floor, minutes)
        return floor

    def speed_ratio(self, target, src):
        """跨卡型相对速度比 target/src（#920）：对同时在两种卡型跑过的非占位 GPU 共同任务类取中位数比值，
        达 SPEED_RATIO_MIN_CLS 门槛才返回并夹紧至 [0.15, 6.0]，按历史版本缓存。"""
        if not target or not src or target == src:
            return None
        ck = (target, src)
        if ck in self._sr:
            return self._sr[ck]
        ratios = []
        for (_, bn), rows in self.ok_cls.items():
            if _C.is_hold(bn):
                continue
            ta, tb = [], []
            for h in rows:
                g = h.get("gpu")
                if g != target and g != src:
                    continue
                if not (h.get("gpus") or h.get("cards") or h.get("ngpu")):
                    continue
                (ta if g == target else tb).append(h)
            if not ta or not tb:
                continue
            ta, tb = ta[-20:], tb[-20:]
            sa = [h["min"] for h in ta if (rec_conc(h) or 1.0) <= 1.2]
            sb = [h["min"] for h in tb if (rec_conc(h) or 1.0) <= 1.2]
            ma = statistics.median(sa if (sa and sb) else [h["min"] for h in ta])
            mb = statistics.median(sb if (sa and sb) else [h["min"] for h in tb])
            if ma > 0 and mb > 0:
                rc = ma / mb
                if 0.1 <= rc <= 10.0:
                    ratios.append(rc)
        val = max(0.15, min(6.0, statistics.median(ratios))) if len(ratios) >= _C.SPEED_RATIO_MIN_CLS else None
        self._sr[ck] = val
        return val

    def ver(self, keys):
        """这几组里最后一次有新行时的版本（都没有为 0）。"""
        return max((self.kv.get(k, 0) for k in keys), default=0)

    def rows(self, k):
        """hist_key 为 k 的行（没有为空表；不要改它）。"""
        return self.by.get(k, ())

    def split(self, proj, model):
        """duration 认的本项目记录分成 (同型号（没记型号的旧行算同型号）, 别的型号)。"""
        k = (proj, model)
        if k not in self._split:
            ok = self.ok.get(proj, [])
            self._split[k] = ([h for h in ok if not model or not h.get("gpu") or h["gpu"] == model],
                              [h for h in ok if model and h.get("gpu") and h["gpu"] != model])
        return self._split[k]

    def cls(self, proj, cls, model, other=False):
        """split 的同型号（other 为真时别的型号）里同类（去种子号同名）的行。"""
        return [h for h in self.ok_cls.get((proj, cls), ()) if bool(model and h.get("gpu") and h["gpu"] != model) == other]

    def tiers(self, hs):
        """ratio_dur 借比值用：hs（split 给的一份）里有估时、不是占位任务的行，及按 tag、名字前缀、清单分的组。"""
        c = self._tiers.get(id(hs))
        if c is None or c[0] is not hs:
            rated = [h for h in hs if h.get("est_min") and not _C.is_hold(h.get("name"))]
            by = {}
            for h in rated:
                pre = (_C.GROUP_RE.match(h.get("name") or "") or [None])[0]
                for k in (("tag", h.get("tag")), ("pre", pre), ("q", h.get("root"), h.get("queue"))):
                    by.setdefault(k, []).append(h)
            c = self._tiers[id(hs)] = (hs, rated, by)
        return c[1], c[2]


def _ins(lst, h):
    """h 按结束时刻插进已排好的 lst（同一时刻排在已有的后面）：新行大多比已有的都晚，从末尾往前找。"""
    t = h.get("t1") or 0
    i = len(lst)
    while i and (lst[i - 1].get("t1") or 0) > t:
        i -= 1
    lst.insert(i, h)


def _hsig(hist):
    """历史列表的签名：长度与首尾两行的身份。普通列表（fit、测试）用它认变了没有；HistRows 看 v、base。"""
    return (len(hist), id(hist[0]) if hist else None, id(hist[-1]) if hist else None)


def hist_index(hist, resets=None, *, dur=False):
    """hist（再按 resets 的水印过滤，同 hist_after_reset）的 HistIndex，同一份历史与水印只建一次（#598）。
    hist 是 HistRows（load_hist 的结果）时按它的 log 只把新行（同样按水印过滤）归并进去，整份重建过、落后太多批或水印变了才重建（#612）。"""
    # 无水印时共用原索引。有水印时分开缓存，避免普通重置把时长样本也过滤掉。
    k = (id(hist), id(resets) if resets else 0, dur and bool(resets))
    c = _HIDX.get(k)
    rsig = _hsig(resets) if resets else None
    rows_v = isinstance(hist, _C.HistRows)
    sig = (None if rows_v else _hsig(hist), rsig)
    if c is not None and c[0] == sig and c[1] is hist and c[2] is (resets or None):
        ix = c[3]
        if not rows_v:
            return ix
        new = hist.since(ix.v, ix.base)
        if new is not None:
            if new:
                ix.add(hist_after_reset(new, resets, dur=dur) if resets else new, hist.v)
            return ix
    if len(_HIDX) >= _HIDX_MAX:
        _HIDX.pop(next(iter(_HIDX)))
    ix = HistIndex(hist_after_reset(hist, resets, dur=dur) if resets else hist, *((hist.v, hist.base) if rows_v else (0, None)))
    _HIDX[k] = (sig, hist, resets or None, ix)
    return ix


def has_job_limits(pol):
    return any(_P.active_limit(rule.get("max_job_min")) for rule in (pol, *pol.get("claim", ())))


def _active_trials(running, peers, ix):
    active, busy = {}, set()
    for rows in itertools.chain((running,), (st.get("running") or () for st in peers)):
        for j in rows:
            move = j.get("migration")
            if (not j.get("project") or (move and not move.get("maintenance"))
                    or j.get("fenced") or not _P.active_limit(j.get("pool_max_job_min"))):
                continue
            key = _P.limit_pool(j), _P.trial_owner(j)
            if j.get("overrun_triggered") or _RT.reached(j):
                active.setdefault(key, set()).add(_P.trial_family(j))
            elif not j.get("known_short"):
                evidence = {}
                _P.admit_minutes(ix.admit, j, evidence=evidence)
                if not evidence["known_short"]:
                    busy.add(key)
    return active, busy


def _recent_trials(ix, keys, history, rule, now, balances):
    # 同人多项目只回放一次。没有归属的历史仍按原项目隔离。
    scope = tuple(k for k in keys if k in history or k in ix.recoveries)
    if scope not in balances:
        balances[scope] = _trial_events(ix, scope, history, rule["max_job_min"], now)
    return balances[scope]


def _trial_events(ix, keys, history, limit, now):
    """触线和结算用同一事件，成功用空元组，排序后同刻成功先于新违规。"""
    events = [(k[0], f, ix.trial_ends.get(k, k[0])) for owner in keys
              for k, f in history.get(owner, {}).items()]
    if not events or max(e[2] for e in events) <= now - _P.TRIAL_WINDOW_S:
        return set()
    first = min(e[0] for e in events)
    events.extend((t, (), t) for owner in keys for t, m in ix.recoveries.get(owner, {}).values()
                  if first < t <= now and m <= limit)
    return _trial_balance(sorted(events), now)


def _trial_balance(events, now):
    """成功只抵最后一笔，违规频次仍按原触线时刻计。多条超时取最晚结束时间。"""
    pending, strikes = [], []
    end = deadline = 0
    for t, family, settled in events:
        if t >= deadline:
            pending.clear()
        if family:
            pending.append(family)
            end = max(end, settled)
            strikes = [s for s in strikes if s > t - _P.TRIAL_WINDOW_S]
            strikes.append(t)
            strikes = strikes[-len(_P.TRIAL_HOURS):]
            deadline = end + 3600 * _P.TRIAL_HOURS[len(strikes)-1]
        elif pending and t > end:
            pending.pop()
    return set(pending) if now < deadline else set()


def _trial_keys(own, project):
    return (project, "@" + own[project]) if own.get(project) else (project,)


def _trial_rule(rule, ix, own, active, busy, now):
    pool = rule.get("pool")
    history = ix.trials.get(pool, {})
    paused, serial, bans, balances = [], [], {}, {}
    projects = set(own) | set(history) | {p for pid, p in active if pid == pool}
    for p in sorted(projects - set(rule.get("job_limit_exempt_projects", ()))):
        if p.startswith("@"):
            continue
        keys = _trial_keys(own, p)
        live = {f for k in keys for f in active.get((pool, k), ())}
        recent = live | _recent_trials(ix, keys, history, rule, now, balances)
        if not recent:
            continue
        bans[p] = sorted(set(itertools.chain.from_iterable(recent)) - {""})
        frozen = live or len(recent) >= 2 or any((pool, k) in busy for k in keys)
        (paused if frozen else serial).append(p)
    for name, value in (("trial_paused", paused), ("trial_serial", serial), ("trial_bans", bans)):
        if value:
            rule[name] = value


def trial_policy(pol, ix, running, peers=()):
    """只向任务投影当前项目的结论。旧记录缺归属键时仅影响原项目。"""
    rules = (pol, *pol.get("claim", ()))
    for rule in rules:
        for key in ("trial_paused", "trial_serial", "trial_bans"):
            rule.pop(key, None)
    if not has_job_limits(pol):
        return
    active, busy = _active_trials(running, peers, ix)
    own = _P.trial_owners(pol)
    now = _C.time.time()
    for rule in rules:
        if rule.get("pool") and _P.active_limit(rule.get("max_job_min")):
            _trial_rule(rule, ix, own, active, busy, now)


def trial_snapshots(pol, host, cache=None):
    """无常驻同伴缓存的直接认领和试放，只点读池内新鲜状态。"""
    now = _C.time.time()
    cache = {} if cache is None else cache
    for h in set(pol.get("pool_hosts", ())) | {host}:
        if h in cache:
            yield cache[h]
            continue
        paths = _C.Paths(h)
        try:
            st = _P.read_reg(paths.status)
        except (OSError, ValueError, TypeError):
            continue
        view = _P.peer_dep_view(st, now, stopped=os.path.exists(paths.stopped))
        if view and view["fresh"]:
            cache[h] = st
            yield st


def limit_policy(sched, d, persist=True):
    """保护标记跨重启保留，只有新版看板下发有效策略才能解除。"""
    path = str(sched) + ".limit"
    previous = _C.read(path, "")
    guarded = has_job_limits(d)
    if not (previous or "job_limit_revision" in d or guarded):
        return {}
    last = int(previous) if previous.isdecimal() and len(previous) <= 16 else 0
    if not _P.valid_limit(d, _C.time.time()) or d["job_limit_until"] < last:
        if persist and not previous:
            _C.write(path, "0")
        return dict(job_limit_error=True, allowed_projects=[], claim=[], joint=[])
    if persist and guarded:
        stamp = str(int(d["job_limit_until"]))
        if previous != stamp:
            _C.write(path, stamp)
    elif persist and previous:
        os.unlink(path)
    return {k: v for k, v in _P.limit_view(d).items() if k != "claim"}


def limit_history(ctx, cache=None):
    """限长操作按需读取已部署的共享历史。轻量代办不另实现水印和索引。"""
    if _P.JOB_GUARD_CAP not in _C.CAPS:
        raise ValueError()
    project = ctx["project"]
    cache = {} if cache is None else cache
    cache.pop("owner", None)
    for host, target in ctx["targets"].items():
        if not target["limit"] and not target["revision"]:
            continue
        raw = _C.read(_C.Paths(host).sched, strict=True)
        if raw is None:
            raise ValueError()
        d = json.loads(raw)
        if not _P.valid_limit(d, _C.time.time()) or d["job_limit_revision"] != target["revision"]:
            raise ValueError()
        rule = _P.job_policy(d, {"shared": target["pool"]})
        if target["limit"]:
            cache["owner"] = _P.trial_owners(d).get(project)
        if (_P.project_hit(_P.allowed_projects(d, False), project)
                or _P.active_limit(rule.get("max_job_min")) != target["limit"] or (target["limit"] and
                _P.limit_exempt(rule, project) != ctx["exempt"])):
            raise ValueError()
    # 同批复用增量读取，锁内仍检查历史文件和水印变化。
    rows = _C.load_hist(cache.setdefault("history", {}))
    if rows is not None:
        cache["rows"] = rows
    resets = _C.load_hist_resets(cache.setdefault("resets", {}))
    if resets is not None:
        cache["rules"] = resets
    return hist_index(cache.get("rows", []), cache.get("rules"), dur=True).admit


def accepts_job(ctx, hints, minutes):
    return any(_P.job_limit_hit(target["limit"], ctx["exempt"], False, minutes) is None
               and card_fit(target["cards"], hints["ngpu"], hints["vram"]) for target in ctx["targets"].values())


def check_limits(ctx, lines):
    if not ctx:
        return
    try:
        cache = {}
        groups = limit_history(ctx, cache)
    except (ImportError, AttributeError, OSError, TypeError, ValueError, KeyError) as exc:
        raise _OP._OpError(409, "请升级 worker 并等待时长策略和历史同步") from exc
    bad = []
    for name, cmd in lines:
        if _P.is_hold(name):
            continue
        hints = _P.job_hints(cmd)
        minutes = _P.admit_minutes(groups, dict(hints, project=ctx["project"], name=name, cmd=cmd, fair_owner=cache.get("owner")))
        if not accepts_job(ctx, hints, minutes):
            bad.append(name)
    if bad:
        raise _OP._OpError(409, "%d 条%s（%s）" % (len(bad), _P.JOB_LIMIT_REJECTION, "、".join(bad[:5])))


def hist_after_reset(rows, resets, *, dur=False):
    """按历史水印过滤旧样本，资源读全部规则，时长只读 dur=True 的规则：
    - 匹配口径：rule["project"] == h 的项目（同 hist_key）；
      - 若 rule.get("all_tags") is True（且 tag/name 为空），匹配该项目所有记录（含无 tag 与任意 tag）；
      - 否则若 rule["tag"] 非空则 h.get("tag") == rule["tag"]，若 rule["name"] 非空则 base_name(h.get("name") or "") == rule["name"]
        （未标 all_tags 且 tag 与 name 全空规则跳过）；
    - 记录结束时刻（t1，兼容 e）严格早于任意匹配水印的 t 时过滤；t1 >= t 的新记录保留；
    - 仅过滤估算输入，不改原始用量行。"""
    if not rows or not resets:
        return rows
    valid = []
    for r in resets:
        if isinstance(r, dict) and r.get("t") is not None and (not dur or r.get("dur") is True):
            rule = _P.hist_reset_rule(r, r["t"])
            if rule:
                valid.append(rule)
    if not valid:
        return rows
    out = []
    for h in rows:
        _, proj, hname = _C.hist_key(h, "name")
        t1 = h.get("t1") if h.get("t1") is not None else (h.get("e") or 0)
        htag = h.get("tag")
        drop = False
        for r in valid:
            if r["project"] != proj:
                continue
            if r.get("all_tags") is not True:
                if r.get("tag") and htag != r["tag"]:
                    continue
                if r.get("name") and hname != r["name"]:
                    continue
            if t1 < r["t"]:
                drop = True
                break
        if not drop:
            out.append(h)
    return out


def _resource_keys(r, queue=True):
    kinds = (("tag_name", "tag") if r.get("tag") else ()) + ("name",)
    return _C.hist_keys(r, kinds + (("queue",) if queue and r.get("queue") else ()))


def _resource_history(ix, keys, r, *, tuning=False):
    """估算与显存提醒共用历史窗口和 OOM 下限。仅提醒排除估算显存。"""
    ok = lambda h: not h.get("oom") and (_P.exit_ok(h) or (h.get("min") or 0) >= 5)     # noqa: E731 — 跑成功的，或跑了 5 分钟以上、不是 OOM 的（没跑成功的只能抬高：peak_rows）
    label = {"tag_name": "同 tag 同名", "tag": "同 tag", "name": "同名", "queue": "同队列"}
    rpeak = None                                  # 内存取自的那一档历史：(档, 记录)
    vpeak = None                                  # 显存取自的那一档历史：(档, 记录)（跳过 MPS 等 vram_peak=None 的记录）
    floor = {"vram": (0.0, ""), "ram": (0.0, "")}         # OOM 后的下限：(GiB, 来源)
    tn_has = {"vram": False, "ram": False}        # tag_name 档对该资源是否已有自身画像（跑成功 / 有效峰值 / 自身 OOM）：有则不继承粗粒度 tag 档 OOM 下限
    cpu = (_M.job_cpus(r["cpus"]), "提示值") if r.get("cpus") is not None else None
    shrink = None                                 # 写了 cpus= 时，同 tag 同名 › 同 tag › 同名第一档有峰值的历史：(kind, 中文标签, rows)
    for k in keys:
        kind = k[0]
        rows = ix.rows(k)                         # hist 按结束时刻排好（load_hist），索引里各组保持先后
        same = [h for h in rows if ok(h)]
        hrs = peak_rows(same, "ram_peak", rows)
        if hrs and rpeak is None:
            rpeak = (kind, hrs)
        vs = same
        if tuning:
            vs = [h for h in same if not h.get("vram_estimated")
                  and not any(str(g).startswith("mps-") for g in h.get("gpus") or ())]
        hvs = peak_rows(vs, "vram_peak", rows)
        if hvs and vpeak is None:
            vpeak = (kind, hvs)
        cr = peak_rows(same, "cores_peak")
        cs = [h["cores_peak"] for h in cr]
        if cs and cpu is None:
            cpu = (cpu_from_peak(max(cs)), "%s 近 %d 次峰值 ×1.1" % (label[kind], len(cs)))
        if kind == "queue":
            continue
        if cr and shrink is None:
            shrink = (kind, label[kind], cr)
        last = max((i for i, h in enumerate(rows) if h.get("rc") == "0"), default=-1)   # 只认真跑成功的：跑了 5 分钟后被停下、别的错误退出的不算资源够了
        if kind == "tag_name":
            if last >= 0 or hrs:
                tn_has["ram"] = True
            if last >= 0 or hvs:
                tn_has["vram"] = True
        for h in rows[last + 1:]:
            f = h.get("oom")
            if f not in floor:
                continue
            if kind == "tag" and tn_has[f]:
                continue
            if kind == "tag_name":
                tn_has[f] = True
            e = (h.get("est") or {}).get(f) or 0.0
            pk = _peak_val(h, "vram_peak") if f == "vram" else h.get("ram_peak") or 0
            for v, s in ((2 * e, "放行时估 %.1f GiB ×2" % e), (1.1 * pk, "OOM 时峰值 %.1f GiB ×1.1" % pk)):
                if round(v, 2) > floor[f][0]:
                    floor[f] = (round(v, 2), "%s 上次 OOM：%s" % (label[kind], s))
    return label, rpeak, vpeak, floor, cpu, shrink


def _cache_put(cache, key, value, limit):
    """按插入顺序成批淘汰，避免满载后每次写入都扫描字典前端的空槽。"""
    if len(cache) >= limit and key not in cache:
        for old in list(itertools.islice(cache, max(1, limit // 8))):
            del cache[old]
    cache[key] = value


def _live_samples(r, key, live):
    # 资源首档即带标签的同变体或无标签的同名组，收缩计算和版本比较共用筛选结果。
    if not live or r.get("cpus") is None or _M.job_cpus(r["cpus"]) < 2:
        return []
    return [h for h in live if h.get("cores_peak") is not None and _C.hist_key(h, key[0]) == key]


def estimate(hist, r, live=None, resets=None, deps=None):
    """资源估计：显存、内存取同类任务最近几次峰值的最大值 × 1.1，及单跑（同卡没有别的任务）时的平均 GPU 利用率。只看量到了用量的记录。worker 准入、推演与 fit 都用它。
    显存、内存逐项依次看（#61、#282、#785）：同 tag 下去种子同名（tag_name）› 同 tag › 去掉种子编号后同名的历史 › 清单写的提示值（vram=、ram=，> 0 才算写了）
    › 同一条队列的历史（同一份清单里可以是完全不同的任务，最弱，不盖过明写的提示值）› 0。这样同一批次 tag 下的轻量变体已有自身历史时不被重变体污染，
    尚无自身历史的新变体仍可回退到同 tag；但若带 tag 的新变体尚无自身 tag_name 精确历史而回退到粗粒度历史档（tag / name），且清单显式申报的 vram= / ram=
    显著高于该旧历史估算值（vram >= 2×hist 且差值 >= 4 GiB；ram >= 2×hist 且差值 >= 8 GiB，_hint_guard_hit），则改按清单提示值保守估算（util 置空，
    fit / par_more 经 is_hint_src 按无实测提示值隔离），跑出首条自身实测后自动命中 tag_name 切回实测历史。“近几次”按跑成功的数，跑满 5 分钟后失败的（非 OOM）
    只在比这几次里最旧的新时参与取最大值：没跑完的峰值只是下限，只能抬高、不占名额（peak_rows，#134）。
    连续瘦身离群淘汰（#294）：内存/显存窗口内若最近连续 OUTLIER_DROP_N（3）次跑成功且非 OOM 的记录（及期间/之后非 OOM 记录）峰值均严格低于窗口全量最大值的 OUTLIER_DROP_FRAC（50%），
    且这批记录之间及之后没有同资源 OOM，认定负载已稳定瘦身，截断旧离群高点、仅按瘦身后的连续低峰计算 max × 1.1。来源：显存 src、内存 ram_src；util 跟着显存的来源走
    （显存用的是提示值时为 None，不拿别的任务的利用率）。
    CPU（cpus 整数核，job_cpus 取整；cpu_src 来源）：清单的 cpus= 优先（来源“提示值”），否则同类（同 tag 同名 › 同 tag › 同名 › 同队列）近几次 1 分钟峰值核数（cores_peak，
    期 1 起才记，旧行当没有历史）的最大值 × 1.1，都没有按 CPU_DEFAULT（#4 维护者定：cpus= 优先于历史，历史优先于缺省）。
    写了的 cpus= 同类实测明显低于它时只收小记账（cpu_shrink，#91、#292）：支持完赛历史（≥ CPU_SHRINK_N 次）与同变体在跑满稳定观察期的实测轨迹（live，live_cpu_rows），
    cpus 是记账核数，cpus_set 记下清单写的值（开跑仍按它给，cpu_threads）。
    OOM 后抬高（#62、#282）：用量行标了 oom 的（finish 经 oom_of 记）不进历史（它的峰值是被当时可用的量截住的）；同 tag 同名、同 tag、同名各档里，
    取这一档最近一次跑成功之后的 OOM 记录，给 OOM 的那一项（vram 或 ram）一个下限 max(那次放行时的估计 est × 2, 那次的峰值 × 1.1)，几条取大；
    其中粗粒度同 tag 档的 OOM 下限仅在该变体在同 tag 同名档尚无自身画像（无跑成功记录、且对该项无有效峰值及自身 OOM）时才回退采纳，避免重变体 OOM 污染已有自身样本的轻变体；
    这一项的估计 = max(上面按顺序取的值, 下限)，提示值写小了的同样抬高。连续 OOM 连续翻倍（每条的 est 已含上一次的下限），封顶照 card_need、ram_need；
    这一档有一次新的跑成功（退出码 0；跑了 5 分钟后被停下、别的错误退出的不算）就回到按实测估。同队列一档的 OOM 不算（同一份清单里可以是完全不同的任务）。来源是下限时 util 为 None。"""
    ix = hist_index(hist, resets)
    keys = _resource_keys(r)
    if deps is not None:
        deps.update(keys)
    mk = (r["project"], r.get("tag"), keys[0][-1], r.get("root"), r.get("queue"), r.get("cpus"), r.get("vram"), r.get("ram"))
    live_rows = _live_samples(r, keys[0], live)
    version = (ix.ver(keys), tuple((h["cores_peak"], h.get("give")) for h in live_rows))
    cached = ix.est.get(mk)
    if cached and cached[0] == version:
        return dict(cached[1])
    label, rpeak, vpeak, floor, cpu, shrink = _resource_history(ix, keys, r)
    cpu = cpu or (_C.CPU_DEFAULT, "缺省 %d 核" % _C.CPU_DEFAULT)
    set_ = None
    if is_hint_src(cpu[1]):
        if shrink or live_rows:
            # 本变体已有自身在跑稳定轨迹而历史只命中粗粒度 tag 档时，优先采用自身在跑轨迹（#282 变体隔离）
            if live_rows and (not shrink or shrink[0] == "tag"):
                s_label, h_rows, l_rows = label[keys[0][0]], [], live_rows
            else:
                s_label, h_rows, l_rows = shrink[1], shrink[2], live_rows
            all_rows = h_rows + l_rows
            n = cpu_shrink(cpu[0], all_rows)
            if n is not None:
                pk_max = max(h["cores_peak"] for h in all_rows)
                who = ("近 %d 次+在跑 %d 个" % (len(h_rows), len(l_rows)) if h_rows and l_rows
                       else "近 %d 次" % len(h_rows) if h_rows else "在跑 %d 个" % len(l_rows))
                set_, cpu = cpu[0], (n, "清单 cpus=%d 偏大：%s %s峰值 %.1f 核 ×1.1（开跑仍给 %d 核）"
                                     % (cpu[0], s_label, who, pk_max, cpu[0]))
    out = {}
    rv, rr = r.get("vram") or 0.0, r.get("ram") or 0.0
    if rpeak and (rpeak[0] != "queue" or not rr):
        rkind, rhs = rpeak
        rsrc = "%s 近 %d 次峰值 ×1.1" % (label[rkind], len(rhs))
        hr = round(1.1 * max(h["ram_peak"] or 0 for h in rhs), 2)
        if _hint_guard_hit(r, rkind, hr, rr, _C.HINT_GUARD_RAM_GB):
            out["ram"] = rr
            out["ram_src"] = "提示值（清单 ram=%g GiB 显著高于%s %.1f GiB，无自身实测前保守估算）" % (rr, "同 tag 历史" if rkind == "tag" else "同名历史", hr)
        else:
            out["ram"], out["ram_src"] = hr, rsrc
    else:
        out["ram"], out["ram_src"], rsrc = rr, "提示值", None
    if vpeak and (vpeak[0] != "queue" or not rv):
        vkind, vhs = vpeak
        vsrc = "%s 近 %d 次峰值 ×1.1" % (label[vkind], len(vhs))
        hv = round(1.1 * max(_peak_val(h, "vram_peak") for h in vhs), 2)
        if _hint_guard_hit(r, vkind, hv, rv, _C.HINT_GUARD_VRAM_GB):
            out["vram"] = rv
            out["src"] = "提示值（清单 vram=%g GiB 显著高于%s %.1f GiB，无自身实测前保守估算）" % (rv, "同 tag 历史" if vkind == "tag" else "同名历史", hv)
            vsrc, v_util = None, None
        else:
            solo = [h["gpu_util"] for h in vhs if h.get("gpu_util") is not None and _P.solo_gpu(h)]
            out["vram"], out["src"] = hv, vsrc
            v_util = round(sum(solo) / len(solo)) if solo else None
    elif rpeak and not rv and not any(
            "vram_card_peak" in h or any(str(u).startswith("mps-") for u in (h.get("gpus") or ())) for h in rpeak[1]):
        # 仅兼容缺少单卡峰值字段的旧记录。新记录显式写空时，内存历史不能充当显存历史。
        out["vram"], out["src"], vsrc, v_util = 0.0, rsrc, None, None
    else:
        out["vram"], out["src"], vsrc, v_util = rv, "提示值", None, None
    for f, s in (("vram", "src"), ("ram", "ram_src")):
        if floor[f][0] > out[f]:
            out[f], out[s] = floor[f]
    out["util"] = v_util if vpeak and out["src"] == vsrc else None
    result = dict(out, cpus=cpu[0], cpu_src=cpu[1], **({"cpus_set": set_} if set_ else {}))
    _cache_put(ix.est, mk, (version, result), _EST_MAX)
    return dict(result)


def cpu_shrink(n, rows):
    """清单写了 cpus=n、同类实测样本 rows（完赛/跑满 5 分钟非 OOM 历史，和/或满 CPU_LIVE_SHRINK_S 的在跑同变体轨迹）低于它时，
    没开跑的行按实测峰值加裕量连续收敛记账（#91、#292）；不收小为 None。要至少 CPU_SHRINK_N 条，且每一条都满足：那次实际导出的核数
    （give，即开跑时的 LABMON_CPUS：按那台的配额封顶过，#99）不少于 n——量到的峰值才是在至少这么多线程下跑出来的；在配额小的主机上跑的、
    把 cpus= 改大以后的旧行、没记 give 的行（#99 之前的）都不算数。
    记账取全部样本峰值最大值按 cpu_from_peak 估，至少比 n 小 CPU_SPARE_MIN（1 核）即收小。
    只收记账：开跑仍按 n 给（cpu_threads），运行中照旧 max(估计, 实测) 与 #65 回收。"""
    if n < 2 or len(rows) < _C.CPU_SHRINK_N:
        return None
    for h in rows:
        give, pk = h.get("give"), h.get("cores_peak")
        if give is None or give < n or pk is None:
            return None
    m = cpu_from_peak(max(h["cores_peak"] for h in rows))
    return m if n - m >= _C.CPU_SPARE_MIN else None


ran_ok = _P.ran_ok


def trusted(q):
    """实际/估时 q 在 RATIO_OK 里：当时的估时可信（duration 才拿它折算改过的估时、借给别的名字，#134）。"""
    return _C.RATIO_OK[0] - 1e-9 <= q <= _C.RATIO_OK[1] + 1e-9


def _peak_val(h, f):
    """单条用量记录的峰值口径（与 estimate 一致，#889）：vram_peak 优先取单卡最高显存峰值 vram_card_peak（MB → GiB），
    并与总峰值均摊下界 vram_peak / 卡数取 max（数学上 max_i v_i >= sum(v_i) / n_g 恒成立，防升级接管等部分历史低估，
    同时兼容旧历史无 vram_card_peak 时回退均摊，登记于 docs/concepts.md，2027-01-10 后可删）；ram_peak / cores_peak 取原值。"""
    if f == "vram_peak":
        ng = max(1, len(h.get("gpus") or ()) or int(h.get("ngpu") or 1))
        avg = (h.get("vram_peak") or 0.0) / 1024.0 / ng
        cp = h.get("vram_card_peak")
        if cp is not None:
            return max(float(cp) / 1024.0, avg)
        return avg
    return float(h.get(f) or 0.0)


def peak_rows(rows, f, full=None):
    """estimate 取峰值 f（ram_peak、vram_peak、cores_peak）的那几条：rows 是同一档跑成功或跑满 5 分钟、非 OOM 的记录（按结束排好）。
    取有 f 的里最近 HIST_N 次跑成功的（exit_ok），比其中最旧那条新的没跑成功的也带上：没跑完的峰值只是下限，只能抬高、不占近几次的名额（#134）；
    这一档没有跑成功的，照旧取最近 HIST_N 条。
    连续瘦身离群淘汰（#294，仅内存/显存）：若窗口内自最后一个 >= max × OUTLIER_DROP_FRAC 的记录（且不早于该档全量 full 中最近一次同资源 OOM）
    之后至少有连续 OUTLIER_DROP_N 条跑成功的记录，且期间及之后无高点与同资源 OOM，则截断旧离群高点，仅返回这段连续低峰记录。"""
    if f == "vram_peak":
        hs = [h for h in rows if h.get("vram_card_peak") is not None or h.get("vram_peak") is not None]
    else:
        hs = [h for h in rows if h.get(f) is not None]
    good = [i for i, h in enumerate(hs) if _P.exit_ok(h)][-_C.HIST_N:]
    win = hs[good[0]:] if good else hs[-_C.HIST_N:]
    if not win or f not in ("ram_peak", "vram_peak"):
        return win
    hi = max(_peak_val(h, f) for h in win)
    if hi <= 0:
        return win
    lim = hi * _C.OUTLIER_DROP_FRAC - 1e-9
    cut = max(i for i, h in enumerate(win) if _peak_val(h, f) >= lim) + 1
    if full:
        oom_kind = "ram" if f == "ram_peak" else "vram"
        last_oom = max((i for i, h in enumerate(full) if h.get("oom") == oom_kind), default=-1)
        if last_oom >= 0:
            after_oom = {id(h) for h in full[last_oom + 1:]}
            cut = max(cut, next((i for i, h in enumerate(win) if id(h) in after_oom), len(win)))
    tail = win[cut:]
    if sum(1 for h in tail if _P.exit_ok(h)) >= _C.OUTLIER_DROP_N:
        return tail
    return win


def rec_conc(h):
    """一条用量记录跑的时候同卡平均有几条 labmon 任务（含自己，measure 记的 conc，#67；不用卡或未记录时为 None）。"""
    c = h.get("conc")
    if _num_ok(c) and c > 0:
        return float(c)
    return None


def near(hs, k, n, need=1):
    """按同卡并行数挑记录（duration 用）：知道并行数的里按比例的差 |c − k| / k 取与 k 最接近的那一档（差不超过最接近的那条再多 NEAR_TOL），
    这一档不到 need 条时放宽到第 need 近的那条再多 NEAR_TOL；取其中最新的 n 条。同类那一支 need=1（有一条并行数对得上的就用它），
    借比值的各档 need=2（各档至少要 2 条）。以前按绝对差“最接近的 + 1”，1 条与 2 条并行总落在一起，k=1 也取挤着跑的（#138）。
    都不知道并行数（如不用卡或未记录 conc）时取最新的 n 条。保持原来的先后。"""
    known = [(h, abs(c - k) / k) for h in hs for c in [rec_conc(h)] if c is not None]
    if not known:
        return hs[-n:]
    ds = sorted(d for _, d in known)
    lim = ds[0] + _C.NEAR_TOL
    if sum(d <= lim + 1e-9 for d in ds) < need:
        lim = ds[min(need, len(ds)) - 1] + _C.NEAR_TOL
    return [h for h, d in known if d <= lim + 1e-9][-n:]


def conc_key(k):
    """同卡并行数取整、封顶到 [1, CONC_MAX]：Worker.dur_k 按它缓存，queue_durs 的缓存键也按它（k_of 是按时间加权的小数，每轮都在变）。"""
    return min(_C.CONC_MAX, max(1, int(round(k))))


def run_tot(running, eta, eta_t, prog=()):
    """在跑任务按日志进度估的总时长 {(项目, 同类名): [(任务, 分钟)]}：看板写来的预计结束（eta.json 的 jobs，写的时刻 eta_t 在任务开始之后才算）− 开始 − 累计挂起。
    只认看板标进 eta.json 的 prog（真正按日志进度外推，#149）的任务。
    同类还没有跑完的时，排队的按它估（duration 的 run，#67）。占位任务不算（它没有日志进度）。Worker.run_tot 与 fit（读状态里的 running）共用。"""
    out = {}
    for j in running:
        k = "%s|%s" % (j.get("project"), j["name"])
        if _C.is_hold(j["name"]) or k not in prog:
            continue
        e = eta.get(k)
        sus = _M.job_sus(j, e) if e and e > j["t0"] else 0.0
        if e and eta_t >= j["t0"] and e > j["t0"] + sus:
            out.setdefault((j.get("project"), _C.base_name(j["name"])), []).append((j["name"], round((e - j["t0"] - sus) / 60)))
    return out


def _sample_c_ref(rows):
    """命中样本实际同卡并发度基准（中位数，夹紧至 [1.0, CONC_MAX]；无 conc 或 <= 1.05 按 1.0，#962）。"""
    cs = [c for c in map(rec_conc, rows or ()) if c is not None]
    if not cs:
        return 1.0
    m = max(1.0, min(float(_C.CONC_MAX), float(statistics.median(cs))))
    return round(m, 2) if m > 1.05 else 1.0


def dur_c_ref(d):
    """提取 duration() 返回字典中的参考并发度 c_ref（唯一实现，缺省或无效按 1.0，#962）。"""
    if isinstance(d, dict):
        v = d.get("c_ref")
        if _num_ok(v) and float(v) > 1.05:
            return min(float(_C.CONC_MAX), float(v))
    return 1.0


def with_cut(d, hi=None, why=None, m=_C.DUR_MARGIN, c_ref=1.0):
    """给 duration 的结果补上截止前的准入用的时长（分钟，已含余量）cut 与说明 cut_src（#139）：中间值 × 余量 m；
    同类历史给的再与 hi（同类挑出的那几次里最长的，why 是它的说法）取大——同类波动大时中间值 × 1.2 盖不住慢的那几次。
    若命中样本测自同卡并发度 c_ref > 1.05，附带可选键 c_ref 供 Processor-Sharing 相对倍率归一化（#962）。返回 d。"""
    c = d["min"] * m
    d["cut"], d["cut_src"] = (hi, "%s（中间值 %.0f）" % (why, d["min"])) if hi is not None and hi > c + 1e-9 else (c, "%.0f × 余量 %g" % (d["min"], m))
    if _num_ok(c_ref) and float(c_ref) > 1.05:
        d["c_ref"] = round(min(float(_C.CONC_MAX), float(c_ref)), 2)
    return d


def borrowable(pr):
    """借比值的一档里能借的记录（#139）：实际/估时 在 RATIO_OK 里的照借；不在里面的只在离这一档的中位数不超过 3 倍（同 RATIO_OK 的宽度）、
    且这样的记录至少来自 2 个同类（base_name）时才借——项目一贯少估（或多估）3 倍以上时各类任务都偏，照借；#134 的一次写错只在一个同类上
    （它跑了几次都偏 ×11），不借。以前按绝对区间一律不借，一贯偏 ×4 的项目新任务反而按清单估时。"""
    if not pr:
        return pr
    qs = [h["min"] / h["est_min"] for h in pr]
    m = statistics.median(qs)
    odd = {_C.base_name(h.get("name") or "") for h, q in zip(pr, qs) if not trusted(q) and trusted(q / m)}
    return [h for h, q in zip(pr, qs) if trusted(q) or (len(odd) >= 2 and trusted(q / m))]


def gpus_of(hs):
    """记录里的 GPU 型号（duration 借别的型号时写进依据）。"""
    return "、".join(sorted({h["gpu"] for h in hs if h.get("gpu")}))


def _scale_rows(rows, e):
    """在挑并发近邻前去掉跨尺度放大的样本，免得短任务占满窗口。实测已达到目标估时的低估仍可信。"""
    if not e or e < _C.RATIO_SCALE_MIN_EST:
        return rows
    return [h for h in rows if not (h.get("est_min") and e >= h["est_min"] * _C.RATIO_SCALE_JUMP
                                    and h["est_min"] < h["min"] < e)]


def _est_dur(cls, e, margin=_C.CUT_EST_MARGIN, src="清单估时"):
    """沿用清单分钟数，不带入未采信样本的参考并发度。"""
    return with_cut({"min": e, "src": src, "k": None, "cls": cls, "same": False}, m=margin)


def same_dur(hs, r, e, k, other=False, scale=None, src_model=None, model=None, host=None):
    """duration 的同类那一支（hs 是可用的记录）：同类近 HIST_N 次（按并行数挑）。这一个与记录都有估时就按 实际/估时 的中位数折算
    （估时与现在相同的优先），否则取实际用时的中位数；估时改过、旧比值又不在 RATIO_OK 里时也取实际用时（#134）。
    other：hs 是别的型号的记录（#139）——速度不同，只借比值（要这一个有估时）、不用实际用时，截止余量按 CUT_EST_MARGIN。
    scale：跨卡型速度比 speed_ratio(target/src)（#920）——先按同口径完成估时缩放/实际用时解释源卡历史，再乘 scale 并按 CUT_EST_MARGIN 取 cut。没有为 None。"""
    cls = _C.base_name(r["name"])
    rows = [h for h in hs if _C.base_name(h.get("name") or "") == cls][-_C.RATIO_N:]
    same = near(_scale_rows(rows, e), k, _C.HIST_N)
    if not same:
        return None
    def _clamp_meta(rows, hmax):
        if other or scale is not None or len(rows) < _C.SKEW_MIN_SAMPLES:
            return {}
        if model and all(h.get("gpu") == model for h in rows):
            return {"hist_n": len(rows), "hist_max": round(hmax, 1), "hist_gpu": model}
        if host and all(h.get("host") == host for h in rows):
            meta = {"hist_n": len(rows), "hist_max": round(hmax, 1), "hist_host": host}
            def _is_cpu_row(h):
                if h.get("gpu"):
                    return False
                ng, gs = h.get("ngpu"), h.get("gpus")
                if ng is None and gs is None:
                    return False
                if ng is not None and not (isinstance(ng, int) and not isinstance(ng, bool) and ng == 0):
                    return False
                if gs is not None and not (isinstance(gs, list) and len(gs) == 0):
                    return False
                return True
            if all(_is_cpu_row(h) for h in rows):
                meta["hist_cpu"] = True
            return meta
        return {}
    cs = [c for c in map(rec_conc, same) if c is not None]
    par = "（同卡并行约 %g 条）" % round(statistics.median(cs), 1) if cs and max(cs) > 1.05 else ""
    ks = [(h, h["est_min"], h["min"] / h["est_min"]) for h in same if h.get("est_min")]
    off = None
    if e and ks:
        cur = [(h, q) for h, x, q in ks if abs(x - e) < 1e-6]     # 估时与现在一样的优先：改过估时后跑过一次就以新的为准
        used = cur or [(h, q) for h, _, q in ks]
        qs = [q for _, q in used]
        q = statistics.median(qs)
        if cur or trusted(q):
            # 同型号同估时直接采用实测中位数和最长值，只有外推才限制倍率。
            peak = max(qs)
            limit = ""
            if (not cur or other or scale is not None) and peak > _C.RATIO_CAP:
                q = min(q, _C.RATIO_CAP)
                peak = _C.RATIO_CAP
                limit = "（倍率封顶）"
            hi = e * peak
            cr_used = _sample_c_ref([h for h, _ in used])
            if scale is not None:
                sm = src_model or gpus_of(same)
                m = e * q * scale
                return with_cut({"min": m, "src": "由 %s 同类近 %d 次%s实际/估时 ×%.2f 按速度比 ×%.2f 换算" % (sm, len(qs), par, q, scale),
                                 "k": round(m / e, 3), "cls": cls, "same": False},
                                hi * scale, "%s 同类近 %d 次里最长按速度比换算%s" % (sm, len(qs), limit), _C.CUT_EST_MARGIN, c_ref=cr_used)
            pfx = "别的型号 %s 上" % gpus_of(same) if other else ""
            meta = _clamp_meta([h for h, _ in used], hi)
            return with_cut({"min": e * q, "src": "%s同类近 %d 次%s 实际/估时 ×%.2f" % (pfx, len(qs), par, q), "k": round(q, 3), "cls": cls, "same": not other, **meta},
                            hi, "%s同类近 %d 次里最长的%s" % (pfx, len(qs), limit), _C.CUT_EST_MARGIN if other else _C.DUR_MARGIN, c_ref=cr_used)
        off = q                                              # 当时的估时与实际差 3 倍以上（写错了）：不拿比值放大改过的估时，按实际用时（#134）
    if other:
        return None
    ms = [h["min"] for h in same]
    cr_same = _sample_c_ref(same)
    if scale is not None:
        sm = src_model or gpus_of(same)
        m = statistics.median(ms) * scale
        return with_cut({"min": m, "src": "由 %s 同类近 %d 次%s按速度比 ×%.2f 换算%s" % (sm, len(same), par, scale, "（当时估时与实际差 ×%.1f，不按比值折算）" % off if off else ""),
                         "k": round(m / e, 3) if e else None, "cls": cls, "same": False},
                        max(ms) * scale, "%s 同类近 %d 次里最长按速度比换算" % (sm, len(same)), _C.CUT_EST_MARGIN, c_ref=cr_same)
    m = statistics.median(ms)
    meta = _clamp_meta(same, max(ms))
    return with_cut({"min": m, "src": "同类近 %d 次%s实际用时%s" % (len(same), par, "（当时估时与实际差 ×%.1f，不按比值折算）" % off if off else ""),
                     "k": round(m / e, 3) if e else None, "cls": cls, "same": True, **meta}, max(ms), "同类近 %d 次里最长的" % len(same), c_ref=cr_same)


def ratio_dur(hs, r, e, k, ix, other=False):
    """duration 借别的名字的 实际/估时 那一支（#113/#962）：同 tag › 同名字前缀（GROUP_RE，同看板自动归组）› 同一清单 › 本项目，
    从近 2×RATIO_N 条先筛尺度，再按并行数挑 RATIO_N 条。按原比值判断能否借用，封顶后取中位数。
    细档混有短任务时优先采信留下的正式样本；只有短任务则继续找可比历史，找不到才按原估时。
    冷启动反方向冲突抑制（#962）：细粒度档已有 1 条完赛样本（或 >=2 条且全部 <1.0 被过滤）且与回退到的粗粒度比值方向冲突时，
    停用反向粗粒度倍率，将细粒度观测夹紧至 RATIO_OK 后向先验 1.0 等权收缩，同时 cut 守住不低于清单估时 e；
    other：hs 是别的型号的记录（#139），截止余量按 CUT_EST_MARGIN。没有为 None。"""
    pre = lambda n: (_C.GROUP_RE.match(n or "") or [None])[0]   # noqa: E731 — 名字前缀，没有 _ 或 - 的为 None
    rated, by = ix.tiers(hs)                      # hs 里有估时的行与按 tag、名字前缀、清单分好的组（HistIndex，#598）
    tiers = ([("同 tag %s " % r["tag"], ("tag", r["tag"]))] if r.get("tag") else []) \
        + ([("同前缀 %s " % pre(r["name"]), ("pre", pre(r["name"])))] if pre(r["name"]) else []) \
        + ([("同一清单", ("q", r["root"], r["queue"]))] if r.get("root") and r.get("queue") else []) \
        + [("本项目", None)]
    sub, fine_seen, guard = None, False, None
    margin = _C.CUT_EST_MARGIN if other else _C.DUR_MARGIN
    for label, tk in tiers:
        rows = (rated if tk is None else by.get(tk, []))[-2 * _C.RATIO_N:]
        comparable = _scale_rows(rows, e)
        jumped = len(comparable) < len(rows)
        if jumped and tk is not None and len(rows) >= 2 and guard is None:
            guard = label
        raw = near(comparable, k, _C.RATIO_N, 2)
        pr = borrowable(raw)
        if jumped and tk is None and len(pr) < 2 and fine_seen and guard is None:
            # 新清单已有可比证据，项目档不足两条时仍按原规则核对偏差方向（#962）。
            pr = borrowable(near(rows, k, _C.RATIO_N, 2))
        if len(pr) >= 2 or (tk is not None and jumped and len(pr) == 1):
            q = statistics.median(min(_C.RATIO_CAP, h["min"] / h["est_min"]) for h in pr)
            if sub is not None:
                s_lab, s_rows, q_sub = sub
                if (q > 1.0 + 1e-6 and q_sub <= 1.0 + 1e-6) or (q < 1.0 - 1e-6 and q_sub >= 1.0 - 1e-6):
                    q_obs = max(_C.RATIO_OK[0], min(_C.RATIO_OK[1], q_sub))
                    q_eff = 0.5 * (1.0 + q_obs)
                    pfx = "别的型号 %s 上" % gpus_of(s_rows) if other else ""
                    return with_cut(
                        {"min": e * q_eff, "src": "%s%s冷启动 %d 个样本与%s反向，收缩 实际/估时 ×%.2f" % (pfx, s_lab, len(s_rows), label, q_eff),
                         "k": round(q_eff, 3), "cls": _C.base_name(r["name"]), "same": False},
                        hi=e, why="冷启动保守下界（清单估时）", m=_C.CUT_EST_MARGIN, c_ref=_sample_c_ref(s_rows),
                    )
            return with_cut({"min": e * q, "src": "%s%s近 %d 个 实际/估时 ×%.2f" % ("别的型号 %s 上" % gpus_of(pr) if other else "", label, len(pr), q),
                             "k": round(q, 3), "cls": _C.base_name(r["name"]), "same": False},
                            m=margin, c_ref=_sample_c_ref(pr))
        if tk is None:
            if guard:
                return _est_dur(_C.base_name(r["name"]), e, margin, guard + "短任务不放大清单估时")
            if jumped and len(rows) >= 2:  # 本项目无可比样本，不再穿透到别的型号放大
                return _est_dur(_C.base_name(r["name"]), e)
        elif raw:
            if len(pr) == 1:
                if sub is None:
                    sub = (label, pr, pr[0]["min"] / pr[0]["est_min"])
                fine_seen = True
            else:
                qs_raw = [h["min"] / h["est_min"] for h in raw]
                if len(raw) == 1 or all(x < 1.0 for x in qs_raw):
                    if sub is None:
                        sub = (label, raw, statistics.median(qs_raw))
                    fine_seen = True
                elif any(h["min"] >= e for h in raw):
                    fine_seen = True
    return None


def speed_ratio(hist, target_model, src_model, resets=None):
    """跨卡型相对速度比 target/src（#920，委托 HistIndex 缓存）。"""
    return hist_index(hist, resets, dur=True).speed_ratio(target_model, src_model)


def dur_tier(d):
    """duration() 返回结果的证据置信档位（唯一实现，供异构池目标机估时回退比较，#920）：
    0=无解(None), 1=纯清单兜底(清单估时), 2=它类比值(ratio_dur),
    3=跨卡同类比值/同类在跑进度, 4=目标卡同类历史/跨卡速度比换算(或精简测试桩)。
    使用严格固定前缀锚点而非裸子串，防止用户自定义 tag/任务名前缀（如 tag='同类'/'按速度比'）污染分级。"""
    if not isinstance(d, dict) or d.get("min") is None:
        return 0
    src = d.get("src")
    if src is None:
        return 4
    if src == "清单估时":
        return 1
    if d.get("same") or (src.startswith("由 ") and " 同类近 " in src and "按速度比" in src) or (
        src.startswith("同类其它型号卡在跑的 ") and src.endswith("按速度比换算")
    ):
        return 4
    if src.startswith("同类") or (src.startswith("别的型号 ") and " 上同类近 " in src):
        return 3
    return 2


def fallback_run_dur(hist, project, host=None, model=None, pol=None, resets=None):
    """推演释放层无估时/无历史在跑任务的分层统计寿命（分钟，#920，不改真准入 run_end）：
    同项目近期中位数（优先同型号）› 同人近期中位数 › 同主机近期中位数 › 全池近期中位数 › FALLBACK_RUN_MIN。"""
    ix = hist_index(hist, resets, dur=True)
    pick = lambda rows: [h["min"] for h in rows if not _C.is_hold(h.get("name")) and (h.get("min") or 0) > 0][-20:]
    if project:
        prows = ix.ok.get(project) or ()
        if model:
            same_m = pick([h for h in prows if h.get("gpu") == model])
            if same_m:
                return float(statistics.median(same_m))
        pm = pick(prows)
        if pm:
            return float(statistics.median(pm))
        own = (pol or {}).get("own") or {}
        who = own.get(project)
        if who:
            urows = [h for p, rs in ix.ok.items() if own.get(p) == who for h in rs[-20:]]
            urows.sort(key=lambda h: h.get("t1") or 0)
            um = pick(urows)
            if um:
                return float(statistics.median(um))
    if host:
        hm = pick(ix.ok_host.get(host) or ())
        if hm:
            return float(statistics.median(hm))
    am = pick(ix.ok_all)
    return float(statistics.median(am)) if am else float(_C.FALLBACK_RUN_MIN)


def fallback_run_end(j, now, hist, host=None, model=None, pol=None, sus=0.0, resets=None, marks=None):
    """推演释放层为非占位、t1 is None 在跑任务计算统计释放时刻（#920）：
    未超统计寿命取 t0 + sus + 寿命，已超时复用 pure.overrun_left 外推；占位任务返回 None。"""
    if not isinstance(j, dict) or j.get("hold") or _C.is_hold(j.get("name")):
        return None
    d_min = fallback_run_dur(hist, j.get("project"), host=host, model=model, pol=pol, resets=resets)
    t0 = j.get("t0")
    if not _num_ok(t0):
        return now + d_min * 60.0
    sus_v = float(sus) if _num_ok(sus) else 0.0
    end = float(t0) + sus_v + d_min * 60.0
    if end > now:
        return end
    if marks is not None:
        marks["est_overrun"] = True
    return now + _C.overrun_left(max(0.0, now - float(t0) - sus_v))


def duration(hist, r, model=None, k=1, run=None, deps=None, host=None, resets=None, *, require_eta=False):
    """成功估时、池上限和截止各用自己的依据。中断只抬高截止，拼卡只缩放原估时。"""
    ix = hist_index(hist, resets, dur=True)
    evidence = _P.admit_minutes(ix.admit, r, deps)
    e = r.get("est_min")
    if e is not None and not (_P._fin(e) and e > 0):
        r = dict(r, est_min=None)
    d = _duration(ix, r, model, k, run, deps, host)
    if d is None and require_eta:
        return None
    floor = ix.interrupt_floor(r, model, deps)
    if d is None:
        # 只有下界也能排除过短的租期，但不能冒充 ETA 或放宽要求已知估时的截止。
        if not floor:
            return dict(min=None, cut=None, admit_min=evidence) if evidence else None
        d = dict(min=None, cut=0.0, src="无完赛估时", same=False)
    d["admit_min"] = evidence
    cut = d["cut"]
    if isinstance(cut, (int, float)) and floor > cut:
        d["cut_base"], d["cut"] = cut, floor
        d["cut_src"] = "同变体租约中断实跑下界"
    return d


def cut_info(d):
    """调度保留只有截止下界的行，忽略只有池上限依据的行。"""
    return d if d and d["cut"] is not None else None


def _duration(ix, r, model, k, run, deps, host):
    """任务要跑多久（分钟，中间值）：看板的预计时间与截止前的准入共用这一处。r 是请求（项目、名字、est_min，有的再带 tag、清单 root + queue）。依次看：
    - 同型号的同类（项目 + 去掉种子编号的名字）跑成功过的（same_dur）；
    - 同型号（含全池汇聚）同类在跑按日志进度估的总时长（run）；
    - 异型号同类完赛历史或在跑进度经跨卡型速度比 speed_ratio(target/src) 换算（#920，仅 GPU 任务）；
    - 异型号同类在跑进度（无速度比时降级沿用）；
    - 这一个有估时的：别的型号上同类的 实际/估时（#139）；同型号别的名字的 实际/估时（ratio_dur，#113）；别的型号别的名字的；
    - 清单的 est_min。"""
    cls, proj, e = _C.base_name(r["name"]), r["project"], r.get("est_min")
    if _C.is_hold(r["name"]):
        return _est_dur(cls, e, _C.DUR_MARGIN) if e else None
    if deps is not None:
        deps.add(("cls", proj, cls))
    d = same_dur(ix.cls(proj, cls, model), r, e, k, model=model, host=host)
    if d:
        return d
    run_same, run_other = [], []
    for item in run or ():
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            m_val, rm = item[0], item[1]
            if not model or not rm or rm == model:
                run_same.append(m_val)
            else:
                run_other.append((m_val, rm))
        else:
            run_same.append(item)
    if run_same:
        m = statistics.median(run_same)
        return with_cut({"min": m, "src": "同类在跑的 %d 个按进度估" % len(run_same), "k": round(m / e, 3) if e else None, "cls": cls, "same": False},
                        max(run_same), "同类在跑的 %d 个里最长的" % len(run_same))
    is_gpu = job_ngpu(r) > 0
    if model and is_gpu:
        if deps is not None:
            deps.add(("sr",))
        oth_cls = ix.cls(proj, cls, model, True)
        if oth_cls:
            by_m = {}
            for h in oth_cls:
                if h.get("gpu"):
                    by_m.setdefault(h["gpu"], []).append(h)
            for sm, srows in sorted(by_m.items(), key=lambda kv: (-len(kv[1]), kv[0])):
                sr = ix.speed_ratio(model, sm)
                if sr is not None:
                    d_sr = same_dur(srows, r, e, k, scale=sr, src_model=sm)
                    if d_sr:
                        return d_sr
        if run_other:
            conv = []
            for mv, sm in run_other:
                sr = ix.speed_ratio(model, sm)
                if sr is not None:
                    conv.append(mv * sr)
            if conv:
                m = statistics.median(conv)
                return with_cut({"min": m, "src": "同类其它型号卡在跑的 %d 个按速度比换算" % len(conv),
                                 "k": round(m / e, 3) if e else None, "cls": cls, "same": False},
                                max(conv), "同类其它型号卡在跑里最长的按速度比换算", _C.CUT_EST_MARGIN)
    if run_other:
        ms = [mv for mv, _ in run_other]
        m = statistics.median(ms)
        return with_cut({"min": m, "src": "同类在跑的 %d 个按进度估" % len(ms), "k": round(m / e, 3) if e else None, "cls": cls, "same": False},
                        max(ms), "同类在跑的 %d 个里最长的" % len(ms), _C.CUT_EST_MARGIN)
    if not e:
        return None
    if deps is not None:
        deps.add(("ok", proj))
    mine, other = ix.split(proj, model)
    d = same_dur(ix.cls(proj, cls, model, True), r, e, k, True) or ratio_dur(mine, r, e, k, ix) or ratio_dur(other, r, e, k, ix, True)
    return d or _est_dur(cls, e)


def shrunk_text(e):
    """labmon worker status 的运行、等待行末尾：按实测收小了 CPU 记账的（cpu_shrink，#91）写一句，别的为空。"""
    return "；CPU 按实测记 %d 核（清单 cpus=%d，开跑仍给这么多）" % (e["cpus"], e["cpus_set"]) if (e or {}).get("cpus_set") else ""


def cpu_cls(j):
    """同类任务的类（看板合并 cpu_low:、cpu_high: 用，#91；cpu_budget 认同类）：有 tag 按 tag，否则去掉种子编号的名字（同 estimate 的同 tag › 同名）。
    认同类时 by 与 cls 一起比：tag 恰好等于别的任务去种子号后的名字时是两类（#99）。"""
    return {"by": "tag", "cls": j["tag"]} if j.get("tag") else {"by": "name", "cls": _C.base_name(j["name"])}


def cpu_from_peak(peak):
    """按 1 分钟峰值核数估几个核：峰值 ×1.1 取整（job_cpus）、至少 1。estimate 按同类历史估、cpu_fit 给“写小”的建议值共用。"""
    return max(1, _M.job_cpus(1.1 * peak))


def cpu_budget(S, j):
    """在跑的任务 j 那一类每条最多能给几个核（cpu_fit 给少了的建议值封顶用，#112）：这台 labmon 全停时能给的（快照的 cpu_room，已扣 labmon 之外的、
    给对方的预留与停不了的保活）减去同机别的任务（别的项目的、本项目别的类的）已记的核，再按本项目同一类（cpu_cls）此刻同时在跑的条数均分、向下取整：
    同类几条车道照同一条建议改清单，加起来不能超过配额。返回 {per 每条最多几核, cap 记账上限, other 别的任务已记, out labmon 之外与预留占的, same 同类几条, kept 有没有给对方留}；
    读不到配额为 None（不记 CPU，建议不封顶）。"""
    if S["cpu_room"] is None:
        return None
    cls = (j.get("project"), cpu_cls(j))          # 类连同来源（tag 还是去种子号的名字）比：tag 恰好等于别的任务去种子号后的名字时不是同一类（#99）
    mine = [not x["hold"] and (x.get("project"), cpu_cls(x)) == cls for x in S["jobs"]]
    other = sum(x["cpu"] for x, m in zip(S["jobs"], mine) if not m)
    n = max(1, sum(mine))
    return {"per": max(0, int((S["cpu_room"] - other) / n + 1e-6)), "cap": S["cpu_cap"], "other": round(other, 1),
            "out": round(S["cpu_cap"] - S["cpu_room"], 1), "same": n, "kept": bool(S.get("kept"))}


def cpu_line(st):
    """一台 status.json 里的 CPU 说成一句（#112；`labmon worker status`、`worker fit` 每台的开头与看板的 `labmon status` 共用）：容器配额与记账上限
    （nproc 报的是宿主机的核数）、labmon 在跑的任务记了几核、labmon 之外（借来的主机上含给对方的预留）占几核、还能给新任务几核（状态的 room.cpu）。
    状态里没有主机信息为 None。"""
    info, room = st.get("info") or {}, st.get("room") or {}
    if not info:
        return None
    q, n = info.get("cpu_quota"), info.get("nproc")
    if info.get("os") in ("darwin", "windows"):
        if n and info.get("cpu_quota_src") == "macos_default":
            host = "本机 %d 核（默认留 %d 核给桌面）" % (n, _C.MACOS_RESERVE_CPUS)
        else:
            host = "本机 %d 核" % n if n else ""
    else:
        host = "nproc 报的 %d 是宿主机的核数" % n if n else ""
    if not q:
        unit = "本机" if info.get("os") in ("darwin", "windows") else "容器"
        return "CPU：%s没设配额，不按核记账" % unit + ("（%s）" % host if host else "")
    cap = room.get("cpu_cap") or _M.cpu_cap(q, info.get("cpu_quota_src"))
    cards = _P.admission_info(info, st.get("gpu_procs_ok")).get("gpus") or ()
    rsv = gpu_cpu_reserve(cards, cap)
    run = [j for j in st.get("running") or [] if (j.get("acct") or {}).get("cpu")]
    used = sum(j["acct"]["cpu"] for j in run)
    bits = []
    if abs(q - cap) > 1e-6:
        bits.append("按 %d 核记账" % cap)
    if rsv > 0:
        bits.append("为 GPU 保底留 %d 核，纯 CPU 上限 %d 核" % (rsv, cpu_limit(cap, 0, cards)))
    s = "CPU：配额 %g 核%s" % (round(q, 2), "（%s）" % "；".join(bits) if bits else "")
    s += "，%s" % host if host else ""
    s += "；labmon 在跑 %d 个任务记 %g 核" % (len(run), round(used, 1)) if run else "；labmon 没有任务记着核"
    free = room.get("cpu")
    if free is not None:
        out = cap - free - used
        if out >= 0.1:
            s += "，labmon 之外%s占 %g 核" % ("与给对方的预留" if (st.get("guest") or {}).get("keep") else "", round(out, 1))
        s += "，还能给新任务 %g 核" % max(0.0, round(free, 1))
        if rsv > 0:
            gpu_used = sum(j["acct"]["cpu"] for j in run if job_ngpu(j) > 0)
            rsv_left = max(0.0, rsv - gpu_used)
            if rsv_left >= 0.1:
                s += "（纯 CPU 最多 %g 核）" % max(0.0, round(free - rsv_left, 1))
    return s


_THREAD_VAR_RE = re.compile(r"(?<![\w-])(" + "|".join(_C.THREAD_VARS) + r")=([^\s;#]+)")


def _parse_pos_int(v):
    s = (str(v) if v is not None else "").strip().strip("\"'")
    if s.isdigit():
        n = int(s)
        return n if n > 0 else None
    return None


def thread_cap(env_text=None, env=None, cmd=None):
    """从队列 .env 正文/展开环境与任务命令行提取显式固定的 THREAD_VARS（OMP/MKL/OPENBLAS）线程上限（正整数）：
    未显式固定或赋值引用了 LABMON_CPUS（跟随分配核数动态变化）返回 None；多个变量取 max，命令行覆盖 .env 同名变量。"""
    vals = {}
    if env_text is not None:
        for raw in env_text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            for m in _THREAD_VAR_RE.finditer(line):
                k, rhs = m.group(1), m.group(2)
                if "LABMON_CPUS" in rhs:
                    vals.pop(k, None)
                    continue
                v = _parse_pos_int(env.get(k) if env is not None else rhs)
                if v is None and env is not None:
                    v = _parse_pos_int(rhs)
                if v is not None:
                    vals[k] = v
    elif env is not None:
        for k in _C.THREAD_VARS:
            v = _parse_pos_int(env.get(k))
            if v is not None:
                vals[k] = v
    if cmd:
        for m in _THREAD_VAR_RE.finditer(_Q.body(cmd)):
            k, rhs = m.group(1), m.group(2)
            if "LABMON_CPUS" in rhs:
                vals.pop(k, None)
                continue
            v = _parse_pos_int(rhs)
            if v is not None:
                vals[k] = v
    return max(vals.values()) if vals else None


def job_thread_cap(j, env_of=None):
    """运行中任务 j 的显式线程上限（复用队列 .env 与命令行 cmd，thread_cap）：
    env_of(q) 可选（如 Worker.qenv，带 fsig 缓存的 bash source 展开）；未给时按 .env 正文直接解析。"""
    q = j.get("q")
    env_file = q.get("env") if isinstance(q, dict) else None
    if not env_file and j.get("root") and j.get("queue"):
        p = _Q.env_path(j["root"], j["queue"])
        env_file = p if os.path.exists(p) else None
    env_text = _C.read(env_file, None) if env_file else None
    env = env_of(q) if (env_text is not None and env_of is not None and isinstance(q, dict)) else None
    return thread_cap(env_text=env_text, env=env, cmd=j.get("cmd"))


def cpu_hist_rows(hist, j, resets=None):
    """运行中任务 j 同类已完成非 OOM 历史记录（同 tag 同名 › 同 tag › 去种子号同名第一档有 cores_peak 的）：
    cpu_hist_peak 与 cpu_higher_peak 共用，保持 #282 变体隔离与 #300 水印过滤。"""
    if not hist or not j.get("name"):
        return []
    ix = hist_index(hist, resets)
    for kind in (("tag_name", "tag", "name") if j.get("tag") else ("name",)):
        same = [h for h in ix.rows(_C.hist_key(j, kind)) if _P.exit_ok(h) and not h.get("oom") and h.get("cores_peak") is not None]
        if same:
            return same
    return []


def cpu_higher_peak(hist, j, give, resets=None):
    """同类历史中曾分配 give > 当前 give 的最近 HIST_N 次完成的最高 1 分钟峰值核数（无为 None）：
    供 cpu_fit 与 gpu_slack 判定加核是否真能吃进去，避免单线程任务在 cpus=1 ↔ cpus=2 之间触发互斥告警。"""
    if not give:
        return None
    hi = [h for h in cpu_hist_rows(hist, j, resets=resets) if (h.get("give") or 0) > give][-_C.HIST_N:]
    return max(h["cores_peak"] for h in hi) if hi else None


def cpu_fit(j, cap, util, room=None, cards=(), hist_peak=None, thread_cap=None, higher_peak=None):
    """在跑的任务 j（状态 running 的形状：name、gpus、est、use）开跑时给的核数是给少了还是给多了（#46；#37 的“被 CPU 卡住”也是它）。
    从开始量窗口核数起满 CPU_FIT_WARM_S（cpu_warm）才判；给的核数 give 是开跑时导出的 LABMON_CPUS（cpus_export(cpu_threads)）；util 各卡近 UTIL_WIN_S 的利用率 {uuid: %}。
    - low（给少了、被 CPU 卡住）：近 CPU_FIT_WARM_S 各 1 分钟窗口核数（use.pks）的平均不少于 give × CPU_BOUND_FRAC，且所用的卡里有利用率低于 UTIL_LOW 的
      （卡吃饱了加核也没用；不用卡的不判，单线程脚本本来就只用 1 核）。若队列 .env / 命令行已显式固定线程上限 <= give（thread_cap），
      或同类历史在曾分配更高 give（> 当前 give）的完成记录中最高 1 分钟峰值仍 <= give × 1.1（higher_peak），证明加核也吃不进去，直接抑制 low（#286）。
      sug 建议写的 cpus= 是 give 的 2 倍，封顶到这一类每条最多能给的（room：cpu_budget 的结果，#112；
      不给时封顶到记账上限 cap）；不比 give 多（已给到上限、配额被别的任务与同类分完了）为 None。low 另带 room 原样（看板写进告警：配额、别的任务记了多少）。
    - high（给多了）：仅手写 cpus= 且未收小记账。全程与同类历史峰值取大，不超过给核的一半且至少少 1 核。
      峰值还须不超过半数向上取整的 80%，避免加核后又降；降核后峰值占比不超过 80%，与 low 留出迟滞。
    返回 {how, avg 近 10 分钟平均核数, peak 整段峰值, give, sug}（low 另有 room），都不是为 None。占位任务、没有估计的不判。
    gpu_slack（fit 开车道）只取 low；状态里运行中任务的 cpu_fit 是它，看板据此出只给实验会话的 cpu_low:、cpu_high: 告警。"""
    u, e = j.get("use") or {}, j.get("est")
    if _C.is_hold(j.get("name")) or not e or not cpu_warm(u, _C.CPU_FIT_WARM_S):
        return None
    give = cpus_export(cpu_threads(e), cap, job_ngpu(j), cards)
    avg = round(sum(x[1] for x in u["pks"]) / len(u["pks"]), 2)
    peak = u.get("cores_peak") or max(x[1] for x in u["pks"])
    out = {"avg": avg, "peak": peak, "give": give}
    if avg >= give * _C.CPU_BOUND_FRAC and any((util.get(g) is not None and util[g] < _C.UTIL_LOW) for g in j.get("gpus") or []):
        if (thread_cap is not None and thread_cap <= give) or (higher_peak is not None and higher_peak <= give * 1.1 + 1e-6):
            return None
        lim = room["per"] if room else cap
        return dict(out, how="low", sug=2 * give if lim is None else min(2 * give, lim) if lim > give else None, room=room)
    eff_peak = max(peak, hist_peak) if hist_peak is not None else peak
    if (is_hint_src(e.get("cpu_src")) and e.get("cpus") and eff_peak <= give * _C.CPU_SPARE_FRAC
            and give - eff_peak >= _C.CPU_SPARE_MIN and eff_peak <= ((give + 1) // 2) * _C.CPU_ADVISE_FRAC):
        sug = max(cpu_from_peak(eff_peak), math.ceil(eff_peak / _C.CPU_ADVISE_FRAC - 1e-9))
        if sug < give:
            return dict(out, how="high", sug=sug)
    return None


def gpu_slack(cards, jobs, th, cap, hist=None, env_of=None, resets=None):
    """卡吃不满是不是真有余量（fit 开车道、并行清单加行门槛（local_cards）共用一条规则，#35、#37）：
    cards [{uuid, util 近 10 分钟利用率 %（样本不够为 None）}]；jobs 在跑的（状态 running 的形状：name、gpus、est、use）；
    th 是状态的 throttle（Worker.throttle：这一段限流，门槛 THR_HOT、THR_COOL 只在 thr_step；没在限流为 None）；cap 记账上限（cpu_cap）；
    hist 与 env_of 可选，传给 job_thread_cap / cpu_higher_peak 与 cpu_fit 保持唯一口径，避免锁线程或加核无效的单线程任务阻拦同卡开新车道（#286）。
    返回 {throttle: 限流时的那句说明、否则 None（这台先减线程，不开新车道）,
    bound: {卡 uuid: [(任务, 平均核数, 给的核数)]}：利用率低于 UTIL_LOW 的卡上被 CPU 卡住的在跑任务（cpu_fit 的 low；先给它们加核，不在这张卡上开新车道）}。"""
    util = {c["uuid"]: c.get("util") for c in cards}
    low = {u for u, v in util.items() if v is not None and v < _C.UTIL_LOW}
    bound = {}
    for j in jobs:
        e = j.get("est")
        give = cpus_export(cpu_threads(e), cap, job_ngpu(j), cards) if e else None
        tc = job_thread_cap(j, env_of=env_of) if give is not None else None
        hp = cpu_higher_peak(hist, j, give, resets=resets) if (hist and give is not None) else None
        b = cpu_fit(j, cap, util, cards=cards, thread_cap=tc, higher_peak=hp)
        for u in j.get("gpus") or []:
            if b and b["how"] == "low" and u in low:
                bound.setdefault(u, []).append((j["name"], b["avg"], b["give"]))
    thr = None if th is None else th.get("thr")
    return {"throttle": None if th is None else "容器 CPU 在限流（%s，已持续 %d 分钟）" % (
        "近 1 分钟 %.0f%% 的周期被限流" % thr if thr is not None else "近 1 分钟被限流的周期过了门槛", th.get("for", 0) // 60), "bound": bound}


def cut_source(d):
    return d and "%s；%s" % (d["cut_src"], d["src"])


def override_reason(overrides, r, now, kinds, dur=(None, None), block=None, forecast=False, *, known=True):
    """给纯判定命中的指令补上说明；真放行与 fit 只在时长、时钟和瞬态退让的来源上有别。"""
    d, why = dur
    project = r.get("project")
    o = _P.override_hit(overrides, project, now, d, kinds=kinds, guest_block=block, forecast=forecast, known=known,
                        shared=_P.pause_scope(r.get("q") or {}), skip_deadline=_C.is_hold(r.get("name")))
    if not o:
        return None
    k = _P.override_code(o)
    if k == "pool_pause":
        return k, _C.ovr_text(o)
    if k == "drain":
        return k, "主机 drain 中（%s）" % _C.ovr_text(o)
    if k == "pause":
        return k, "项目 %s 暂停中（%s）" % (project, _C.ovr_text(o))
    if k == "guest":
        ps = _P.guest_projects(o)
        return k, "借来的主机只给 %s 用" % "、".join(ps) if ps and project not in ps else block
    lab, at = _C.deadline_name(o), _C.short_tz(o["at"])
    if now >= o["at"]:
        msg = "%s %s 已到，不再放行" % (lab, at)
    elif d is None or (not known and not _P._deadline(o)[1]):
        msg = "%s %s 前：没有估时，不放行" % (lab, at)
    else:
        msg = "%s %s 前跑不完（估 %.0f 分钟 = %s）" % (lab, at, d, why)
    return k, msg, o["at"]


class SchedMixin(_C.WorkerHomeMixin):
    p: _C.Paths
    host: str
    ovr: list
    running: dict

    def refresh_ufull(self, gpus, now):
        """采样结算与加行共用同一窗口和滞回状态，重复刷新不改变结论。"""
        self._live_util = getattr(self, "util10")(now)
        self.ufull = {g["uuid"] for g in gpus if card_util_full(
            (), g["uuid"], live_util=self._live_util.get(g["uuid"]), was_full=g["uuid"] in self.ufull)}
        return self._live_util

    def local_cards(self, now=None):
        """并行清单往上加行能往哪几张卡放（#43）：(卡号列表, None)，或 (None, 不加的原因)。与 fit 同一条规则（gpu_slack）：容器在限流不加；
        吃满了的卡（util_full：近 10 分钟利用率到 UTIL_FULL 算满，降到 UTIL_FULL_CLEAR 以下才算不满，#579）、利用率低于 UTIL_LOW 而上面在跑的被 CPU 卡住的卡（先加核）
        与 Apple Silicon MPS 逻辑卡（默认单卡互斥）不放；还没有利用率样本的卡照放。加行门槛（par_gate）、推演的 card_cap 与调 par 提示的空卡（forecast.spare_cards）
        都按它，滞回状态 self.ufull 同一份。
        同一组利用率重复调结论不变（滞回对同一输入幂等），一轮里调几次都一致。"""
        now = _C.time.time() if now is None else now
        info = self.info
        live = _P.admission_info(info)
        if live.get("gpu_blocked"):
            return None, _retained_pause([g for g in info.get("gpus") or () if g.get("unacct_busy")]) or WHY["gpu_blocked"][0]
        gs = live.get("gpus") or []
        u10 = self.refresh_ufull(gs, now)
        cards = [{"i": g["i"], "uuid": g["uuid"], "util": u10.get(g["uuid"]), "backend": g.get("backend")} for g in gs]
        sl = gpu_slack(cards, list(self.running.values()), self.throttle(now), _M.cpu_cap(info.get("cpu_quota"), info.get("cpu_quota_src")),
                          hist=self.hist, env_of=self.qenv, resets=getattr(self, "hist_resets", None))
        if sl["throttle"] is not None:
            return None, sl["throttle"] + "：先减线程，不再给这条清单加行"
        if cards and all(c.get("backend") == "mps" for c in cards):
            return None, "Apple Silicon MPS 逻辑卡默认单卡互斥，不再给这条清单加行"
        unacct_blocked = set() if self.allow_shared_gpu() else {u for u, v in (self.other.get("unacct") or {}).items() if v.get("busy")}
        ok = [c["i"] for c in cards if c.get("backend") != "mps" and c["uuid"] not in self.ufull and c["uuid"] not in sl["bound"] and c["uuid"] not in unacct_blocked]
        if ok or not cards:
            return ok or None, None
        if unacct_blocked and all(c["uuid"] in unacct_blocked for c in cards):
            return None, (_retained_pause(gs) or "各卡有外部（如宿主机）占卡") + "，暂不给这条清单加行"
        if sl["bound"]:
            return None, "利用率低的卡上在跑的任务跑满了给它的核：先给它们加核（cpus=），不再给这条清单加行"
        return None, "各卡近 10 分钟利用率吃满了（到 %d%% 算满，降到 %d%% 以下才算有余量），不再给这条清单加行" % (_C.UTIL_FULL, _C.UTIL_FULL_CLEAR)

    # ---- 估计与记账 ----
    def live_cpu(self):
        """本机与同共享盘活跃主机上满 CPU_LIVE_SHRINK_S 的在跑任务实测峰值轨迹（供 estimate 的 cpu_shrink 共用，#292）。"""
        rows = live_cpu_rows(self.running.values(), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), self.info.get("gpus") or ())
        for st in (self.peer_st or {}).values():
            info, room = st.get("info") or {}, st.get("room") or {}
            cap = room.get("cpu_cap") if room.get("cpu_cap") is not None else _M.cpu_cap(info.get("cpu_quota"), info.get("cpu_quota_src"))
            rows.extend(live_cpu_rows(st.get("running") or (), cap, _P.admission_info(info, st.get("gpu_procs_ok")).get("gpus") or ()))
        return rows

    def ram_shrink_off_reason(self, now=None):
        """整机禁止运行中 RAM 收缩的原因（#873）：借用机、近期容器 OOM 冷却或物理水位滞回熔断；允许时返回 None。"""
        if self.guest():
            return "借来的主机禁缩"
        t = _C.time.time() if now is None else now
        if (getattr(self, "ram_oom_until", 0.0) or 0.0) > t:
            return "近期容器 OOM 冷却中"
        if getattr(self, "ram_shrink_hi", False):
            return "物理内存水位偏高"
        m = self.info.get("mem")
        if ram_shrink_gate_step(False, m):
            return "物理内存水位偏高"
        return None

    def live_ram_peaks(self, pol=None, now=None):
        """同机与同份额口径新鲜同伴状态中满稳定观察期任务的实测内存峰值映射（#873，排除 OOM 永久禁缩任务与 OOM 冷却机）。"""
        t = _C.time.time() if now is None else now
        return live_ram_peaks(self.running.values(), self.peer_st, pol, now=t,
                              mem=self.info.get("mem"),
                              skip_local=(getattr(self, "ram_oom_until", 0.0) or 0.0) > t)

    def acct(self, j, detail=False, now=None):
        """运行中任务的记账（#65/#292/#582/#873）：内存统一经唯一 ram_acct，显存支持 vrel 让出，CPU 满 CPU_WARM_S 回收。"""
        e, u = j.get("est") or {"ram": 0.0, "vram": 0.0}, j.get("use") or {}
        vb = u.get("vram_by") or {}
        give = float(cpu_give(e.get("cpus", _C.CPU_DEFAULT), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), job_ngpu(j), self.info.get("gpus") or ()))
        if cpu_warm(u):
            win_pks = [x[1] for x in u["pks"] if u["t"] - x[0] < _C.CPU_WARM_S] or [u["pks"][-1][1]]
            give = min(give, max(1.0, max(win_pks)))
        t = _C.time.time() if now is None else now
        ram_val, ram_sh = ram_acct(j, self.info.get("mem"), t, allow_shrink=self.ram_shrink_off_reason(t) is None)
        out = {"ram": ram_val,
               "vram": {g: vb.get(g, 0.0) if j.get("vrel") else max(e["vram"] * 1024, vb.get(g, 0.0)) for g in j["gpus"]},
               "cpu": 0.0 if _C.is_hold(j["name"]) else max(give, u.get("cores") or 0.0)}
        if j.get("scratch"):
            out["scratch"] = max(j["scratch"], j.get("_scratch_used", 0.0))
        if detail:
            out["ram_shrunk"] = ram_sh
        return out

    def vram_release(self, t):
        """运行中任务的显存让出（#582）：每轮 sample 之后调一次，给每个在跑任务定 vrel（让出的为 GPU 段结束的时刻，否则 None），acct 据此记账。
        让出要同时满足：这一轮 sample 的 GPU 进程查询成功（gp_ok；没查成时已让出的也收回，回到 max(估计, 实测)）；本次运行用过卡、所有用卡的进程退出满 VRAM_REL_S（measure 的 v_off）；所在卡上没有未归因显存（other.unacct 的扣减不到 UNACCT_VRAM_MB，
        防 PID 映射不上把还在卡上的当成离卡）；不是独占、占位任务；不在借来的主机上（回卡会挤到对方）、不是 Windows 或 MPS（量不到单进程显存）；
        同类历史允许（vram_tail_ok）。回卡（measure 记的 v_back 涨了）：这一类本 worker 里不再让出（vback_keys，用量行要等那一行收尾才写）；这一行之前让出过的，
        给同卡在跑的各任务（含它自己）的 use 记 vback（同项目记任务名，别的项目只记 True），这些任务之后显存 OOM 按被挤掉重排、不抬同类估计（squeezed_by），并记一条事件。"""
        getattr(self, "gpu_sample")(t)  # 按本轮实测和变更前的让卡状态一起结算，包含查询失败时收回让卡。
        if not self.gp_ok:                    # 这一轮 GPU 进程没查成（或 sample 出错）：vram_by 是空的、未归因也是旧的，让出的先收回、回到保守记账；
            for j in self.running.values():   # 记住让出过（_vrel0），查成的那一轮若认出回卡照样标同卡任务
                if j.get("vrel"):
                    j["_vrel0"], j["vrel"] = j["vrel"], None
            return
        unacct = self.other.get("unacct") or {}
        info = self.info
        mps = {g["uuid"] for g in info.get("gpus") or [] if g.get("backend") == "mps"}
        off = self.guest() or _OS.is_windows() or info.get("gpus_stale")
        for j in list(self.running.values()):
            u = j.get("use") or {}
            prev, nb = j.get("vrel") or j.pop("_vrel0", None), u.get("v_back") or 0
            if nb > j.get("_vb", 0):
                self.vback_keys |= {_C.hist_key(j, k) for k in vram_kinds(j)}
                if prev:
                    for k in self.running.values():
                        if set(k.get("gpus") or ()) & set(j.get("gpus") or ()):   # 别的项目的任务名不进对方的日志与状态
                            k.setdefault("use", {})["vback"] = j["name"] if k.get("project") == j.get("project") else True
                    self.event("worker", "%s 让出显存后又回到卡上（GPU 段 %s 结束），同类不再让出；同卡任务因此显存不够的按被挤掉重排"
                               % (j["name"], _C.now_str(prev)[11:16]), name=j["name"], project=j.get("project"))
            j["_vb"] = nb
            gs = j.get("gpus") or []
            ok = (not off and not u.get("vram_estimated") and len(gs) == 1 and u.get("v_off") is not None and t - u["v_off"] >= _C.VRAM_REL_S
                  and not j.get("excl") and not _C.is_hold(j["name"]) and not j.get("ext")
                  and not any(g in mps or _vram_release_blocked((unacct.get(g) or {}).get("kind"), (unacct.get(g) or {}).get("deduct")) for g in gs))
            if ok and any(_C.hist_key(j, k) in self.vback_keys for k in vram_kinds(j)):
                ok = False
            if ok:
                if self._vrel_ok[0] != self.hist_v:          # 同类历史判定按用量记录的版本缓存：每轮 acct 要算好几遍，不每次扫历史
                    self._vrel_ok = (self.hist_v, {})
                ck = (j.get("project"), j.get("tag"), _C.base_name(j["name"]))
                if ck not in self._vrel_ok[1]:
                    self._vrel_ok[1][ck] = vram_tail_ok(self.hist, j)
                ok = self._vrel_ok[1][ck]
            j["vrel"] = (prev or u["v_off"]) if ok else None

    def vram_defer(self, j):
        """已退出的清单任务要不要晚一轮收尾（#582，settle 在 finish 之前问）：同卡有让出了显存的任务（vrel）、它又是显存 OOM 失败的，
        可能是那条在两轮采样之间回卡把它挤掉的；先留在 running 里一轮，等这一轮 sample 与 vram_release 认出回卡、给它记上 vback，
        下一轮 finish 才能按被挤掉重排、不抬同类估计。每个任务只晚一轮（_vwait）；已有 vback、停下的、人工终止的、单元不晚。"""
        if j.get("_vwait") or j.get("kind") == "slot" or j.get("stopping") or j.get("killing") or (j.get("use") or {}).get("vback"):
            return False
        gs = set(j.get("gpus") or ())
        if not gs or not any(k is not j and (k.get("vrel") or k.get("_vrel0")) and gs & set(k.get("gpus") or ()) for k in self.running.values()):
            return False
        q = j.get("q") or {}
        if j.get("state_gone") or not q.get("state") or not os.path.isdir(q["state"]):
            return False
        rc = _C.read(os.path.join(q["state"], j["name"] + ".rc"))
        if rc == "0" or _M.oom_of(j, rc) != "vram":
            return False
        j["_vwait"] = True
        return True

    def cpus_for(self, j):
        """开跑时导出的 LABMON_CPUS：给的核数（cpu_threads：一般就是估计核数，按实测收小了记账的仍按清单的 cpus=）封顶到该任务在这台的上限（cpu_give），
        至少 1（写 cpus=0 的不记账，也给 1）。"""
        return cpus_export(cpu_threads(j["est"]), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), job_ngpu(j), self.info.get("gpus") or ())

    def _mem_bounds(self):
        """统一计算内存可用上限与安全余量 (room, margin)（GiB）：
        - 未配 mem_quota_gb 或配额不低于物理上限时，按物理上限与 ram_margin(limit) 计算；
        - 配了小于物理上限的 mem_quota_gb 时，余量按 ram_margin(mem_quota_gb) 缩放到配额口径（避免整机大余量吃光小配额），
          同时 room 受 phys_room - phys_margin + eff_margin 封顶，保证物理紧张时仍严守物理安全线。"""
        m = self.info.get("mem")
        if not m or not m.get("limit"):
            return None, None
        limit = float(m["limit"])
        obs = sum((j.get("use") or {}).get("ram") or 0.0 for j in self.running.values())
        k = self.keep() or {}
        left = max(0.0, k["ram"] - (self.other["ram"] or 0.0)) if k.get("ram") and self.held() else 0.0
        phys_room = limit - max(0.0, m["anon"] - obs) - left
        phys_margin = ram_margin(limit)
        mq = getattr(self, "_mem_quota_gb", None)
        if mq is not None and mq > 0 and float(mq) < limit:
            mq_f = float(mq)
            eff_margin = ram_margin(mq_f)
            room = min(mq_f, phys_room - phys_margin + eff_margin)
            return room, eff_margin
        return phys_room, phys_margin

    def mem_room(self):
        """labmon 的任务全停时容器内存还能放多少（GiB）：上限 − labmon 之外收不回的内存 − 借来的主机上给对方留着、对方还没用上的部分。
        labmon 之外 = 收不回的内存（mem.anon，不算页缓存）− 我们任务的实测：读数据留下的页缓存内核会先回收，不算别人的（#4 维护者定）。
        若主机配置了 mem_quota_gb（个人电脑/独立机防卡顿软上限，#402），由 _mem_bounds 与安全余量统一协调口径。
        读不到上限时为 None。在跑任务的记账由快照（snapshot）里的 jobs 扣（ram_free）。"""
        return self._mem_bounds()[0]

    def cpu_room(self):
        """labmon 的任务全停时还能给多少核（与 mem_room 同构）：记账上限（配额向下取整）− labmon 之外的 − 给对方留的 − ka.sh 停不了的保活。
        labmon 之外的按快照的 cpu（连着两轮占 1 核以上才算，零碎的 shell、一轮尖峰不算）；借来的主机上取 max(对方实测, keep.cpu)
        （对方还没用上的预留也扣；借来时对方空着的不预先留）。对方另起、ka.sh 停不了的保活不算对方的用量（不和预留取 max），
        它这一段占的核（other.ka_cpu）另扣，不看连着几轮（#37）。旧 gpu_queue.sh 的任务不记账，此刻用的核也算 labmon 之外。
        读不到配额为 None（不记 CPU）。在跑任务的记账由快照的 jobs 扣（cpu_free）。"""
        cap = _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src"))
        if cap is None:
            return None
        o = (self.other["cpu"] or 0.0) if self.cpu_n >= 2 else 0.0
        k = self.keep() or {}
        ext = sum((j.get("use") or {}).get("cores") or 0.0 for j in self.ext.values())   # 旧 gpu_queue.sh 的任务不记账，此刻用的核算 labmon 之外（同 mem_room）
        return cap - (max(o, k["cpu"]) if k.get("cpu") and self.held() else o) - self.other.get("ka_cpu", 0.0) - ext

    def snapshot(self, limits, gpus=None, gp=(), reclaim_ka=False, now=None):
        """资源快照：准入核心 place 的输入（字段见 place 的说明），真放行每放一个就重拼一份（前面放行的已进 running），
        推演（forecast、shadow）拿它当起点。gpus 是 query_gpus 给的各卡空闲（停保活之后查的），不给时用 sample 读到的；
        gp 是 gpu_now 给的此刻 GPU 进程（有独占请求时才查）。reclaim_ka=True 仅在真放行（place_tick / gang_recheck）传入：
        将 worker 可控且未 ka_stuck 的保活显存加回对应卡空闲（受物理总显存封顶）并从 gp 中排除，使多卡任务在选卡后再精准停目标卡保活，
        不预先撤掉其余闲卡保活（#889）；write_status 传 False 以保持 room.gpus 与 fit_snapshot 契约不变。
        holds 就是 excl_hold 本身：place 在里面留卡、清卡；gholds 同理是成组留的资源 gang_hold。"""
        now = _C.time.time() if now is None else now
        host_info = self.info
        m = host_info.get("mem") or {}
        live = _P.admission_info(host_info)
        # 进程不可读时仍按实测显存保守记账，放行与推演由 gpu_blocked 统一拦截。
        info = {g["uuid"]: g for g in host_info.get("gpus") or [] if not host_info.get("gpus_stale")}
        if host_info.get("gpus_stale"):
            gpus = []
        if gpus is None:
            gpus = [(g["i"], g["uuid"], g["free"]) for g in info.values()]
        shares = self.live_cards()
        unacct, guest = self.other.get("unacct") or {}, bool(self.guest())
        seen, jobs, unseen = {}, [], {}       # 实测显存已从物理空闲扣掉，先加回再按任务记账。
        for j in self.running.values():
            a, vb = self.acct(j, detail=True, now=now), (j.get("use") or {}).get("vram_by") or {}
            ju = j.get("use") or {}
            j_util = _P.job_util(j)
            marks = {}
            jobs.append({"key": j["key"], "lane": _C.lane_key(j), **quota_fields(j.get("q")), "project": j.get("project"), "name": j["name"], "t0": j["t0"], "t1": self.run_end(j, now, marks=marks), **marks,
                         **_P.run_identity(j), "share_gpu": j.get("share_gpu"),
                         **({"pool": j["pool"]} if "pool" in j else {}), **_P.fair_fields(j),
                         **({k: j.get(k) for k in ("pool_max_job_min", "timeout_min", "equiv_run_s", "equiv_rate", "overrun_at")}
                            if j.get("pool_max_job_min") or j.get("timeout_min") else {}),
                         **({"mono_elapsed": getattr(self, "_job_mono_elapsed")(j)} if j.get("timeout_min") else {}),
                         "gpus": j["gpus"], "vram": a["vram"], "ram": a["ram"], "cpu": a["cpu"], "excl": j.get("excl"), "tag": j.get("tag"),
                         "ram_src": (j.get("est") or {}).get("ram_src"), "ram_shrunk": a["ram_shrunk"],
                         **({"scratch": a["scratch"]} if "scratch" in a else {}),
                         **({"ram_no_shrink": True} if ram_job_oom_locked(j, m) else {}),
                         **({"util": j_util} if j_util is not None else {}),
                         **({"vrel": j["vrel"]} if j.get("vrel") else {}),
                         "hold": _C.is_hold(j["name"]), "ngpu": j.get("ngpu", 1), "use": ju, "cards": shares[id(j)], "gang": j.get("gang"),
                         "c_spans": [list(s) for s in (ju.get("c_spans") or ())]})
            for g in j["gpus"]:
                seen[g] = seen.get(g, 0.0) + vb.get(g, 0.0)
                if j.get("vrel") or jobs[-1]["hold"]:
                    continue
                # 采样后新放行的任务不能抵扣同卡旧任务的物理占用。
                obs = unacct.get(g) or {}
                if ju.get("t") is None:
                    if obs or g in vb:
                        continue
                elif guest or obs.get("kind") not in _P.UNSPLIT_VRAM:
                    continue
                unseen.setdefault(g, []).append(jobs[-1])
        ks = self.ka_stuck()
        u2i = {u: g["i"] for u, g in info.items() if g.get("i") is not None}
        can_reclaim = bool(reclaim_ka and self.ka_reg)
        stuck, ka_rec = {}, {}                # worker 停不了的保活（ka_stuck，#102）：推演当它一直占着；可控保活真放行与推演可回收（#889/#921）
        for g in self.gp:
            if g.get("owner") != "keepalive":
                continue
            ci = u2i.get(g.get("uuid"))
            if _K.ka_card_stuck(ks, ci):
                stuck[g["uuid"]] = stuck.get(g["uuid"], 0.0) + g["mb"]
            elif self.ka_reg and self.ka_card_reclaimable(ci, ks):
                ka_rec[g["uuid"]] = ka_rec.get(g["uuid"], 0.0) + g["mb"]
        unacct_busy = {u for u, v in unacct.items() if v.get("busy")}
        block_unacct = set() if self.allow_shared_gpu() else unacct_busy
        vq_gb = getattr(self, "_vram_quota_gb", None)
        vq_mb = float(vq_gb) * 1024.0 if (vq_gb is not None and vq_gb > 0) else None
        cards = []
        for i, u, f in gpus:
            ginfo = info.get(u) or {}
            tot, ov, kl = ginfo.get("total") or 0.0, _M.reserved_vram(self.other).get(u, 0.0), self.keep_left(i, u)
            uv = unacct.get(u) or {}
            kr = 0.0 if uv.get("kind") in _P.UNVERIFIED_VRAM else ka_rec.get(u, 0.0)
            sf = ginfo.get("free")
            df = max(0.0, f - sf) if sf is not None else 0.0
            drv_res = max(0.0, tot - float(ginfo["used"]) - sf) if (tot and ginfo.get("used") is not None and sf is not None) else 0.0
            if u in unseen and ginfo.get("backend") != "mps":
                if uv:
                    gap = uv["mb"]
                    ov -= uv["deduct"]
                else:
                    # 刚启动尚未采样。只认扣除驱动、外部与保活后的物理差额。
                    gap = tot - f - drv_res - ov - seen.get(u, 0.0) - kr - stuck.get(u, 0.0)
                    if gap < _C.UNACCT_VRAM_MB:
                        gap = 0.0
                seen[u] += _merge_unseen_vram(u, unseen[u], gap, guest)
            cap_back = max(0.0, tot - f - ov - drv_res) if tot else None
            kr_eff = max(0.0, kr - df)
            def _eff(b):
                if cap_back is not None:
                    b = min(b, cap_back)
                ef = f - kl + b
                return min(ef, vq_mb) if vq_mb is not None else ef
            eff_free = _eff(seen.get(u, 0.0) + (kr_eff if can_reclaim else 0.0))
            hw_free = max(0.0, _eff(kr_eff if can_reclaim else 0.0))
            sim_f = _eff(seen.get(u, 0.0) + kr_eff) if (not can_reclaim and kr_eff > 0.0) else None
            cards.append({"i": i, "uuid": u, "name": ginfo.get("name") or "", "total": tot, "keep": kl,
                          "other": ov + stuck.get(u, 0.0), "free": eff_free, "hw_free": hw_free,
                          **({"ka_stuck_mb": stuck[u]} if stuck.get(u) else {}),
                          **({"sim_free": sim_f} if sim_f is not None else {}),
                          "vram_cap": vq_mb,
                          "ka": bool(self.other["ka"].get(u)),
                          "backend": ginfo.get("backend"),
                          "unacct_kind": uv.get("kind"), "unacct_mb": uv.get("deduct") or 0.0,
                          "unacct_busy": u in unacct_busy,
                          "unacct_why": uv.get("why") or ""})
        root = host_info.get("rootfs") or {}
        free = root.get("tmp_effective_free_gb") if _C.SCRATCH_CAP in _C.CAPS else None
        stop = getattr(self, "scratch_margin", None)
        if stop is None:
            stop, _ = _M.tmp_limits(root, getattr(self, "_job_pol", {}))
        mem_room, mem_margin = self._mem_bounds()
        mq = getattr(self, "_mem_quota_gb", None)
        mem_cap = float(mq) if (mq is not None and mq > 0 and m.get("limit") and float(mq) < float(m["limit"])) else None
        snap_gp = [g for g in gp if not (can_reclaim and g.get("owner") == "keepalive" and self.ka_card_reclaimable(u2i.get(g.get("uuid")), ks))]
        return {"pol": _P.limit_view(getattr(self, "_job_pol", {})), "cards": cards, "gpu_blocked": bool(live.get("gpu_blocked")), "ngpus": max(len(info), len(cards)), "os": host_info.get("os"), "limit": m.get("limit"), "mem_anon": m.get("anon"),
                **({"mem_cap": mem_cap} if mem_cap is not None else {}),
                "oom_kill": m.get("oom_kill"), "ram_oom_cool": (getattr(self, "ram_oom_until", 0.0) or 0.0) > now,
                "ram_shrink_off": self.ram_shrink_off_reason(now), "room": mem_room, "margin": mem_margin,
                "scratch_room": scratch_room(free, self.running.values()),
                "scratch_margin": stop,
                "cpu_cap": _M.cpu_cap(host_info.get("cpu_quota"), host_info.get("cpu_quota_src")), "cpu_room": self.cpu_room(),
                "jobs": jobs + [dict(j) for j in getattr(self, "_pending_starts", {}).values()], "ext": list(self.ext.values()), "gp": snap_gp, "ext_busy": self._ext_busy_uuids(gp),
                **({"_ka_stuck_u": set(stuck)} if stuck else {}),
                "cpu": self.other["cpu"] if self.cpu_n >= 2 else None,
                "holds": self.excl_hold, "tags": limits.get("tags") or {}, "owner": {u for u in self.back_last if u not in ("ram", "cpu")},
                "unacct": block_unacct, "unacct_info": {u: unacct[u] for u in unacct_busy},
                "who": "对方" if guest else "labmon 之外的进程", "kept": self.held(), "guest": guest, "cut": None, "brief": False,
                # 成组（#180）：gholds 就是 gang_hold 本身（place 在里面留、放、让）；gangs 组里何时能一起开跑（gang_sync 的 gsim）；gfirst 这一轮最早放得下的时刻（推演里用）
                "target_pause": [o for o in (getattr(self, "ovr", ()) or ()) if o["kind"] == "target_pause"],
                "gholds": self.gang_hold, "gangs": self.gsim, "gfirst": {}}

    def model(self):
        """这台的 GPU 型号（时长只认同型号的记录）；看不到卡为 None。"""
        return _P.gpu_model(self.info)

    def _dur_info(self, r, k, *, for_share=False):
        """在跑与单元估时。公平份额对在跑任务的预记始终取完整历史。"""
        if r.get("kind", "queue") == "queue":
            return (self.dur_k(r, for_share=True) if for_share else self.dur_k(r))(k)
        return cut_info(duration(self.hist, r, self.model(), k, host=self.host,
                                 resets=None if for_share else getattr(self, "hist_resets", None)))

    def req_dur(self, r, k=None, src=False, cut=False, *, now=None):
        """请求或运行中任务的预计时长（分钟，duration；估不出为 None）：清单任务取 queue_durs 算好的（按 k_now），单元现算（k 为 1）；
        给了 k（同卡并行数，运行中任务自己的 k_of）时按它挑同类记录，清单任务经 dur_k（与推演同一个缓存）。
        写了依赖的占位任务从开始（还没开始的按现在）到 dep_end 给的放行时刻，ends 用上一次推演汇的。
        成组的成员（不给 k 时）取组里各成员里最长的（gang_dur）：截止前跑不完、回填都按整组算（#180）。
        截止前的准入与回填（fits_before 再乘 DUR_MARGIN）、“开跑先记一笔”与运行中任务的预计结束（run_end，传 k）用。
        src=True 时返回 (分钟, 依据)：截止前跑不完的原因写明估时从哪来（override_hit，#134）。
        cut=True 时给截止前的准入用的时长（duration 的 cut，已含余量，#139），依据是“怎么算的；估时从哪来”。"""
        f = "cut" if cut else "min"
        if k is None and r.get("gang") and r.get("kind", "queue") == "queue":
            d = self.gang_dur(r, f)
            return (d, "成组 %s 里最长的成员" % r["gang"]) if src else d
        if k is None and r.get("kind", "queue") == "queue":
            d = self.durs.get(_C.lane_key(r), {}).get(r["name"])
        else:
            d = self._dur_info(r, 1 if k is None else k)
        why = cut_source(d) if cut else d and d.get("src")
        d = d and d[f]
        if _C.is_hold(r["name"]) and r.get("project") and _DP.dep_keys(r):
            t0 = r.get("t0") or (_C.time.time() if now is None else now)
            e = _DP.dep_end(_DP.dep_keys(r), t0, self.ends, self.dead)
            d, why = None if e is None else (e - t0) / 60 * (_C.DUR_MARGIN if cut else 1), "等依赖放行"
        return (d, why) if src else d

    def reload_hist(self):
        h = _C.load_hist(self.hist_cache, host=self.host, standalone=self.local_home())
        rs = _C.load_hist_resets(self.hist_reset_cache, host=self.host, standalone=self.local_home())
        if h is not None:
            self.hist = h
        if rs is not None:
            self.hist_resets = rs
        if h is not None or rs is not None:
            self.hist_v += 1

    def _queue_lists(self, queues):
        lists, controls = {}, getattr(self, "_controls", {})
        for q in queues:
            k = q["key"]
            if q.get("sleeping"):
                continue
            sig = _P.file_sig(q["jobs_path"])
            if not sig:
                continue
            old = self.qlists.get(k)
            if old and old[0] == sig:
                lists[k] = old
                continue
            rows = _Q.list_jobs(q)
            if q["_jobs_ok"]:
                controls[k] = _Q.control(q, rows, controls.get(k))
                lists[k] = sig, [(n, _Q.row_hints(n, cmd)) for n, cmd in rows]
        self._controls = {q["key"]: controls.get(q["key"]) for q in queues}
        return lists

    def queue_durs(self, queues):
        """各队列清单里每个任务的预计时长（duration，写进状态）与资源估计（estimate），推演（forecast）与截止前的准入用；
        清单、历史与型号都没变就沿用上次的。运行中任务的依赖（deps、deps_any）也按此刻的清单行更新：占位任务跑着时补写的 after= 下一轮就生效
        （它是开跑时从清单行读的，不更新就要等 worker 重启接管）。"""
        lists = self._queue_lists(queues)
        self.qlists = lists
        for j in self.running.values():
            k = _C.lane_key(j)
            h = _Q.first_rows(lists[k][1]).get(j["name"]) if k in lists else None
            if h:
                j["deps"], j["deps_any"] = h["deps"], h["deps_any"]
        kn, runs, live = self.k_now(), self.run_tot(with_model=True), self.live_cpu()
        # 运行中任务那一行按它自己的 k（k_of，同 run_end；dur_k 按取整的 k 缓存）：看板据它算剩余、写回 eta.json，不能按给新任务的 k_now（#138）
        rk = {k: conc_key(self.k_of(j)) for k, j in self.running.items() if not _C.is_hold(j["name"])}
        live_sig = tuple(sorted((x.get("project") or "", x.get("tag") or "", _C.base_name(x["name"]), x["give"], cpu_from_peak(x["cores_peak"])) for x in live))
        # 历史只认本机排队行与在跑任务用到的那几组（上一次算时记下的 durs_dep）有没有新行（#612）：别的项目、别的同类跑完一行不重算、不触发重推
        rs = getattr(self, "hist_resets", None)
        ixd, ixe = hist_index(self.hist, rs, dur=True), hist_index(self.hist, rs)
        dd, de = self.durs_dep
        owners = _P.trial_owners(getattr(self, "_job_pol", {}))
        key = ((ixd.uid, ixd.ver(dd), ixe.uid, ixe.ver(de)), self.model(), tuple(sorted((k, c[0]) for k, c in lists.items())), kn,
               tuple(sorted((k, tuple(v)) for k, v in runs.items())), tuple(sorted((k, self.running[k]["name"], c) for k, c in rk.items())), live_sig, tuple(sorted(owners.items())))
        if key == self.durs_key:
            return
        self.durs, self.qest, memo = {}, {}, {}
        dd, de = self.durs_dep = (set(), set())
        if self.durk_v != (ixd.uid, self.model()):   # dur_k 的缓存条目各自按用到的组核对版本（#598、#612）
            self.durk, self.durk_v = {}, (ixd.uid, self.model())
        for q in queues:
            if q.get("sleeping"):
                continue
            out = self.durs[q["key"]] = {}
            est = self.qest[q["key"]] = {}
            mine = {j["name"]: (j, rk[k]) for k, j in self.running.items() if k in rk and _C.lane_key(j) == q["key"]}   # 这条清单在跑的（并行清单有几行，#147）
            for n, h in lists.get(q["key"], (0, []))[1]:
                job, level = mine[n] if n in mine else (dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"]), kn)
                d = self.dur_k(job, dd, runs=runs)(level)
                if d:
                    minutes = d["min"]
                    out[n] = dict(d, min=round(minutes, 1)) if isinstance(minutes, (int, float)) else d
                h["admit_min"] = _P.admit_minutes(ixd.admit, dict(h, project=q["project"], name=n, fair_owner=owners.get(q["project"])), dd, evidence=h)
                if not _P.active_limit(_P.job_policy(getattr(self, "_job_pol", {}), q).get("max_job_min")):
                    h.pop("known_short", None)
                k = (q["key"], h["tag"], _C.base_name(n), h["ram"], h["vram"], h["cpus"])      # 同类任务的估计一样，清单长时省得每个都扫一遍历史
                if k not in memo:
                    memo[k] = estimate(self.hist, dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"]),
                                       live=live, resets=rs, deps=de)
                est[n] = memo[k]
        for k, j in self.running.items():         # 在跑任务的预计结束（run_end 经 dur_k）也随这几组变：按它自己的并行数算一遍，记下用到的组
            if k in rk:
                self.dur_k(j, dd, runs=runs)(rk[k])
        self.durs_key = ((ixd.uid, ixd.ver(dd), ixe.uid, ixe.ver(de)),) + key[1:]

    def k_now(self):
        """此刻放一个新任务会遇到几条同卡的 labmon 任务（含自己）：最空的那张卡上在跑的（占位任务不算）+ 1；没有卡为 1。
        清单任务写进状态的预计时长、截止前的准入（req_dur）按它挑同类记录（duration 的 k，#67；准入在选卡前判截止，按最空的卡）。"""
        return _P.k_now(self.info.get("gpus") or (), self.running.values())

    def k_of(self, j):
        """运行中任务自己的同卡并行数（含自己）：measure 记的 use.conc（按时间加权，与用量行的 conc 同口径，duration 挑记录比的就是它）；
        还没量到时按此刻它那几张卡上的 labmon 任务数（占位任务不算，多卡取平均）；不用卡的为 1。
        运行中任务的预计结束（run_end）与读写拥塞嫌疑（io_suspect）按它挑同类记录，不按给新任务的 k_now（#86）。"""
        c = (j.get("use") or {}).get("conc")
        on = j.get("gpus") or []
        if c or not on:
            return c or 1
        return _M.card_conc(j, on, self.running.values())

    def run_tot(self, with_model=False) -> dict:
        """全池在跑任务按日志进度估的总时长（#920）：汇聚本机 eta.json 与同共享盘新鲜同伴机 status.json 的 running[].prog_min。
        默认返回兼容 2 元组 {(项目, 同类名): [(任务, 分钟)]}；with_model=True 返回 3 元组附带型号。"""
        my_m = self.model()
        out = {k: [(n, m, my_m) if with_model else (n, m) for n, m in vs]
               for k, vs in run_tot(self.running.values(), self.eta, self.eta_t, self.eta_prog).items()}
        for h, st in sorted((getattr(self, "peer_st", None) or {}).items()):
            if not isinstance(st, dict):
                continue
            pm = _P.gpu_model(st.get("info") or {})
            for j in st.get("running") or ():
                if not isinstance(j, dict) or not j.get("name") or _C.is_hold(j["name"]):
                    continue
                pv = j.get("prog_min")
                if _num_ok(pv) and pv > 0:
                    m = round(float(pv))
                    if m >= 1:
                        out.setdefault((j.get("project"), _C.base_name(j["name"])), []).append((j["name"], m, pm) if with_model else (j["name"], m))
        return out

    def dur_k(self, r, deps=None, *, for_share=False, runs=None):
        """清单里一个任务在同卡有 k 条 labmon 任务（含自己）时的预计时长，支持按目标机型号 model 查表（#920）。"""
        q = r.get("q") or {}
        x = {"name": r["name"], "project": r.get("project"), "est_min": r.get("est_min"), "tag": r.get("tag"),
             "ngpu": r.get("ngpu", 1), "root": r.get("root") or q.get("root"), "queue": r.get("queue") or q.get("jobs")}
        variant = _C.hist_key(x, "tag_name")
        bn = variant[-1]
        if runs is None:
            runs = self.run_tot(with_model=True)
        run = [(m, rm) for n, m, rm in runs.get((x["project"], bn), []) if n != x["name"]]
        rs = None if for_share else getattr(self, "hist_resets", None)
        pre = (_C.GROUP_RE.match(x["name"] or "") or [None])[0]
        # 在跑预记与推演会交替查同一行，分开存放完整历史和水印后的结果。
        ck = (x["project"], _C.is_hold(x["name"]), bn, pre, x["est_min"], x["tag"], x["ngpu"], x["root"], x["queue"], tuple(run), bool(rs))
        ix = hist_index(self.hist, rs, dur=True)

        def f(k, model=None):
            k = conc_key(k)
            m_eff = self.model() if model is None else model
            h_eff = self.host if model is None else None
            key = ck + (k, m_eff, h_eff)
            c = self.durk.get(key)
            if c is None or c[0] != ix.uid or ix.ver(c[1]) != c[2]:   # 用到的组有了新行才重算（#612）
                dp = set()
                d = cut_info(duration(self.hist, x, m_eff, k, run, deps=dp, host=h_eff, resets=rs))
                c = (ix.uid, dp, ix.ver(dp), d)
                if self.durk is getattr(self, "_durk_base", None):
                    self.durk = self.durk.copy()
                _cache_put(self.durk, key, c, _C.DURK_MAX)
            if deps is not None:
                deps.update(c[1])
            return c[3]
        f._has_model = True
        # 并发档只用于挑选完赛样本。没有完赛历史时，同一型号只需冻结一档。
        f._flat = not ix.ok.get(x["project"])
        f._est_min = x["est_min"]
        cls_k = bn if ((x["project"], bn) in ix.ok_cls or run or variant in ix.interrupts) else None
        est_k = None if x["est_min"] is None else round(float(x["est_min"]), 4)
        f._fluid_ck = ("dk", ix.uid, ix.v, x["project"], cls_k, pre, est_k, x["tag"], x["ngpu"], x["root"], x["queue"], tuple(run))
        return f

    def load_eta(self):
        """看板写来的运行中任务预计结束（含 prog 与 verified，#149/#980）；文件变了才重读。"""
        try:
            m = _C.fsig(self.p.eta)
        except OSError:
            self.eta, self.eta_prog, self.eta_verified, self.eta_t, self.eta_m = {}, set(), set(), 0, None
            return
        if m != self.eta_m:
            try:
                d = json.loads(_C.read(self.p.eta, "{}") or "{}")
            except ValueError:
                d = {}
            p, v = d.get("prog"), d.get("verified")
            self.eta = d.get("jobs") or {}
            self.eta_prog = set(p) if isinstance(p, list) else set()
            self.eta_verified = set(v) if isinstance(v, list) else set()
            self.eta_t, self.eta_m = d.get("t") or 0, m

    def _gpu_ok(self, j, di):
        return _C.mixed_gpu_clamp_ok(self.info.get("gpus"), j.get("gpus"), j.get("ngpu"), di.get("hist_gpu"), bool(di.get("hist_cpu")))

    def run_end(self, j, now, *, for_share=False, marks=None):
        """运行中任务的预计结束：优先看板 eta.json（未标 verified 时经 pure.clamp_progress_eta 按同类稳定历史兜底夹逼，#980），否则开始+挂起+估时。"""
        hold = _C.is_hold(j["name"])
        ek = "%s|%s" % (j.get("project"), j["name"])
        e = None if hold else self.eta.get(ek)
        k_val = self.k_of(j)
        di = None if hold else self._dur_info(j, k_val, for_share=for_share)
        d = self.req_dur(j, k_val) if hold else di and di["min"]
        sus = _M.job_sus(j, now)
        if e and self.eta_t >= j["t0"]:
            if ek not in (getattr(self, "eta_verified", None) or ()) and e > now:
                hist_n = int(di.get("hist_n") or 0) if di else 0
                if di and di.get("same") and isinstance(d, (int, float)) and hist_n >= _C.SKEW_MIN_SAMPLES and self._gpu_ok(j, di):
                    longest = float(di.get("hist_max") or d)
                    cr, hit = _C.clamp_progress_eta(max(0.0, now - j["t0"] - sus), e - now, d * 60.0, longest * 60.0, hist_n)
                    if hit:
                        e = now + cr
            end = e
        else:
            end = j["t0"] + sus + d * 60 if isinstance(d, (int, float)) else None
        if end is None or end > now:
            return end
        if marks is not None and not hold:
            marks["est_overrun"] = True
        return now if hold and _DP.dep_keys(j) else now + _C.overrun_left(max(0.0, now - j["t0"] - sus))

    # ---- 调度设置与公平份额 ----
    def refresh_trials(self, pol):
        if has_job_limits(pol) and hasattr(self, "hist"):
            ix = hist_index(self.hist, getattr(self, "hist_resets", None), dur=True)
            trial_policy(pol, ix, self.running.values(), self.peer_st.values())

    def policy(self, *, persist=True):
        """调度设置：看板写来的 sched.json（用户级主机清单的 [sched]），没写的用缺省（POLICY）。返回 {cap 秒, hl 秒, w {项目: 权重}, own {项目: 人员键},
        pw {人员键: 权重}, pool, pool_hosts, claim, standalone, disk_warn_gb, disk_stop_gb, disk_quota_gb}。
        pool_hosts 限定同伴与缺池标记的旧账，已标记的用量跟随任务开跑时的池。
        own 是看板按项目主人写的（owner，#23；人员名的短哈希，不是名字）：同一个键的几个项目在 fair_key 里合起来算一份；
        pw 是算力池按成员配置的权重映射（person_weight，#455；键同 own 的短哈希，未写为 1.0）。"""
        try:
            d = json.loads(_C.read(self.p.sched, "{}") or "{}")
        except ValueError:
            d = {}
        if not isinstance(d, dict) or not isinstance(d.get("claim", []), list) or not all(
                isinstance(c, dict) for c in d.get("claim", [])):
            d = {"job_limit_revision": "invalid"}
        # 独立模式只决定跨机共享能力。公共资源根由 WorkerHomeMixin 按启动环境读取。
        if "standalone" in d:
            self._sched_standalone = bool(d.get("standalone"))
        st = self.local_home()
        def _mapping(key):
            value = d.get(key)
            return value if isinstance(value, dict) else {}

        pw = {}
        for k, v in _mapping("person_weight").items():
            if k and _num_ok(v) and 0 < v <= 1000:
                fv = float(v)
                if abs(fv - 1.0) >= 1e-9 or (d.get("pool") and not st):
                    pw[str(k)] = fv
        def _opt_num(k, default=None):
            v = d.get(k)
            if v is None:
                return default
            try:
                return float(v)
            except (TypeError, ValueError):
                return default
        out = {"cap": float(d["wait_cap_min"]) * 60 if d.get("wait_cap_min") else _C.POLICY["cap"],
               "hl": float(d["half_life_h"]) * 3600 if d.get("half_life_h") else _C.POLICY["hl"],
               "w": {str(k): float(v) for k, v in _mapping("weight").items()},
               "own": {str(k): str(v) for k, v in _mapping("owner").items() if v},
               "pw": pw}
        if d.get("renew_window"):
            out["renew_window"] = d["renew_window"]
        pool_raw = d.get("pool")
        if isinstance(pool_raw, str) and pool_raw.strip():
            out["pool"] = pool_raw.strip()
            if isinstance(d.get("admin_prio"), bool):
                out["admin_prio"] = d["admin_prio"]
            ph = d.get("pool_hosts")
            if isinstance(ph, list):
                out["pool_hosts"] = sorted({str(x) for x in ph if x} | {self.host})   # 列表：pol 要能进推演的 json 键
        self._sched_pool = out.get("pool")
        if self._sched_pool and not st:
            for key in ("fair_scope", "fair_ready", "fair_exempt_projects", "fair_legacy_projects", "fair_epoch"):
                if key in d:
                    out[key] = d[key]
        self._fair_policy = out
        if self._sched_pool and not st and isinstance(d.get("joint"), list):
            out["joint"] = d["joint"]
        if isinstance(d.get("claim"), list):    # 从哪几个池的共享清单逐行认领（#671，看板 pool.claim_sources 写；逐条在 core.shared_sources 里核）
            out["claim"] = d["claim"]
        if "allowed_projects" in d:
            ap = d.get("allowed_projects")
            out["allowed_projects"] = [str(x) for x in ap] if isinstance(ap, list) else None
        op = d.get("owner_projects")
        if isinstance(op, list):
            op_list = sorted({str(x) for x in op if x})
            if op_list:
                out["owner_projects"] = op_list
        env_cq = os.environ.get("LABMON_CPU_QUOTA")
        env_mq = _M.num(os.environ.get("LABMON_MEM_QUOTA_GB"))
        env_vq = _M.num(os.environ.get("LABMON_VRAM_QUOTA_GB"))
        env_sg = os.environ.get("LABMON_ALLOW_SHARED_GPU") == "1"
        env_mv = _M.num(os.environ.get("LABMON_MPS_VRAM_GB"))
        if "allow_shared_gpu" in d:
            self._allow_shared_gpu = bool(d.get("allow_shared_gpu"))
        else:
            self._allow_shared_gpu = env_sg
        if "mem_quota_gb" in d:
            mq = _opt_num("mem_quota_gb", None)
            self._mem_quota_gb = mq if mq is not None and mq > 0 else None
        else:
            self._mem_quota_gb = env_mq if env_mq is not None and env_mq > 0 else None
        if "vram_quota_gb" in d:
            vq = _opt_num("vram_quota_gb", None)
            self._vram_quota_gb = vq if vq is not None and vq > 0 else None
        else:
            self._vram_quota_gb = env_vq if env_vq is not None and env_vq > 0 else None
        if "mps_vram_gb" in d:
            mv = _opt_num("mps_vram_gb", None)
            self._mps_vram_gb = mv if mv is not None and mv > 0 else None
        else:
            self._mps_vram_gb = env_mv if env_mv is not None and env_mv > 0 else None
        tmp_stop = _opt_num("tmp_stop_gb")
        if tmp_stop is not None:
            out["tmp_stop_gb"] = tmp_stop
        if st or any(k in d for k in ("standalone", "disk_warn_gb", "disk_stop_gb", "disk_quota_gb", "cpu_quota", "mem_quota_gb", "vram_quota_gb", "allow_shared_gpu", "mps_vram_gb")) or env_cq or env_mq or env_vq or env_sg or env_mv:
            out["standalone"] = st
            out["disk_warn_gb"] = _opt_num("disk_warn_gb", _C.DISK_WARN_GB if st else None)
            out["disk_stop_gb"] = _opt_num("disk_stop_gb", _C.DISK_STOP_GB if st else None)
            out["disk_quota_gb"] = _opt_num("disk_quota_gb", None)
            if "allow_shared_gpu" in d or env_sg:
                out["allow_shared_gpu"] = bool(self._allow_shared_gpu)
            if self._mem_quota_gb is not None:
                out["mem_quota_gb"] = self._mem_quota_gb
            if self._vram_quota_gb is not None:
                out["vram_quota_gb"] = self._vram_quota_gb
            if self._mps_vram_gb is not None:
                out["mps_vram_gb"] = self._mps_vram_gb
            # 区分看板显式清除（"cpu_quota" in d 且为 null）与尚未收到下发（回退启动时的 LABMON_CPU_QUOTA）
            if "cpu_quota" in d:
                cq = _opt_num("cpu_quota", None)
            elif env_cq:
                try:
                    cq = float(env_cq)
                except ValueError:
                    cq = None
            else:
                cq = None
            if cq is not None and cq > 0:
                out["cpu_quota"] = cq
        out.update(limit_policy(self.p.sched, d, persist))
        self.refresh_trials(out)
        self._job_pol = out
        return out

    def cards(self, ngpu, vram_gib, excl, util=None):
        """这台主机上一个任务占几张卡（card_share；卡的总显存取这台最小的那张）。"""
        return _P.host_cards(self.info, ngpu, vram_gib, excl, util)

    def live_cards(self, jobs=None):
        return self.live_accounting(jobs)[0]

    def live_accounting(self, jobs=None):
        """可见外部进程与旧队列也占算力，不能把整卡负载归给本机任务。保活除外。"""
        if jobs is None:
            jobs = getattr(self, "running", {}).values()
        live = _P.admission_info(getattr(self, "info", {}), getattr(self, "gp_ok", None))
        # 进程采样失败只停拼卡补偿，公平份额仍按满载窗口逐卡分摊。
        full = getattr(self, "ufull", None)
        if full:
            gp = (g for g in getattr(self, "gp", ()) if not g.get("ka"))
            full = full - _P.ext_busy_cards({"gp": gp, "ext": getattr(self, "ext", {}).values()})
        gpus = getattr(self, "info", {}).get("gpus") or ()
        return _P.gpu_accounting(jobs, gpus, full=full, live_util=getattr(self, "_live_util", None),
                                 compensate=not live.get("gpu_blocked"))

    def job_cards(self, j):
        """运行中的任务与同卡任务一起分摊。"""
        jobs = getattr(self, "running", {}).values()
        return self.live_cards(jobs if any(o is j for o in jobs) else [j])[id(j)]

    def peer_every(self, pol=None):
        """跨主机状态重读周期（秒，#797）：共有算力池成员收紧至 PEER_EVERY_POOL（15s），池外维持 PEER_EVERY（60s）。"""
        return _C.PEER_EVERY_POOL if (pol or {}).get("pool_hosts") else _C.PEER_EVERY

    def share_peers(self, hosts, pol):
        """成员表与同伴状态可能分轮更新，异池快照不参与竞争。"""
        sc = pol.get("pool_hosts")
        members = set(sc) if sc is not None else None
        for h in hosts:
            if h in getattr(self, "gone", ()) or (members is not None and h not in members):
                continue
            sh = (self.peer_st.get(h) or {}).get("share") or {}
            if same_scope(sh, pol):
                yield h

    def peer_runs(self, pol, local=False):
        scope = pol.get("fair_scope")
        if not scope:
            rows = self.peer if not self.peer_by and pol.get("pool_hosts") is None else (
                row for h in self.share_peers(self.peer_by, pol) for row in self.peer_by[h])
            finished = getattr(self, "_fair_finished", ())
            return [r for row in rows if (len(row) < 11 or row[10] == pol.get("pool"))
                    and (len(row) < 12 or row[11] == pol.get("fair_epoch"))
                    and (len(row) < 13 or row[12] not in finished) and (r := fair_run(row, pol)) is not None]
        out = []
        for pid, hosts in scope["hosts"].items():
            if local and pid != pol["pool"]:
                continue
            for h in hosts:
                st = self.peer_st.get(h) or {}
                sh = st.get("share") or {}
                if h in getattr(self, "gone", ()) or sh.get("pool") != pid or sh.get("fair_scope") != scope:
                    continue
                for row in self.peer_by.get(h, sh.get("run") or ()):
                    epoch = (scope.get("epochs") or {}).get(pid)
                    if len(row) < 11 or row[10] != pid or row[8] is not True or (row[11] if len(row) > 11 else None) != epoch:
                        continue
                    if len(row) > 12 and row[12] and row[12] in getattr(self, "_fair_finished", ()):
                        continue
                    charged = fair_run(row, pol)
                    if charged is None:
                        continue
                    r = tuple(charged)
                    if pid != pol["pool"]:
                        r = (r + (None, None))[:13] + (bool(sh.get("contended")),)
                    out.append(r)
        return out

    def peer_wait_projs(self, pol):
        """份额考察范围内别的主机上正在排队要卡（非占位、未被临时指令或依赖挡住）的项目集合（#797）：
        优先读新 worker 写的 share.wait，兼容旧 worker 回退读 status.waiting。"""
        out = set()
        for h in self.share_peers(self.peer_st, pol):
            st = self.peer_st[h]
            sh = st.get("share") or {}
            if isinstance(sh.get("wait"), list):
                for p in sh["wait"]:
                    if p:
                        out.add(p)
            else:
                out |= wait_gpu_projs(st.get("waiting"))
        return out

    def is_contended(self, now, pol, reqs=()):
        """同一份额范围（本池、同盘池外或独立机本机）此刻是否处于竞争态（#797）：
        组装本机/同口径在跑非占位 GPU 任务与排队要卡项目后委托唯一纯函数 contended_from 判定。"""
        return self.competition(now, pol, reqs)[0]

    def competition(self, now, pol, reqs, finishing=()):
        """联合等待单独从盘上取，普通竞争保持旧口径。返回竞争态及仅靠联合等待触发的起点。"""
        shares = self.live_cards()
        runs = [run_row(j, shares[id(j)], None, now) if "fair_charge" in j else (j["project"], shares[id(j)]) for j in getattr(self, "running").values()
                if j.get("project") and not _C.is_hold(j["name"]) and same_source(j, pol)]
        runs.extend(finishing)
        runs.extend(self.peer_runs(pol, local=True))
        waits = wait_gpu_projs(reqs) | self.peer_wait_projs(pol)
        if contended_from(pol, runs, waits):
            return True, None
        joint = sorted(_Q.joint_waiting(reqs, pol.get("pool"), self.host), key=lambda x: x[1])
        if not joint or not contended_from(pol, runs, waits | {p for p, _ in joint}):
            return False, None
        for project, since in joint:
            if project in waits:
                continue
            waits.add(project)
            if contended_from(pol, runs, waits):
                return True, since
        return False, None

    def update_cspans(self, now, contended):
        """按本轮竞争态推进本机所有在跑非占位 GPU 任务的动态竞争切片 use["c_spans"]（#797）：
        连续竞争轮次经 pure.merge_spans 自动合并，非竞争轮次暂停追加；重启停机超过 STATUS_STALE_S 的空白期不补记。"""
        shares = getattr(self, "gpu_sample")(now)
        policy = getattr(self, "_fair_policy", {"pool": getattr(self, "_sched_pool", None)})
        for j in getattr(self, "running", {}).values():
            u = j["use"]
            active = contended and j.get("fair_charge", True) and same_source(j, policy)
            since = getattr(self, "_joint_since", None) if active else None
            self.charge_competition(u, j["t0"], now, shares[id(j)], active, u["gpu_s"], since)

    @staticmethod
    def charge_competition(u, start, now, cards, contended, gpu_s, since=None):
        # 离卡与挂起也要推进游标，回卡后不能把空白期补进竞争段。
        prev = u.get("c_t", start)
        # 本轮刚让卡时瞬时份额已为零，仍须入账让卡前结清的增量。
        if contended and (cards or gpu_s > u.get("c_base", gpu_s)) and 0 < now - prev <= _C.STATUS_STALE_S:
            spans = u.get("c_spans") or []
            if "c_gpu_s" not in u:
                u["c_gpu_s"] = cards * sum(b - a for a, b in spans)
            # 同轮收尾可能改变同卡人数，取两次积分的差值，避免按最后一条独占整段。
            base = u.get("c_base", max(0.0, gpu_s - cards * (now - prev)))
            if since is not None and since > prev:
                base += (gpu_s - base) * min(1.0, (since - prev) / (now - prev))
                prev = min(now, since)
            u["c_gpu_s"] = min(gpu_s, u["c_gpu_s"] + max(0.0, gpu_s - base))
            u["c_spans"] = _P.merge_spans(spans, prev, now)
        u.update(c_t=now, c_on=bool(cards and contended and since is None), c_base=gpu_s)

    def share_pair(self, now, pol, contended=False):
        """项目层全量与人层竞争期两份衰减 GPU 用量 (use, cuse)（卡·时，#797）：
        - use：项目层照旧按全量 [t0, t1] 积分（含无估时在跑未来 30 分钟保守预记），保住单人多项目 [sched.weight] 权重与偏好顺序；
        - cuse：人层仅按竞争期切片 c_spans 积分（兼容无 c_spans 的旧记录按 [t0, t1] 自然衰减过渡），且在跑未来段仅当 contended=True 时预记。"""
        self.peers(now, every=self.peer_every(pol))
        runs, h_use, h_cuse = self.share_parts(now, pol)
        all_runs = runs + [r for row in self.own_runs(now, pol) if (r := fair_run(row, pol)) is not None]
        use = usage(all_runs, now, pol["hl"], h_use, default_min=_C.DEFAULT_CHARGE_MIN)
        cuse = usage_cuse(all_runs, now, pol["hl"], h_cuse, contended=contended, default_min=_C.DEFAULT_CHARGE_MIN)
        # 放行还会修改两份总量，发布时扣除外池分量即可保留本轮预记。
        self._fair_external = ({}, {})
        if pol.get("fair_scope"):
            external = [r for r in runs if len(r) > 13]
            base_u, base_c = self._fair_other
            self._fair_external = (usage(external, now, pol["hl"], base_u, _C.DEFAULT_CHARGE_MIN),
                                   usage_cuse(external, now, pol["hl"], base_c, default_min=_C.DEFAULT_CHARGE_MIN))
        return use, cuse

    def share(self, now, pol):
        """各项目衰减后的全量 GPU 用量（卡·时，兼容既有调用方；委托 share_pair）。"""
        return self.share_pair(now, pol, contended=False)[0]

    def share_parts(self, now, pol):
        """份额里别的主机的那部分：(别的主机在跑的 [(项目, 卡数, 开始, 预计结束[, c_spans])], 跑完的全量用量 hist_use, 跑完的竞争期用量 hist_cuse)。
        放行与推演共用，历史按开跑池归属，同伴按当前成员与快照归属筛选。"""
        sc = pol.get("pool_hosts")
        h_use, h_cuse = self.hist_share(now, pol["hl"], tuple(sc) if sc is not None else None, pol.get("pool"), pol)
        return self.peer_runs(pol), h_use, h_cuse

    def share_base(self, now, pol):
        """份额里别的主机的在跑列表与全量历史用量（兼容既有调用方；委托 share_parts）。"""
        runs, h_use, _ = self.share_parts(now, pol)
        return runs, h_use

    def hist_share(self, now, hl, hosts=None, pool=None, pol=None):
        """各主机跑完的（usage.jsonl）两份衰减用量 (项目层全量 hist_use, 人层竞争期 hist_cuse)（卡·时，#612/#797）：
        同一次 hist_since 遍历同步增量维护 self.hacc（全量 [t0, t1]）与 self.hcacc（有 c_spans 列表的按各竞争段，无 c_spans 旧行兼容按 [t0, t1]）；
        历史整份重建过、半衰期、池、成员或历史对象换了才从头加。"""
        pol = pol or {}
        scope = pol.get("fair_scope") or {}
        sources = scope.get("pools") or [pool]
        epochs = scope.get("epochs") or {pool: pol.get("fair_epoch")}
        legacy = pol.get("fair_legacy_projects")
        identity = (pool, bool(pol), tuple(sources), tuple(epochs.items()), tuple(legacy or ()), legacy is None)
        acc = getattr(self, "hacc", None)
        cacc = getattr(self, "hcacc", None)
        same = (acc is not None and cacc is not None and acc.hl == hl
                and self.hacc_hosts == hosts and self.hacc_pool == identity)
        new, self.hacc_at = self.hist_since(getattr(self, "hacc_at", None) if same else None)
        if new is None:
            acc = self.hacc = DecayAcc(hl, now, 30 * 86400)
            cacc = self.hcacc = DecayAcc(hl, now, 30 * 86400)
            self.hacc_hosts, self.hacc_pool = hosts, identity
            self._fair_finished = {}
            new = self.hist
        assert acc is not None and cacc is not None
        hs = None if hosts is None else set(hosts)
        source_ids = set(sources)
        if legacy is not None:
            pol = dict(pol, fair_legacy_projects=set(legacy))
        for x in new:
            src = x.get("pool", pool) or None
            if x.get("shared_hist") or src not in source_ids or x.get("fair_epoch") != epochs.get(src):
                continue
            # 只认记了 project 的行（看板的项目 id）：没记的旧行按目录名猜出来的与项目 id 对不上，不计入份额
            p, start, end = x.get("project"), x.get("t0"), x.get("t1")
            if not p or start is None or not end:
                continue
            if not _P.fair_chargeable(pol, p, x, legacy=True):
                continue
            run_id = x.get("attempt_id") or x.get("fair_id")
            if run_id and end + _C.STATUS_STALE_S > now:
                self._fair_finished[run_id] = end
            if pol and pool:
                p = (src or "", p, x.get("fair_owner") or "")
            expires = None
            if "pool" not in x:
                # 旧写端全部退出 7 天后可删池内按成员兼容，池外仍读原有历史。
                if (hs is not None and x.get("host") not in hs) or (pool and hs is None):
                    continue
                if pool:
                    expires = end + 7 * 86400
            n = x.get("cards")
            if x.get("gpu_s") is not None:
                if start >= end:
                    start = end - 1  # 亚秒任务的整数起止可能相同。
                n = x["gpu_s"] / (end - start)
            if n:
                acc.add(p, n, start, end, now, expires)
                if isinstance(x.get("c_spans"), list):
                    for rate, a, b in _competition(x["c_spans"], n, x.get("c_gpu_s")):
                        cacc.add(p, rate, a, b, now, expires)
                else:
                    cacc.add(p, n, start, end, now, expires)
        if not pol or not pool:
            return acc.value(now), cacc.value(now)
        self._fair_finished = {a: t for a, t in self._fair_finished.items() if t + _C.STATUS_STALE_S > now}
        self._fair_sources = {src: ({}, {}) for src in sources}
        self._fair_other = ({}, {})
        total = ({}, {})
        for i, book in enumerate((acc, cacc)):
            for (src, project, owner), value in book.value(now).items():
                key = _P.fair_project(pol, project, owner)
                local = self._fair_sources[src or None][i]
                local[key] = local.get(key, 0.0) + value
                total[i][key] = total[i].get(key, 0.0) + value
                if src != (pool or ""):
                    other = self._fair_other[i]
                    other[key] = other.get(key, 0.0) + value
        return total

    def hist_use(self, now, hl, hosts=None, pool=None):
        """各主机跑完的全量衰减用量（兼容既有调用方；委托 hist_share）。"""
        return self.hist_share(now, hl, hosts, pool)[0]

    def hist_since(self, at):
        """at（上一次跟到的位置，hist_since 给的）之后用量历史新加的行与新的位置：(新行, 位置)；整份重建过、历史对象换了、落后太多或 at 为 None 时新行为 None，
        调用方从头算（份额 hist_share、依赖完成表 hist_last，#612）。普通列表（fit 读的、测试直接赋值的）认不出改了什么，每次从头算。"""
        h = self.hist
        if not isinstance(h, _C.HistRows):
            return None, None
        return (h.since(*at[1]) if at is not None and at[0] is h else None), (h, (h.v, h.base))

    def own_runs(self, now, pol=None):
        """本机在跑的任务 [(项目, 瞬时卡数, 开始, 预计结束, c_spans[, gpu_s, 截止, c_gpu_s])]：算用量，也写进状态的 share.run 给别的主机（#797）。
        无估时且用卡（cards > 0）的在跑任务预计结束按 now + DEFAULT_CHARGE_MIN × 60 保守预记，不改 run_end() 的 None 契约。"""
        out, shares = [], self.live_cards()
        if pol is None:
            pol = getattr(self, "_fair_policy", {"pool": getattr(self, "_sched_pool", None)})
        for j in self.running.values():
            if _C.is_hold(j["name"]) or not same_source(j, pol):
                continue
            cards = shares[id(j)]
            end = self.run_end(j, now, for_share=True)
            if end is None:
                end = now + _C.DEFAULT_CHARGE_MIN * 60.0 if cards > 0 else now
            out.append(run_row(j, cards, round(end), now))
        return out

    def peers(self, now, every=None):
        """别的主机在跑的任务 [(项目, 卡数, 开始, 预计结束[, c_spans])]：各自状态里的 share.run（共享盘上同一个 HOME，池内每 PEER_EVERY_POOL=15s、池外每 PEER_EVERY=60s 重读一次，
        复用 fsig 跳过未变 status.json / returned.json / queues/*.json，几乎零 NFS 开销，#797；STATUS_STALE_S 秒没更新的状态不算，那台 worker 不在）。
        同时按主机记下各自推演（plan，含在跑的 run 条）里每个任务的预计结束（peer_ends，跳过已 stopped 主机）与还会跑的任务（状态里的 todo，见 list_state；peer_todo）：
        依赖等别的主机上的任务时查（dep_state、dep_base_ends、forecast）。
        todo 在那台 worker 不在时（状态没更新、又没有 worker stop 留下的 stopped）DEP_STALE_S 内照样算：续租、重启后那些任务还会跑；
        worker stop 过的（含借用归还）不算。另记下与本机在同一物理机上（状态里共享盘的 clientaddr 相同）的别的主机在跑的任务（peer_box，
        读写拥塞嫌疑的事件里列出）：29、29-15158、29-15159 这类同一物理机的几个容器读到的共享盘计数是同一份，按 addr 归到一起、不相加。
        没过期、没 worker stop 过的状态整份留在 peer_st（推演、共享清单与临时指令），这些主机登记的清单记进 peer_regs（registry 认同一条清单归谁）。
        一并读看板写来的 returned.json（主机清单里已归还的，平台上关了机的自用主机也标成归还）进 gone：它们放行、认领着的行由别的主机代收（run_elsewhere、deps.list_state），依赖照旧按 peer_todo。
        有没有更新看状态里那台 worker 自己写的时刻 t，不看文件修改时间：修改时间是共享盘服务器的时钟，比各容器慢 3 分多钟，看上去总超过 STATUS_STALE_S。"""
        interval = _C.PEER_EVERY if every is None else every
        if now - self.peer_t >= interval:
            self.peer_t, self.peer, self.peer_ends, self.peer_todo, self.peer_box, self.peer_st = now, [], {}, [], [], {}
            self.peer_by = {}
            self.peer_regs = {}
            self.peer_caps = {}
            ret_cache = getattr(self, "peer_ret_cache", None)
            try:
                rsig = _C.fsig(self.p.returned)
            except OSError:
                self.gone = set()
                self.peer_ret_cache = (None, set())
            else:
                if ret_cache and ret_cache[0] == rsig:
                    self.gone = set(ret_cache[1])
                else:
                    try:
                        self.gone = set(json.loads(_C.read(self.p.returned, "{}") or "{}").get("hosts") or [])
                    except (ValueError, AttributeError, TypeError):
                        self.gone = set()
                    self.peer_ret_cache = (rsig, set(self.gone))
            if self.local_home():
                return self.peer
            fcache = getattr(self, "peer_fcache", None)
            if fcache is None:
                fcache = self.peer_fcache = {}
            rcache = getattr(self, "peer_reg_cache", None)
            if rcache is None:
                rcache = self.peer_reg_cache = {}
            addr = ((self.info.get("press") or {}).get("nfs") or {}).get("addr")
            seen_f = set()
            for f in sorted(glob.glob(os.path.join(_C.HOME, "hosts", "*", "status.json"))):
                try:
                    if f == self.p.status:
                        continue
                    seen_f.add(f)
                    sig = _C.fsig(f)
                    cached = fcache.get(f)
                    if cached is not None and cached[0] == sig:
                        st = cached[1]
                    else:
                        st = json.loads(_C.read(f, "{}") or "{}")
                        if isinstance(st, dict):
                            fcache[f] = (sig, st)
                    d = os.path.dirname(f)
                    h = os.path.basename(d)
                    stopped = os.path.exists(os.path.join(d, "stopped"))
                    view = _P.peer_dep_view(st, now, stopped=stopped, stale_s=_C.STATUS_STALE_S, dep_stale_s=_C.DEP_STALE_S)
                    if view is not None:
                        self.peer_todo += [(h, view["age"], view["st_t"], ln) for ln in view["todo"]]
                        self.peer_caps[h] = view["caps"]
                        if view["fresh"]:
                            self.peer_st[h] = st
                            self.peer_ends[h] = view["plan_ends"]
                    if now - (st.get("t") or 0) > _C.STATUS_STALE_S:
                        continue
                    run = [tuple(x) for x in (st.get("share") or {}).get("run") or []] if h in self.peer_st else []
                    self.peer += run
                    if run:
                        self.peer_by[h] = run            # 按来源主机分开，取用时核对成员与快照归属。
                    if addr and (((st.get("info") or {}).get("press") or {}).get("nfs") or {}).get("addr") == addr:
                        self.peer_box += [(st.get("host") or h, j.get("project"), j["name"]) for j in st.get("running") or [] if not j.get("hold")]
                except (OSError, ValueError, TypeError, AttributeError, KeyError):
                    fcache.pop(f, None)
                    continue
            for k in [k for k in fcache if k not in seen_f]:
                fcache.pop(k, None)
            self.peer_regs = {}
            for h in self.peer_st:
                hc = rcache.setdefault(h, {})
                for _f, reg, _rsig, mtime, _ch in _Q.regs(os.path.join(_C.HOME, "hosts", h, "queues"), cache=hc, with_meta=True):
                    if isinstance(reg, Exception):
                        continue
                    try:
                        o = _Q.load_queue(reg, read_env=False)
                        self.peer_regs.setdefault(_P.list_key(o["root"], o["jobs"]), []).append((mtime, h))
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        continue
            for h in [h for h in rcache if h not in self.peer_st]:
                rcache.pop(h, None)
        return self.peer

    def ram_hist_peak(self, j):
        """运行中任务 j 同类历史完成非 OOM 记录最高内存峰值（同 tag 同名 › 同 tag › 同名第一档，防多阶段前段早判 ram_high）。"""
        if not self.hist or not j.get("name"):
            return None
        ix = hist_index(self.hist, getattr(self, "hist_resets", None))
        for kind in (("tag_name", "tag", "name") if j.get("tag") else ("name",)):
            same = [h for h in ix.rows(_C.hist_key(j, kind)) if _P.exit_ok(h) and not h.get("oom") and h.get("ram_peak") is not None][-_C.HIST_N:]
            if same:
                return max(h["ram_peak"] for h in same)
        return None

    def ram_hints(self, now):
        """更新手写内存和显存偏高提醒。"""
        mem = self.info.get("mem")
        oom_cool = (getattr(self, "ram_oom_until", 0.0) or 0.0) > now
        gpu_ok = getattr(self, "gpu_sample_ok", lambda: True)()
        for j in self.running.values():
            j["ram_fit"] = ram_fit(j, now, hist_peak=self.ram_hist_peak(j), mem=mem, oom_cool=oom_cool)
            j["vram_fit"] = (vram_fit(j, now, hist=self.hist, resets=getattr(self, "hist_resets", None))
                             if gpu_ok else None)

    def cpu_hist_peak(self, j):
        """运行中任务 j 同类历史完成记录的最高 1 分钟核数峰值（同 tag 同名 › 同 tag › 去种子号同名第一档，跑成功、非 OOM 的近 HIST_N 条）：
        供 cpu_hints 传入 cpu_fit，避免已知后段高核的多阶段同类任务在前 10 分钟低核阶段早判 cpu_high；无历史为 None。"""
        cr = cpu_hist_rows(self.hist, j, resets=getattr(self, "hist_resets", None))[-_C.HIST_N:]
        return max(h["cores_peak"] for h in cr) if cr else None

    def cpu_hints(self, S, util):
        """运行中任务开跑核数给少、给多（cpu_fit，#46）：
        - low（给少了）：同一次运行一旦判出来就留到跑完（j 的 cpu_fit，写进状态、接管时找回），避免 avg/util 在门槛两侧波动时反复出现、消失；
          队列 .env/命令行显式锁线程 <= give 或同类历史在更高 give 下峰值 <= give × 1.1 时自动抑制（#286）；
        - high（给多了）：仅在整段峰值 cores_peak（及同类历史完成峰值）仍显著低于声明核数时保留；若任务后续进入高核阶段使峰值抬头、不再满足 high，
          自动清除 j["cpu_fit"]（因 cores_peak 单调不减，不会再抖回 high），且本次运行不再反转判为 low，避免多阶段任务产生 cpu_high ↔ cpu_low 反向乒乓。
        给少了的建议核数按这台此刻的快照 S 封顶（cpu_budget：配额减同机别的任务已记的、同类几条同时在跑就均分，#112）。
        fit 开车道（gpu_slack）要的是此刻的样子，照旧现算，不用这份。"""
        ngpus = snap_ngpus(S)
        for j in self.running.values():
            prev = j.get("cpu_fit")
            if prev and prev.get("how") == "low":
                continue
            e = j.get("est")
            give = cpus_export(cpu_threads(e), S["cpu_cap"], job_ngpu(j), ngpus) if e else None
            tc = job_thread_cap(j, env_of=self.qenv) if give is not None else None
            hp = cpu_higher_peak(self.hist, j, give, resets=getattr(self, "hist_resets", None)) if give is not None else None
            cur = cpu_fit(j, S["cpu_cap"], util, cpu_budget(S, j), ngpus,
                          hist_peak=self.cpu_hist_peak(j), thread_cap=tc, higher_peak=hp)
            if prev and prev.get("how") == "high":
                if cur and cur.get("how") == "high":
                    j["cpu_fit"] = cur
                else:
                    j["cpu_fit"] = None
                    j["cpu_high_cleared"] = True
            elif cur and cur.get("how") == "low" and j.get("cpu_high_cleared"):
                j["cpu_fit"] = None
            else:
                j["cpu_fit"] = cur

    def io_suspect(self, now):
        """读写拥塞嫌疑（只记录、不拦，#4 维护者定）：在跑的任务已跑过同类历史预计时长（duration 的 same）的 SLOW_RATIO 倍，
        同时共享盘慢（nfs_slow），记一条 io_suspect 事件；同一任务只记一次（io_sus，写进状态、接管时找回）。不改准入与推演。
        事件里列出同一物理机上在跑的别的任务（本机的与 peers 读的 peer_box）；共享盘的延迟与次数只用本机这一份，不把同机几个容器的同一份计数相加。"""
        nf = self.slow
        if not nf:
            return
        for j in list(self.running.values()):
            if j.get("io_sus") or _C.is_hold(j["name"]):
                continue
            d = duration(self.hist, {"name": j["name"], "project": j.get("project"), "est_min": j.get("est_min"), "kind": j.get("kind", "queue")}, self.model(),
                         self.k_of(j), resets=getattr(self, "hist_resets", None), require_eta=True)  # 按它自己的同卡并行数比：挤着跑的不和单跑的记录比（#86）
            if not d or not d["same"]:
                continue
            minutes = d["min"]
            if not isinstance(minutes, (int, float)) or now - j["t0"] < _C.SLOW_RATIO * minutes * 60:
                continue
            j["io_sus"] = round(now)
            box = [x["name"] for x in self.running.values() if x is not j and not _C.is_hold(x["name"])] + ["%s 的 %s" % (h, n) for h, _, n in self.peer_box]
            self.event("io_suspect", "读写拥塞嫌疑：%s 已跑 %.0f 分钟，同类历史约 %.0f 分钟（%s）；共享盘此刻 %.0f ms/次（本机基线 %.0f），%.1f 次/秒；同一物理机上还在跑：%s" % (
                j["name"], (now - j["t0"]) / 60, minutes, d["src"], nf["ms"], nf["base"], nf["ops"], "、".join(box[:6]) or "没有别的任务"),
                name=j["name"], project=j.get("project"), ms=nf["ms"], base=nf["base"], box=box[:12])
