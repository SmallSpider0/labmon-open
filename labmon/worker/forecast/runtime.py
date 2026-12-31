"""推演：发布与诊断。"""
import math
import time as _time
from copy import copy
from itertools import groupby
from operator import itemgetter
from typing import Callable
from .. import common as _C, plan_view as _PV
from .process import FORECAST_PROCESS, ForecastProcess, _context, _state
from .protocol import Budget, FrozenIR
from .solvers import solve_selected
from .base import _ForecastTimeout, _forecast_start
from .collect import _Collect
from .input import _FrozenDict, _ForecastBackoff, _progress, _same_events, build_forecast_input
from .keys import _plan_changes
from .result import solve_forecast


def status_plan(worker):
    """超时只给本轮状态附记耗时，保留发布计划的内容、身份与时间戳。"""
    diag = worker.forecast_diag
    if diag and (diag["aborted"] or diag.get("reason") == "backoff"):
        return dict(worker.plan, over=round(diag.get("timeout_ms", diag["elapsed_ms"]) / 1000),
                    **({"reuse": "budget"} if worker.plan["t"] else {}))
    return worker.plan


def _occupancy(states):
    future, running = {}, set()
    for host, state in states.items():
        for lane in (state.get("plan") or {}).get("lanes", ()):
            for job in lane["jobs"]:
                key = _PV.row_key(lane, job)
                if job.get("run"):
                    running.add(key)
                else:
                    future[key] = (job.get("host") or host, frozenset(job["gpus"]), job["t0"], job["t1"])
        running.update(_PV.row_key(j, j) for j in state.get("running", ()))
    return future, running


def _flips(rows):
    """按旧起点分组，用树状数组数严格逆序对。同秒并发没有先后。"""
    ranks = {t: i for i, t in enumerate(sorted({t for _, t in rows}), 1)}
    tree = [0] * (len(ranks) + 1)
    seen = flips = 0
    for _, group in groupby(sorted(rows), key=itemgetter(0)):
        batch = [ranks[t] for _, t in group]
        for i in batch:
            flips += seen
            while i:
                flips -= tree[i]
                i -= i & -i
        for i in batch:
            seen += 1
            while i < len(tree):
                tree[i] += 1
                i += i & -i
    return flips


def _drift(previous, current):
    old, before = previous
    new, live = current
    stats: dict = dict(jobs=len(new), common_jobs=0, moved_host=0, moved_gpu=0, time_only=0,
                       max_dt0_s=0, max_dt1_s=0, first_diverge=None)
    stats["tail_churn"] = len((old.keys() ^ new.keys()) - live - before)
    cards = {}
    first = math.inf
    for i, (key, row) in enumerate(new.items()):
        if key not in old:
            continue
        stats["common_jobs"] += 1
        a, b, c, d = old[key]
        h, g, t, end = row
        stats["max_dt0_s"] = max(stats["max_dt0_s"], abs(t - c))
        if d is not None and end is not None:
            stats["max_dt1_s"] = max(stats["max_dt1_s"], abs(end - d))
        if a == h:
            for card in b & g:
                cards.setdefault((h, card), []).append((c, t))
        if a != h:
            kind = "moved_host"
        elif b != g:
            kind = "moved_gpu"
        elif (c, d) != (t, end):
            kind = "time_only"
        else:
            continue
        stats[kind] += 1
        if t < first:
            first = t
            stats["first_diverge"] = {"index": i, "kind": kind}
    stats["order_flips"] = sum(map(_flips, cards.values()))
    return stats


def _plan_drift(old, new, host):
    return _drift(_occupancy({host: dict(plan=old)}), _occupancy({host: dict(plan=new)}))


def _published_occ(w, result, pol):
    meta = result["plan_meta"]
    if meta["planner_host"] != w.host:
        return _occupancy({w.host: result})
    states = {h: w.peer_st[h] for h in meta["input_versions"] if h in w.peer_st}
    states[w.host] = dict(result, t=result["plan"]["t"], shared_room=result["shv"],
                          job_limit_revision=pol.get("job_limit_revision"), todo=w.todo)
    return _occupancy(_PV.project(states) if len(states) > 1 else states)


def _initial():
    return dict(plan=dict(t=0, lanes=[]), plan_key=None, _plan_anchors=None, starts={}, ends={}, shq={}, shv=None,
                gang_eta={}, plan_meta=None, plan_index=[], plan_peers={}, forecast_diag=None,
                _forecast_retry=None, _prev_plan_epoch=0)


def _regresses(w, result):
    old, meta = w.plan_meta or {}, result["plan_meta"]
    if (meta.get("complete") or not old.get("computed_at") or old.get("planner_host") != meta.get("planner_host")
            or meta.get("aggregate_complete") and not old.get("aggregate_complete")):
        return False
    return (meta["exact_until"] < old.get("exact_until", 0)
            or old.get("aggregate_complete") and not meta.get("aggregate_complete")
            or "aggregate" in w.plan and not result["plan"].get("aggregate")
            or w.starts and not result["starts"] and not meta.get("aggregate_complete"))


class ForecastRuntime:
    """主循环独占发布权。整版换引用，命中和超时沿用上一版的占用差分。"""
    def __init__(self):
        self.process = None
        self.reset()

    def start(self, procs, log=None):
        if FORECAST_PROCESS and self.process is None:
            self.process = ForecastProcess(procs, log=log)

    def close(self):
        if self.process:
            self.process.close()
            self.process = None
        self.pending = None
        self.accepted = self.seq = self.now = 0
        self.latest = self.deferred = self.candidate = None
        self.invalid = False
        self.status_frame = None

    def reset(self):
        self.close()
        self.published = _initial()

    @property
    def occ(self):
        return self.published.get("occ")

    def publish(self, result, diag, occ, retry):
        if result:
            self.invalid = False
            self.candidate = None
        self.published = dict(self.published, **result, forecast_diag=diag, _forecast_retry=retry, occ=occ)

    def forecast(self, w, queues, reqs, limits, now, pol):
        marks = {"start": _time.monotonic(), "passes": 0,
                 "periodic": w.plan_key is not None and now - w.plan["t"] >= _C.FORECAST_EVERY}
        token = _forecast_start.set(marks["start"])
        samples, result, fc = {}, {}, None
        aborted = False
        try:
            fc = build_forecast_input(w, queues, reqs, limits, now, pol, samples=samples, marks=marks)
            marks["solve"] = _time.monotonic()
            if self.process and self._dispatch(w, fc, marks, samples):
                return
            if fc.reuse:
                solve_forecast(fc, marks)
            else:
                self._observe(w, fc)
                self._begin(w, fc, marks)
                prior = (w.plan_meta or {}).get("horizon_covered_s")
                if prior and not self.invalid:
                    marks["prev_horizon"] = prior
                result = solve_selected(FrozenIR(fc), Budget(marks["start"], marks=marks)).unpack(marks)
                marks.update(state=_state(marks), refinement=0)
        except _ForecastBackoff:
            pass
        except _ForecastTimeout:
            self._cancel()
            samples = {}
            aborted = True
            marks["state"] = "timeout"
        finally:
            _forecast_start.reset(token)
        if self._publish(w, fc, pol, now, marks, result, aborted) or not result:
            vars(w).update(samples)

    def _cancel(self):
        if self.process and self.pending:
            self.process.submit(None)
            self.pending = self.deferred = None

    def _observe(self, w, fc):
        # 相邻采样逐跳核对，避免数轮前已运行、现已完工的行被误当作撤单。
        self.now = fc.as_of
        previous = (self.latest or w.plan_key) if self.pending or w.plan_key is not None else None
        self.latest = fc.key
        if previous is not None and _progress(previous, fc.key):
            return True
        self.invalid = True
        self.candidate = None
        return False

    def _begin(self, w, fc, marks):
        proc = self.process
        stage = proc.stage if proc and self.pending else None
        trigger = _trigger(w.plan_key, fc.key, w.plan, fc.as_of, {})
        self.seq = proc.submit(fc) if proc else self.seq + 1
        trigger.update(request_seq=self.seq, preempted=stage is not None, preempted_stage=stage)
        marks["trigger"] = trigger
        if proc:
            marks.pop("retry_key", None)
            self.pending = (_context(fc), marks, self.seq)
            self.deferred = None

    def _dispatch(self, w, fc, marks, samples):
        vars(w).update(samples)
        if fc.reuse:
            self.latest, self.now = fc.key, fc.as_of
            self.deferred = None
            cancelled = bool(self.pending)
            if self.pending:
                if self.seq == self.accepted or _same_events(fc.key, self.pending[0].key, True):
                    self.poll(w)
                    return True
                self._finish(w, *self.pending[:2], "cancelled")
                self._cancel()
            self.latest, self.invalid, self.candidate = w.plan_key, False, None
            return cancelled
        stable = self._observe(w, fc)
        if self.pending and stable:
            prior = self.pending[0]
            if fc.as_of - prior.as_of < _C.FORECAST_EVERY:
                # 只留最后一份新输入。当前请求先冲深档，终结后立即接续。
                self.deferred = None if _same_events(fc.key, prior.key, True) else (fc, marks)
                self.poll(w)
                return True
            self.deferred = None
            self.poll(w)
            if self.pending:
                self._finish(w, *self.pending[:2], "timeout")
        self._begin(w, fc, marks)
        return True

    def poll(self, w):
        if not self.process or not self.pending:
            return False
        fc, marks, serial = self.pending
        finished = self.process.request is None
        frame = self.process.poll()
        accepted = False
        if frame:
            seq, stage, result, stats = frame
            if seq != serial:
                return False
            timing = dict(marks, **stats)
            timing.update(start=marks["start"], stage_start=stats["start"], received=_time.monotonic(),
                          refinement=stage, state=stats.get("state") or _state(stats, not stats["final"]))
            result.update(plan_key=_FrozenDict(fc.key, **result["plan_key"]), _plan_anchors=fc.next_anchors)
            accepted = self._publish(w, fc, fc.policy, fc.as_of, timing, result, False)
            if accepted:
                self.accepted = serial
            finished = stats["final"]
        elif finished and getattr(self.process, "terminal", None):
            accepted = self._finish(w, fc, marks, self.process.terminal)
        if finished:
            self.pending = None
            if self.deferred:
                self._begin(w, *self.deferred)
        return accepted

    def _finish(self, w, fc, marks, state):
        diag = w.forecast_diag or {}
        if diag.get("request_seq") != self.seq:
            marks.update(state=state, passes=0)
            self._publish(w, fc, fc.policy, fc.as_of, marks, {}, False)
        else:
            self.published["forecast_diag"] = dict(diag, state=state)
        return self._release(w, state)

    def _release(self, w, state):
        if not self.candidate or state not in ("capped", "exhausted", "timeout"):
            return False
        rank, result, occ = self.candidate
        if self.now - w.plan_meta.get("computed_at", 0) < _C.FORECAST_EVERY:
            return False
        self.publish(result, dict(w.forecast_diag, state=state, decision="expired", published_seq=rank[-1]), occ, None)
        return True

    def _publish(self, w, fc, pol, now, marks, result, aborted):
        last = w.forecast_diag or {}
        occ, marks["drift"] = self._changes(w, result, pol, aborted, last)
        marks["end"] = _time.monotonic()
        diag, retry = w._diagnose(fc, marks, aborted, result, now, w.plan_key, last)
        if result and not self.invalid and _regresses(w, result):
            meta = result["plan_meta"]
            rank = (meta["aggregate_complete"], meta["exact_until"], now, self.seq)
            if not self.candidate or rank >= self.candidate[0] or now - self.candidate[0][2] >= _C.FORECAST_EVERY:
                self.candidate = rank, result, occ
            diag["decision"] = "candidate"
            self.published["forecast_diag"] = diag
            return self._release(w, diag["state"])
        self.publish(result, diag, occ, retry)
        return bool(result) or aborted and self._release(w, "timeout")

    def _changes(self, w, result, pol, aborted, last):
        occ = self.occ
        if result:
            previous = occ if w.plan_meta and w.plan_meta.get("planner_host") == result["plan_meta"]["planner_host"] else None
            occ = _published_occ(w, result, pol)
            drift = _drift(previous or ({}, set()), occ)
            if previous is None:
                drift["tail_churn"] = 0
        else:
            drift = _drift(({}, set()), ({}, set()))
            drift.update((k, last[k]) for k in drift if k in last)
            if aborted:
                drift["first_diverge"] = None
            if last.get("reason") == "cold":
                drift["common_jobs"] = drift["jobs"]
        return occ, drift

    def status(self, w):
        fields = {k: self.published[k] for k in ("forecast_diag", "plan_peers", "plan_index") if self.published[k]}
        return dict(fields, plan_meta=_PV.status_meta(w), plan=status_plan(w))


def _field(name):
    def set_value(w, value):
        rt = w._forecast_runtime
        rt.published = dict(rt.published, **{name: value})
    return property(lambda w: w._forecast_runtime.published[name], set_value)


_COUNTERS = ("input_jobs", "input_lanes", "dep_edges", "pass_completed", "ticks", "fit_calls",
             "ready_calls", "launched", "max_candidates", "horizon_covered_s",
             "tail_ticks", "tail_probes", "place_calls", "ready_probes", "wake_skips", "wake_hits", "stale_events", "audit_fallbacks")


def _reason(marks, old, key, periodic):
    # 命中直接返回，定时重算即使值相等也会换成新键。
    if marks.get("backoff"):
        return "backoff"
    if old is None:
        return "cold"
    if marks.get("soft"):
        return "soft_throttled"
    if periodic:
        return "periodic"
    return "hit" if old is key else "changed"


def _timings(diag, marks):
    end = marks["end"]
    main = marks.get("main", end)
    sample = marks.get("sample", main)
    solve = marks.get("solve", end)
    expand = solve - main if "main" in marks else 0
    # 阶段只在同一进程内相减。父端从提交到取帧的间隔扣掉本档子进程用时。
    start = marks.get("stage_start", solve if "main" in marks else end)
    stage = marks.get("solve_s", 0)
    finish = start + stage if "received" in marks else end
    eta = marks.get("eta_hi", finish)
    hints = marks.get("par_hints", finish)
    done = marks.get("done", finish)
    wait, publish = 0., finish - done
    if "received" in marks:
        wait = marks["received"] - solve - stage
        publish += end - marks["received"]
    for name, duration in (
        ("collect", sample - marks["start"]), ("key", main - sample), ("expand", expand),
        ("main", expand + (eta - start)), ("eta_hi", hints - eta), ("par_hints", done - hints),
        ("tail", marks.get("tail_s", 0)), ("next", marks.get("next_s", 0)),
        ("async", wait), ("publish", publish), ("elapsed", end - marks["start"]),
    ):
        diag[name + "_ms"] = round(1000 * max(0., duration), 3)


def _trigger(old, key, plan, now, marks) -> dict:
    age = now - plan["t"] if plan["t"] else None
    periodic = marks.get("periodic", age is not None and age >= _C.FORECAST_EVERY)
    changed = [] if old is None or old is key else _plan_changes(old, key)
    return dict(reason=_reason(marks, old, key, periodic), periodic=periodic, changed=changed,
                hard_changed=bool(changed and not _same_events(key, old)),
                prev_age_s=None if age is None else round(age, 3))


def _forecast_diag(old, key, plan, now, marks, aborted, result, host, versions, jobs):
    stats = marks.get("drift") or _plan_drift(plan, result["plan"], host)
    trigger = marks.get("trigger") or _trigger(old, key, plan, now, marks)
    diag = dict(stats, **trigger, decision="published" if result else "retained",
                peer_version=max(versions, default=None),
                peer_age_max_s=round(max(0, now - min(versions)), 3) if versions else None,
                aborted=aborted, passes=marks["passes"])
    diag.update((name, marks.get(name, 0)) for name in _COUNTERS)
    diag.update(pass_started=marks["passes"], partial=bool(result and marks.get("partial")),
                abort_phase=marks.get("phase", "input") if aborted else None)
    diag.update((k, marks[k]) for k in ("stage_s", "refinement", "state") if k in marks)
    _timings(diag, marks)
    return diag


class ForecastMixin(_Collect):
    _forecast_runtime: ForecastRuntime
    _forecast_retry: tuple
    wlog: Callable

    def __copy__(self):
        sample = object.__new__(type(self))
        vars(sample).update(vars(self), _forecast_runtime=copy(self._forecast_runtime))
        return sample

    def forecast(self, queues, reqs, limits, now, pol):
        self._forecast_runtime.forecast(self, queues, reqs, limits, now, pol)

    def _diagnose(self, fc, marks, aborted, result, now, old, last):
        retry = None
        key = marks.get("key", old)
        versions = fc.peer_versions if fc else tuple(st["t"] for st in self.peer_st.values() if st.get("t"))
        diag = _forecast_diag(old, key, self.plan, now, marks, aborted, result, self.host, versions,
                              (self.forecast_diag or {}).get("jobs", 0))
        if marks.get("backoff"):
            retry = self._forecast_retry
            diag.update(timeouts=marks["timeouts"], backoff_s=round(marks["backoff"], 3),
                        timeout_ms=last.get("timeout_ms", last.get("elapsed_ms")))
        elif aborted and "retry_key" in marks and _C.FORECAST_BUDGET_S > 0 and marks["end"] - marks["start"] >= _C.FORECAST_BUDGET_S:
            count = marks.get("timeouts", 0) + 1
            delay = min(_C.FORECAST_EVERY, _C.FORECAST_BUDGET_S * 2 ** min(3, count - 1))
            retry = (marks["retry_key"], count, marks["end"], delay)
            diag.update(timeouts=count, backoff_s=delay)
        self._warn_budget(aborted, result, marks, diag)
        for k in ("solver", "fallback"):
            diag[k] = marks.get(k, last.get(k, ""))
        return diag, retry

    def _warn_budget(self, aborted, result, marks, diag):
        if aborted or "over" in result.get("plan", {}):
            if not (self.forecast_diag or {}).get("aborted") or (self.forecast_diag or {}).get("changed") != diag["changed"]:
                action = ("沿用上次排期" if self.plan["t"] else "暂无可用排期") if aborted else "跳过进一步推演"
                self.wlog("推演用了 %.1f 秒，超过预算 %g 秒，%s" % (marks["end"] - marks["start"], _C.FORECAST_BUDGET_S, action))


for _name in _initial():
    setattr(ForecastMixin, _name, _field(_name))
