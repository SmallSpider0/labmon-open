"""离线对照已登记求解器。只输出脱敏统计，原始输入、计划、异常正文均不写出。

可用 --baseline-dir 指向可信旧版源码树。分层回放只读状态和历史终态，缺失规格的行按
单卡、10 GiB、一个核估算。比较的是相同重建输入，不代表复现了全部现场参数。
"""
import argparse
import gc
import cProfile
import pstats
from collections import Counter
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from copy import deepcopy
import importlib.util
import io
import inspect
import json
from pathlib import Path
from statistics import median
import sys
import time
import tracemalloc
from types import SimpleNamespace
from typing import Any, List, Optional, Tuple
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labmon.worker import common, forecast as fc, plan_view, pure  # noqa: E402
from labmon.worker.forecast import solvers  # noqa: E402
from labmon.worker.forecast.base import _future_jobs  # noqa: E402
from labmon.worker.forecast.runtime import _plan_drift  # noqa: E402
from labmon.worker.forecast.protocol import Budget, FrozenIR  # noqa: E402


def synthetic(n) -> List[dict]:
    now = 1000000
    rows = []
    for i in range(4):
        names = ["j%d" % j for j in range(i, n, 4)]
        rows.append(dict(project="p%d" % i, queue="q", root="r", joint="l%d" % i,
                         jobs=names, util=55, deps={b: [["p%d" % i, a]] for a, b in zip(names[::4], names[2::4])},
                         requirements={x: [1, 8 + j % 9] for j, x in enumerate(names)},
                         admission={x: 6 + j % 17 for j, x in enumerate(names)}))
    room = dict(cards=[[i, 40960, 40960, ""] for i in range(2)], ng=2, nrun=1,
                jobs=[[now - 60, now + 180, "run", [0], [9216], 0, 1, 1, None, None, 0, 0]],
                run_clocks={"0": dict(equiv_run_s=60, mono_elapsed=60, natural_t1=now + 180)},
                proj={"0": "active"}, ps_d0={"0": 240}, ps_cr={"0": 1})
    return [dict(t=now, host=h, shared_room=deepcopy(room), todo=rows, shared_lists=[], running=[],
                 share=dict(pool=h, local_use={})) for h in ("a", "b")]


SCENARIOS = ("plain", "limit_trial", "limit_bans", "mixed_limit", "ps_retime", "barrier", "fold_bans")
WEEK = 7 * 86400


def scenario(name, n=3000):
    """四条联合清单，共享六卡。折批反例固定为双机单卡、同池同模板。"""
    if name not in SCENARIOS:
        raise ValueError(name)
    fold = name == "fold_bans"
    states = synthetic(4 if fold else n)
    lanes = states[0]["todo"]
    if fold:
        names = [f"{family}_seed{i}" for family, count in (("good", 370), ("bad", 10), ("ok", 100))
                 for i in range(count)]
        lanes = [dict(lanes[0], jobs=names, project="p", deps={}, requirements=dict.fromkeys(names, [1, 8]))]
    for lane in lanes:
        jobs = lane["jobs"]
        modes = dict.fromkeys(jobs, "gpu" if fold else "none")
        if name == "barrier":
            modes.update(dict.fromkeys(jobs[::29], "host"))
        lane.update(par=4 if fold else 5, known_short=False, modes=modes, shared=pure.DOMAIN,
                    admission={x: 60 if fold else 25 + i % 31 for i, x in enumerate(jobs)})
        if name == "ps_retime":
            lane.update(util=75, timeouts=dict.fromkeys(jobs[::9], 37), v_tail=4)
    for i, st in enumerate(states):
        st["todo"] = lanes
        room = st["shared_room"]
        size = 1 if fold else 4 - 2 * i
        room.update(ng=size, cards=[[g, 40960, 40960, ""] for g in range(size)])
        if fold:
            st["share"]["pool"] = "short"
            room.update(max_job_min=90, trial_bans={"p": ["bad"]})
        elif name != "plain" and (i or name in ("limit_trial", "limit_bans")):
            room.update(max_job_min=60)
            if name in ("limit_bans", "mixed_limit"):
                room["trial_bans"] = {"p0": lanes[0]["jobs"][::19]}
    return states


def step7(source, engine=fc):
    return engine.process._step(source, lambda: False, 4, WEEK)


def scale_states(n):
    """双池六卡。每五行有一行散任务，两个单池项目为联合清单提供跨池前置。"""
    states = synthetic(4)
    owners = {"p%d" % i: "u%d" % i for i in range(8)}
    for i, st in enumerate(states):
        size = 4 - 2 * i
        st["shared_room"].update(ng=size, cards=[[g, 40960, 40960, ""] for g in range(size)],
                                 owners=owners, max_job_min=(8, 2)[i])
        st["share"].update(local_cuse={"p%d" % i: .1}, local_use={"p%d" % i: .1})
        st["todo"] = []
    for i, project in enumerate(owners):
        names = ["j%d" % j for j in range(i, n, 8)]
        deps, admission, requirements, modes = {}, {}, {}, {}
        for j, name in enumerate(names):
            if j % 256 == 192 and i >= 2:
                parent = i % 2
                deps[name] = [["p%d" % parent, "j%d" % (8 * (j - 32) + parent), i % 3 == 0]]
            scatter = j % 320 >= 256
            minutes = (1 + (j * 7 + i) % 4) if scatter else (1, 2, 1.5, 2.5)[i % 4]
            admission[name] = min(minutes, 2) if i == 1 else minutes
            requirements[name] = [1, (8, 12, 16, 32)[j % 4] if scatter else 12]
            modes[name] = "host" if scatter and j % 64 == 63 else "gpu" if i % 3 == 0 else "none"
        q = dict(project=project, queue="q", root="r", joint="l%d" % i if i >= 2 else None,
                 jobs=names, deps=deps, util=45, admission=admission, requirements=requirements,
                 modes=modes, shared="domain", known_short=True, par=12)
        for st in states if i >= 2 else [states[i]]:
            st["todo"].append(q)
    return states


def solve(source, name="hybrid_fluid", near=0, soft=2.0):
    start = time.monotonic()
    budget = Budget(start, near_s=near, soft_s=soft, hard_s=-1 if soft < 0 else 30)
    result = solvers.solve_selected(FrozenIR(source), budget, name)
    if result.diagnostics.actual_solver != name:
        raise ValueError
    return result.publication, round((time.monotonic() - start) * 1000, 3)


def _spec(name, lane, cards):
    deps = (lane.get("deps") or {}).get(name, ())
    ng, vram = (lane.get("requirements") or {}).get(name, (1, 10))[:2]
    minutes = (lane.get("admission") or {}).get(name) or 30
    hints = dict(ngpu=ng, vram=vram, src="提示值", ram=0, ram_src="提示值", cpus=1, util=lane.get("util"),
                 cpu_src="提示值", tag=None, admit_min=minutes, q=lane,
                 deps=["/".join(d[:2]) for d in deps if not d[2:3] or not d[2]],
                 deps_any=["/".join(d[:2]) for d in deps if d[2:3] and d[2]])
    if "modes" in lane:
        hints.update(excl=lane["modes"][name], known_short=lane["known_short"])
    elif isinstance(lane.get("known_short"), dict) and lane["known_short"].get(name):
        hints["known_short"] = True
    hints["timeout_min"] = (lane.get("timeouts") or {}).get(name) or lane.get("timeout_min")
    return pure.job_spec({"gpus": cards}, name, hints, hints, minutes, **({"v_tail": lane["v_tail"]} if "v_tail" in lane else {}))


def _specs(names, q, cards):
    """合成清单按声明参数复用生产规格。依赖行和快照逐行还原。"""
    cache = {}
    for name in names:
        if "modes" not in q or name in q["deps"] or name in (q.get("timeouts") or {}):
            yield _spec(name, q, cards)
            continue
        key = (*q["requirements"][name], q["admission"][name], q["modes"][name])
        if key not in cache:
            cache[key] = _spec(name, q, cards)
        yield dict(cache[key], name=name)


def _run_info(state, jobs):
    """房间只记占用，投影还要核对运行模式和原车道。"""
    active = {(x["project"], x["name"]): x for x in state["running"]}
    info = {}
    for job in jobs:
        row = active.get((job["project"], job["name"]), {})
        if row.get("share_gpu"):
            job["share_gpu"] = True
        fields = {k: row[k] for k in ("root", "queue", "joint", "shared", "generation") if k in row}
        info[job.get("lane") or job["key"]] = dict(fields, project=job["project"], kind=row.get("kind", "slot"))
    return info


def _queues(states, local, counts):
    lanes, shared, speers = {}, {}, {}
    info = _run_info(states[0], local["jobs"])
    claimed = {(r["project"], r["name"]) for s in states for r in s["running"]}
    claimed.update((q["project"], n) for s in states for q in s["todo"] for n in q.get("claimed", ()))
    for st in states:
        lists = {(q["project"], q["root"], q["jobs"]): q for q in st["shared_lists"]}
        for q in st["todo"]:
            p = q["project"]
            path = (p, q["root"], q["queue"])
            k = q.get("joint") or repr(path)
            if k in lanes:
                continue
            names = [n for n in q["jobs"] if (p, n) not in claimed]
            if not names:
                continue
            counts["estimated_specs"] += sum(n not in q.get("requirements", {}) for n in names)
            jobs = list(_specs(names, q, local["cards"]))
            spec = lists.get(path, {})
            hosts = [s["host"] for s in states] if q.get("joint") else [st["host"]]
            pool = q.get("shared") or st["share"]["pool"]
            lanes[k] = dict(key=k, joint=q.get("joint"), ctl=q.get("ctl"), project=p, kind="queue", shared=pool,
                            jobs=jobs, run=[], hosts=hosts, par=spec.get("par") or q.get("par") or 6,
                            per_host=spec.get("per_host") or q.get("per_host"), allowed=None, since=local["t"], ext=[], ext_hosts=[])
            if q.get("joint"):
                lanes[k]["wait_pools"] = {w["name"]: w["wait_pool"] for host in states for w in host.get("waiting", ())
                                           if w.get("joint") == k and w.get("generation") == q.get("generation")
                                           and w.get("wait_pool") == host["share"]["pool"]}
            shared[k] = dict(fc=True, take=states[0]["host"] in hosts, pk=k, pool=pool)
            speers[k] = {h: dict(take=True) for h in hosts}
            info[k] = dict(project=p, shared=pool, joint=q.get("joint"), kind="queue",
                           root=q["root"], queue=q["queue"], generation=q.get("generation"))
    return ([], lanes, shared, {}, info, {}, set(), set()), speers


def workload(states, change="", prev=None, engine=fc) -> Tuple[Any, Counter]:
    st, peer = states
    now = max(s["t"] for s in states)
    a, b = st["host"], peer["host"]
    room = engine._RoomHost(st["shared_room"])
    local: dict = dict(room.S, jobs=room.own[:room.nrun], epoch=0, caps=(room.card_cap, None), reg=None,
                 spare=[], model=room.model, room_full=[], pool_holds=[], t=now)
    view = deepcopy(peer["shared_room"])
    counts = Counter(running=len(local["jobs"]) + view["nrun"])
    queues, speers = _queues(states, local, counts)
    host_pool = {s["host"]: s["share"]["pool"] for s in states}

    def ledger(s) -> dict:
        share = s["share"]
        pol = dict(common.POLICY, pool=share["pool"], own=s["shared_room"].get("owners", {}))
        pol.update(pure.limit_view(s["shared_room"]))
        return dict(pol=pol, use=dict(share["local_use"]), cuse=share.get("local_cuse", {}),
                    peer_runs=[], peer_wait=[])

    book = ledger(st)
    if change in ("eta", "eta2"):
        next(y for y in local["jobs"] if y.get("t1"))["t1"] += 2 if change == "eta2" else 1
    elif change == "tail_eta":
        row = next(iter(queues[1].values()))["jobs"][-1]
        row["dur"] += 2 / 60
    elif change == "hist_share":
        project = next(iter(queues[1].values()))["project"]
        book["use"][project] = book["use"].get(project, 0) + .001
    elif change == "run_clocks":
        clock = next(iter(view["run_clocks"].values()))
        for key in ("equiv_run_s", "mono_elapsed", "natural_t1", "overrun_at"):
            if clock.get(key) is not None:
                clock[key] += 1
    elif change == "external":
        view["cards"][0][2] -= 64
    extra = dict(host_pool=host_pool, pools={host_pool[b]: ledger(peer)} if host_pool[b] != host_pool[a] else {})
    live = {(r["project"], r["name"]) for state in states for r in state["running"]}
    ends = {k: v for state in states for k, v in pure.forecast_ends(state).items() if k in live}
    dead = set()
    if "_history" in st:
        pending = {(q["project"], x["name"]) for q in queues[1].values() for x in q["jobs"]}
        for k, (status, _) in st["_history"].items():
            if k in pending or k in live:
                continue
            if status == "done":
                ends[k] = 0
            elif status == "failed":
                dead.add(k)
    data: dict = dict(host=a, hosts={a: local, b: dict(t=peer["t"], job_limit_revision=peer.get("job_limit_revision"))}, views={b: view}, as_of=now,
                sim_base=local, policy=book["pol"], queues=queues, speers=speers, reqs=[], overrides=[],
                dependencies=dict(dead=dead, blocked={}, lanes=[], index={}, stale=set(), ends=ends, running={}),
                fair_share=dict(use=book["use"], cuse=book["cuse"], runs=[], wait=set(), extra=extra),
                live_ram={}, prev_place=engine._prev_place(prev, now) if prev else {},
                events=dict(component=(a, [a, b]), guest_gpus=[], shut=False, throttled=False),
                key={}, next_anchors={}, reuse="")
    inputs = sys.modules[engine.ForecastInput.__module__]
    queues, base, views, prev = inputs._freeze_lanes(queues, local, data["views"], data["prev_place"])
    data["hosts"][a] = base
    data.update(queues=queues, sim_base=base, views=views, prev_place=prev)
    return SimpleNamespace(**inputs._freeze(data, {})), counts


def baseline(root):
    spec = importlib.util.spec_from_file_location("_reference", root / "labmon/worker/__init__.py")
    if not spec or not spec.loader:
        raise ImportError
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.forecast


def run(source, name, engine=fc, limit=48, trace=None, *, stop=None, prior=0):
    """固定工作量只替换软截止判断，仍由原推进器在完整事件边界停下。"""
    marks: dict = dict(passes=0, prev_horizon=prior)
    with ExitStack() as stack:
        if limit or stop is not None:
            for runner in (engine._BacklogRunner, engine._ForecastRun):
                stack.enter_context(patch.object(sys.modules[runner.__module__], "_soft_expired",
                                                 lambda *a: (marks["launched"] >= limit if stop is None else
                                                             marks["horizon_covered_s"] >= stop)))
        if trace is not None:
            instrument(engine, stack, trace)
        start = marks["start"] = time.monotonic()
        if engine is fc:
            out = solvers.solve_selected(FrozenIR(source), Budget(start, soft_s=2, marks=marks), name)
            if out.diagnostics.actual_solver != name:
                raise ValueError
            plan = out.publication
        else:
            stack.enter_context(patch.object(engine._C, "FORECAST_SOFT_BUDGET_S", 2))
            plan = engine.solve_forecast(source, marks)
        return plan, marks, (time.monotonic() - start) * 1000


def instrument(engine, stack, trace):
    """只在差分遍记录精确事件，计时遍不装探针。"""
    runner = engine._BacklogRunner
    launch, reserve, ps = runner._commit_launch, runner._pick_barrier, engine._ps_apply_t1

    def record_launch(self, t, push, best, x, got, *args):
        trace["launch"].append((x["project"], best["r"]["name"], t, got[0], tuple(c["i"] for c in got[3]), got[-1]))
        return launch(self, t, push, best, x, got, *args)

    def record_hold(self, x, t, idx, hosts, key, barriers, best):
        result = reserve(self, x, t, idx, hosts, key, barriers, best)
        trace["reservation"].append((t, key, tuple(self.prev_hold.get(key, ())), dict(hosts), dict(barriers)))
        return result

    def record_ps(y, t, release, *args, **kwargs):
        trace["ps"].append((y.get("project"), y.get("name"), y.get("t1"), t, release, tuple(y.get("_ps") or ())))
        return ps(y, t, release, *args, **kwargs)

    stack.enter_context(patch.object(runner, "_commit_launch", record_launch))
    stack.enter_context(patch.object(runner, "_pick_barrier", record_hold))
    stack.enter_context(patch.object(engine, "_ps_apply_t1", record_ps))


def signature(source, name, engine, limit):
    trace: dict = dict(launch=[], reservation=[], ps=[])
    result, marks, _ = run(source, name, engine, limit, trace)
    plan = result["plan"]
    jobs = [(plan_view.row_key(lane, j), j) for lane in plan["lanes"] for j in lane["jobs"]]
    trace.update(identity=sorted([k for k, _ in jobs], key=repr),
                 dependencies=(result["ends"], [(l.get("stuck"), l.get("stuck_dep")) for l in plan["lanes"]]),
                 eta_reasons=[lane.get("eta_reasons") for lane in plan["lanes"]],
                 partial=marks["partial"], publication=result)
    for k in ("host", "gpus", "t0", "t1", "partial_end"):
        trace[k] = [(key, j.get(k)) for key, j in jobs]
    return trace, marks


def swaps():
    def plan(hosts, cards, times=(1, 2)):
        jobs = [dict(name=str(i), host=h, gpus=[g], t0=t, t1=t + 1)
                for i, (h, g, t) in enumerate(zip(hosts, cards, times))]
        return dict(lanes=[dict(project="p", jobs=jobs)])
    a = plan("aa", (0, 1))
    b = plan("ab", (0, 0))
    c = plan("aa", (0, 0))
    stats: dict = dict(gpu=_plan_drift(a, plan("aa", (1, 0)), "a")["moved_gpu"],
                 host=_plan_drift(b, plan("ba", (0, 0)), "a")["moved_host"],
                 flips=_plan_drift(c, plan("aa", (0, 0), (2, 1)), "a")["order_flips"])
    if stats != dict(gpu=2, host=2, flips=1):
        raise AssertionError
    return stats


_METRICS = ("moved_host", "moved_gpu", "order_flips", "tail_churn", "max_dt0_s")
_CALLS = ("ready_calls", "ready_probes", "place_calls", "fit_calls")


def drift(a, b, host="a"):
    values = _plan_drift(a, b, host)
    return {k: values[k] for k in _METRICS}


def clock_key_changes(engine=fc):
    """跨采样边界漂移两秒，检查同伴时钟是否单独触发重算。"""
    state = synthetic(4)[0]
    room, now = state["shared_room"], state["t"]
    clock = room["run_clocks"]["0"]
    anchors = {}
    kwargs = {"now": now} if "now" in inspect.signature(engine.room_key).parameters else {}
    clock.update(overrun_at=now + 599)
    before = engine.room_key(room, anchors=anchors, **kwargs)
    clock.update(overrun_at=now + 601)
    return int(before != engine.room_key(room, anchors, {}, **kwargs))


def stability(engine=fc):
    """同一任务集合连续重算。只扰动释放秒数、份额平局、时钟和软截止。"""
    from tests.worker.test_backlog import T, view
    from tests.worker.test_joint_forecast import lane, task, policy, ledger

    def plan(lanes, rooms, before=None, **options):
        prev = engine._prev_place(before, T) if before else {}
        out, stuck = engine.backlog_sched(T, lanes, rooms, prev_place=prev, **options)
        if stuck or len(out) != 2:
            raise AssertionError
        return dict(t=T, lanes=[dict(project=j["project"], jobs=[j]) for j in out])

    jobs = [lane("q", "p", [task("a"), task("b")], par=2)]
    def release(delta, split):
        a, b = (10 + delta / 60, 40), (10, 40)
        return {"a": view(a), "b": view(b)} if split else {"a": view(a, b)}

    result = {}
    for split, key in enumerate(("gpu", "host")):
        old = plan(jobs, release(0, split))
        result[key] = drift(old, plan(jobs, release(1, split), old))
    # 同档跨池时，两本账都选中该行。解除第一台的短暂占用。
    pools = dict(pol=policy("A", admin_prio=False), pools={"B": ledger(policy("B", admin_prio=False))}, host_pool={"a": "A", "b": "B"})
    old = plan(jobs, {"a": view((1 / 60, 40)), "b": view((0, 40))}, **pools)
    result["pools"] = drift(old, plan(jobs, {h: view((0, 40)) for h in "ab"}, old, **pools))
    lanes = [lane(k, k, [task(k)]) for k in "pq"]
    rooms = {"a": view((0, 40))}
    old = plan(lanes, rooms, use={"p": .0051})
    result["order"] = drift(old, plan(lanes, rooms, old, use={"p": .0049}))
    result["budget"] = budget_jitter(engine)
    return result


def budget_jitter(engine=fc):
    """由真实事件时钟推进，指定软截止落在三个不同事件之后。"""
    states = synthetic(144)
    q = states[0]["todo"][0]
    q.update(jobs=[str(i) for i in range(144)], joint=None, deps={}, util=100,
             requirements={str(i): [1, 32] for i in range(144)}, admission={str(i): 1 for i in range(144)})
    for state in states:
        state.update(todo=[q] if state is states[0] else [],
                     shared_room=dict(cards=[[0, 40960, 40960, ""]], ng=1, nrun=0, jobs=[]))
    prev, prior, total = None, 0, Counter()
    for minutes in (75.7, 102, 86.9):
        source, _ = workload(states, prev=prev, engine=engine)
        out, marks, _ = run(source, "exact_des", engine, 0, stop=minutes * 60, prior=prior)
        if not marks["partial"] or not out["starts"]:
            raise AssertionError
        prior = marks["horizon_covered_s"]
        if prev:
            delta = drift(prev, out["plan"])
            delta["max_dt0_s"] = max(total.pop("max_dt0_s", 0), delta["max_dt0_s"])
            total.update(delta)
        prev = out["plan"]
    return dict(total)


def gains(before, after):
    result: dict = dict(speedup=round(before["equal_ms"] / after["equal_ms"], 4))
    result["reduction_pct"] = {k: round(100 * (1 - after[k] / before[k]), 2) if before[k] else None for k in _CALLS}
    result["soft_delta"] = {k: after["soft"][k] - before["soft"][k] for k in ("blocks", "horizon_covered_s", "advanced_s", "launched")}
    return result


def dual_bench(repeat):
    """复用双池压力夹具，单独测联合事件堆，不计采集与反馈。"""
    from tests.worker import test_forecast_wake as replay
    from tests.worker.test_forecast_res_index import sample
    data = replay.dual_input()
    names = ("exact_des", "indexed_des")
    report, traces, times, soft = {}, [], [[], []], [[], []]
    for name in names:
        trace: dict = dict(launch=[], ps=[], reservation=[])
        with ExitStack() as stack:
            instrument(fc, stack, trace)
            trace["result"], m = sample(data, "resource_index" in solvers.SOLVER_REGISTRY[name].capabilities)
        traces.append(trace)
        report[name] = {k: m.get(k, 0) for k in (*_CALLS, "launched", "ticks")}
    for i in range(repeat):
        for j in (i % 2, 1 - i % 2):
            times[j].append(sample(data, bool(j))[1]["ms"])
            (out, *_), m = sample(data, bool(j), soft=True)
            edge = m["horizon_covered_s"]
            soft[j].append((edge, sum(e["t0"] <= replay.NOW + edge for e in out), len(out), m.get("advanced_s", edge)))
    for j, name in enumerate(names):
        edge, blocks, raw, advanced = sorted(soft[j])[repeat // 2]
        report[name].update(equal_ms=round(median(times[j]), 3), soft=dict(blocks=blocks, horizon_covered_s=edge, launched=raw, advanced_s=advanced))
    report["gains"] = gains(*[report[n] for n in names])
    report["diff"] = {k: int(traces[0][k] != traces[1][k]) for k in traces[0]}
    return report


def measure(states, name, engine, limit, repeat, frozen=None):
    init = []
    for _ in range(repeat + 1):
        t = time.monotonic()
        source, counts = workload(states, engine=engine)
        init.append((time.monotonic() - t) * 1000)
    if frozen is not None:
        source = frozen
    trace, marks = signature(source, name, engine, limit)
    gc.collect()
    tracemalloc.start()
    try:
        run(source, name, engine, limit)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    soft_plan, soft, elapsed = run(source, name, engine, 0)
    if not soft["partial"]:
        trace["complete"] = soft_plan
    plan = trace["publication"]["plan"]
    size = payload_size(trace["publication"])
    stats: dict = dict(counts, **{k: marks[k] for k in ("input_jobs", "input_lanes", "dep_edges", "launched", "ticks")})
    stats.update({k: marks.get(k, 0) for k in _CALLS})
    stats.update(cold_ms=round(init[0], 3), hot_ms=round(median(init[1:]), 3),
                 peak_bytes=peak, serialized_bytes=size, ps=len(trace["ps"]), reservation=len(trace["reservation"]),
                 soft=dict(blocks=len(soft_plan["starts"]), launched=soft["launched"], horizon_covered_s=soft["horizon_covered_s"],
                           advanced_s=soft.get("advanced_s", soft["horizon_covered_s"]), elapsed_ms=round(elapsed, 3), partial=soft["partial"]))
    stats["jitter"] = {}
    for change in ("eta", "hist_share", "run_clocks", "external"):
        varied, _ = workload(states, change, plan, engine)
        updated, _, _ = run(varied, name, engine, limit)
        stats["jitter"][change] = drift(plan, updated["plan"], source.host)
        plan = updated["plan"]
    return stats, trace, source


def compare(args):
    states = synthetic(args.jobs)
    if args.snapshot:
        states = [json.loads(p.read_text()) for p in sorted(args.snapshot.rglob("status.json"))]
        states.sort(key=lambda s: -len(s["todo"]))
    if len(states) != 2 or min(args.repeat, args.limit, args.jobs) <= 0:
        raise ValueError
    report: dict = dict(swaps=swaps(), replay="可比回放" if args.snapshot else "合成", stability=stability(), clock_key_changes=clock_key_changes())
    if args.dual:
        report["dual"] = dual_bench(args.repeat)
    candidates = args.solvers.split(",")
    if not all(k in solvers.SOLVER_REGISTRY for k in candidates):
        raise ValueError
    reference = baseline(args.baseline_dir) if args.baseline_dir else fc
    report["reference"], expected, original = measure(states, "exact_des", reference, args.limit, args.repeat)
    if args.baseline_dir:
        report["before"] = stability(reference)
        report["before_clock_key_changes"] = clock_key_changes(reference)
    failed = any(any(d[k] for k in _METRICS[:-1]) or d["max_dt0_s"] > 1 for d in report["stability"].values())
    failed |= bool(report["clock_key_changes"])
    failed |= args.dual and any(report["dual"]["diff"].values())
    for name in candidates:
        stats, trace, source = measure(states, name, fc, args.limit, args.repeat, original if reference is fc else None)
        # 交替先后顺序，减小缓存预热和机器负载变化对中位数的影响。
        pair = [(original, "exact_des", reference), (source, name, fc)]
        times = [[], []]
        for i in range(args.repeat):
            for j in (i % 2, 1 - i % 2):
                times[j].append(run(*pair[j], limit=args.limit)[2])
        report["reference"]["equal_ms"], stats["equal_ms"] = [round(median(t), 3) for t in times]
        stats["gains"] = gains(report["reference"], stats)
        # 墙钟覆盖长短单列。双方都算完才比较完整发布。
        stats["diff"] = {k: int(trace[k] != expected[k]) for k in sorted(trace.keys() & expected.keys())}
        stats["diff"]["jitter"] = int(stats["jitter"] != report["reference"]["jitter"])
        failed |= any(stats["diff"].values())
        report[name] = stats
    return report, int(failed)


def payload_size(result):
    payload = {k: result[k] for k in ("plan", "plan_meta", "plan_peers", "plan_index")}
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode())


def eta(result):
    return {p: v["eta"] for p, v in result["plan"]["aggregate"]["projects"].items() if v["eta"] is not None}


def errors(actual, expected, now):
    import math
    values = sorted(100 * abs(actual[k] - expected[k]) / (expected[k] - now)
                    for k in actual.keys() & expected.keys() if expected[k] > now)
    if not values:
        return dict(comparable=0)
    return dict(comparable=len(values), avg=round(sum(values) / len(values), 3),
                p95=round(values[math.ceil(.95 * len(values)) - 1], 3), maximum=round(values[-1], 3))


def reference(source):
    # 离线参考取消软停止，并给多遍依赖反馈和上界估计留足时间。
    with patch.object(common, "FORECAST_BUDGET_S", 7200):
        result, elapsed = solve(source, "indexed_des", soft=-1)
    expected = Counter()
    complete, count = {}, Counter()
    for q in source.queues[1].values():
        expected[q["project"]] += len(q["jobs"])
    for (p, _), j in _future_jobs(result["plan"]):
        if j.get("t1") and j["t1"] <= result["plan_meta"]["horizon_end"]:
            complete[p] = max(complete.get(p, 0), j["t1"])
            count[p] += 1
    return {p: end for p, end in complete.items() if count[p] == expected[p]}, elapsed, sum(count.values())


def jitter(states, original, near):
    plan = original["plan"]
    expected = eta(original)
    out = {}
    for change, budget in (("eta2", 2), ("tail_eta", 2), ("hist_share", 2), ("budget_low", 1.99), ("budget_high", 2.01)):
        src, _ = workload(states, change, plan)
        result, _ = solve(src, near=near, soft=budget)
        current = result["plan"]
        actual = eta(result)
        delta = drift(plan, current, src.host)
        delta.update(eta_pct=errors(actual, expected, src.as_of).get("maximum"), missing=len(actual.keys() ^ expected.keys()))
        out[change] = delta
        plan = current
    return out


def _blocked_members(source, runner, placed, stuck):
    """完整推演仍可能阻塞。只计入明确报阻塞、且仍留在该窗口内的原行。"""
    if not stuck or runner.partial:
        return 0
    left = []
    for state in runner.st:
        q = state["L"]
        if q["key"] in stuck and not q.get("_priv"):
            for i in (*state["left"], *state["window"].pending):
                left.append((q["project"], q["jobs"][i]["name"]))
    members = Counter((q["project"], j["name"]) for q in source.queues[1].values() for j in q["jobs"])
    actual = Counter((y["project"], y["name"]) for y in placed)
    actual.update(left)
    return len(left) if actual == members else 0


def audit(source, near, expected, *, stage=False, engine=fc):
    """另跑带探针的一遍，核每批实际消耗及依赖解锁，不把探针开销算入计时。"""
    _Tail = engine.process._Tail
    deps = engine.frontier._DP
    consume = _Tail._consume
    members = []
    consumed = set()
    positions: dict = {}

    def record(self, c, count):
        state = c["s"]
        if "group" in c:
            # 段首可能已跨多波，实际位置以消耗前的剩余行数计算。
            start, _ = state["batch"][c["group"]][-1]
            lane = positions.setdefault((id(self), id(state["L"]["jobs"])), {})
            index = lane.setdefault(start, start)
            members.extend(range(index, index + count))
            lane[start] += count
        elif c["i"] == state["left"][0]:
            members.extend(state["left"][:count])
        else:
            members.append(c["i"])
        counts["members"] += int(count != len(members))
        q = state["L"]
        for i in members:
            key = id(self), q["key"], i
            counts["duplicate"] += int(key in consumed)
            consumed.add(key)
            row = q["jobs"][i]
            ready = deps.dep_end(pure.dep_keys(row, c["project"]), self.start, self.r.ends, self.r.dead)
            counts["dep"] += int(ready is None or ready > at[0])
        consume(self, c, count)

    emit = _Tail._emit
    counts = Counter()
    intervals = []
    at = [0.]

    def check(self, h, book, c, probe, t, n, share):
        r = self.r
        q, x = c["s"]["L"], c["r"]
        members.clear()
        at[0] = t
        placed: Optional[List[dict]] = emit(self, h, book, c, probe, t, n, share)
        if placed:
            for i in members:
                row = q["jobs"][i]
                counts["policy"] += int(h not in q["hosts"] or h in (row.get("miss_hosts") or ())
                                        or bool(pure.job_block(r.H[h].S["pol"], row, q["project"], q)))
            active = c["s"]["run"]
            counts["par"] += int(len(active) > (q.get("par") or 1))
            counts["per_host"] += int(bool(q.get("per_host")) and sum(y[3] == h for y in active) > q["per_host"])
            counts["horizon"] += int(t <= self.visible or t < self.start or placed[0]["t1"] > self.end)
            counts["width"] += int(len(placed) != probe["n"] or any(len(y["gpus"]) != x["ngpu"] for y in placed))
            for row in placed:
                intervals.append((t, h, row))
        return placed

    build = engine._BacklogRunner._build_result
    blocked = 0

    def result(runner):
        nonlocal blocked
        placed, stuck = build(runner)
        if runner.marks is not None:
            blocked = _blocked_members(source, runner, placed, stuck)
        return placed, stuck

    with patch.object(_Tail, "_emit", check), patch.object(_Tail, "_consume", record), \
            patch.object(engine._BacklogRunner, "_build_result", result):
        data, _ = step7(source, engine) if stage else solve(source, near=near, soft=-1)
    # 拼入和释放都可能改期。保留实际占位引用，核对所有最终区间，也检查改期后的视界。
    final = [(t, row["t1"], h, row["gpus"], "plan", row.get("excl")) for t, h, row in intervals]
    counts["horizon"] += sum(end > data["plan_meta"]["horizon_end"] for _, end, *_ in final)
    counts["exclusive"] = int(bool(plan_view.interval_conflict(final)))
    counts["near_conflict"] = int(bool(plan_view._conflict({source.host: data}, {})))
    summary = data["plan"].get("aggregate", dict(buckets=[], overflow=0))
    counts["accounting"] = int(blocked + sum(row[-1] for row in summary["buckets"]) + len(data["starts"]) + summary["overflow"]
                               != sum(len(q["jobs"]) for q in source.queues[1].values()))
    counts["repeat"] = int(data != expected)
    return dict(counts)


def layered(states, near, repeat, full):
    gc.collect()
    start = time.monotonic()
    source, counts = workload(states)
    build_ms = round((time.monotonic() - start) * 1000, 3)
    selected = 0 if near == 300 else near
    result, first_ms = solve(source, near=selected)
    summary = result["plan"]["aggregate"]
    times = [first_ms] + [solve(source, near=selected)[1] for _ in range(repeat - 1)]
    elapsed = median(times)
    base, base_ms = solve(source, "indexed_des", near)
    diff = sum(base[key] != result[key] for key in ("starts", "ends", "gang_eta", "plan_index", "plan_peers"))
    diff += int(base["plan"]["lanes"] != result["plan"]["lanes"])
    diff += int(base["plan_meta"]["exact_until"] != result["plan_meta"]["exact_until"])
    tracemalloc.start()
    try:
        solve(source, near=near, soft=-1)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    start = time.monotonic()
    size = payload_size(result)
    wire_ms = round((time.monotonic() - start) * 1000, 3)
    checks = audit(source, near, result)
    changes = jitter(states, result, near)
    from labmon.worker.forecast.keys import _input_counts
    _input_counts(source.queues, counts)
    durations = [round(v["eta"] - source.as_of, 2) if v["eta"] else None for v in summary["projects"].values()]
    report: dict = dict(
        counts, eta_s=durations, near_s=near, build_ms=build_ms, indexed_ms=base_ms, first_ms=first_ms, solve_ms=elapsed,
        cold_total_ms=round(build_ms + first_ms, 3),
        total_ms=round(build_ms + elapsed, 3), peak_bytes=peak, json_bytes=size, json_ms=wire_ms,
        summary_bytes=len(json.dumps(summary, separators=(",", ":"), ensure_ascii=False).encode()),
        diff=diff, near_jobs=len(result["starts"]), audit=checks, violations=sum(checks.values()),
        covered=len(eta(result)), projects=len(summary["projects"]), overflow=summary["overflow"], jitter=changes)
    if full:
        exact, ms, finished = reference(source)
        report.update(full_ms=ms, finished=finished, ape=errors(eta(result), exact, source.as_of))
    return report


def snapshot_states(root):
    """复用 worker 的终态归并，只保留回放所需的依赖，不把历史记录写进报告。"""
    from labmon.worker.deps import DepsMixin
    states = sorted((json.loads(p.read_text()) for p in root.rglob("status.json")), key=lambda s: -len(s["todo"]))
    now = max(st["t"] for st in states)
    parents = {tuple(d[:2]) for st in states for q in st["todo"] for group in (q.get("deps") or {}).values() for d in group}
    history = []
    for path in root.rglob("*.jsonl"):
        with path.open() as f:
            for line in f:
                if not line.strip():
                    continue
                row = json.loads(line)
                if (row.get("project"), row.get("name")) in parents and "rc" in row and 0 < (row.get("t1") or 0) <= now:
                    history.append(row)

    class Replay(DepsMixin):
        hist = history

        def hist_since(self, since):
            return None, None

    states[0]["_history"] = Replay().hist_last()
    return states


def scale_bench(args):
    if args.snapshot:
        start = time.monotonic()
        states = snapshot_states(args.snapshot)
        read_ms = round((time.monotonic() - start) * 1000, 3)
        return [dict(layered(states, 300, args.repeat, True), read_ms=read_ms)]
    states = scale_states(args.jobs)
    windows = (300, 900) if args.jobs >= 100000 else (300,)
    rows = [layered(states, n, args.repeat, n == 300 and (args.jobs <= 10000 or args.full)) for n in windows]
    if len(rows) > 1:
        totals = [{i: t for i, t in enumerate(row["eta_s"]) if t} for row in rows]
        rows[1]["window_delta_pct"] = errors(totals[0], totals[1], 0)
    return rows


def failed(row):
    return (row["violations"] or row["diff"] or row["json_bytes"] > 256 * 1024
            or any(v["missing"] or (v["eta_pct"] or 0) > 2 or any(v[k] for k in _METRICS[:-1])
                   for v in row["jitter"].values()))


def _profile7(source, engine):
    profiler = cProfile.Profile()
    start = time.perf_counter()
    data, marks = profiler.runcall(step7, source, engine)
    elapsed = time.perf_counter() - start
    stats = pstats.Stats(profiler)
    calls = Counter()
    hot = []
    for (path, line, name), (_, n, own, _, _) in stats.stats.items():
        calls[name] += n
        hot.append((round(own, 5), Path(path).name, line, name, n))
    names = ("_fit", "probe", "_place", "_plain_place", "_pick_barrier", "_reservation_times",
             "place", "_shared_cards", "_collect_cands", "_refresh_cands", "_rel_t1", "card_need",
             "card_util_full", "_cand_job", "fair_key", "forecast_identity", "usage", "_rank", "_orders",
             "gpu_accounting", "_run_clock", "job_block", "try_fit", "_tick_dispatch", "early",
             "<method 'get' of 'dict' objects>", "<method 'search' of 're.Pattern' objects>")
    return data, marks, dict(profile_s=elapsed, calls=stats.total_calls, hot=sorted(hot, reverse=True)[:10],
                             counts={k: calls[k] for k in names})


def _valid7(source, data, marks):
    return (data["plan_meta"]["exact_until"] - source.as_of >= WEEK and not marks.get("capped")
            and marks["solver"] == "hybrid_fluid" and not marks["fallback"])


def compare7(name, n, repeat, reference):
    states = scenario(name, n)
    engines = {"baseline": reference, "current": fc}
    sources = {k: workload(states, engine=e)[0] for k, e in engines.items()}
    timings: dict = {k: [] for k in engines}
    report, expected = {}, None
    for i in range(repeat + 1):
        for k in list(engines)[::1 if i % 2 else -1]:
            src = sources[k]
            start = time.perf_counter()
            data, marks = step7(src, engines[k])
            elapsed = time.perf_counter() - start
            if i:
                timings[k].append(elapsed)
            if expected is None:
                expected = data
            if data != expected or not _valid7(src, data, marks):
                raise ValueError("逐档发布或覆盖不一致")
    for k, engine in engines.items():
        src = sources[k]
        data, marks, profile = _profile7(src, engine)
        checks = audit(src, WEEK, data, stage=True, engine=engine)
        report[k] = dict(profile, seconds=median(timings[k]), checks=checks, violations=sum(checks.values()),
                         diff=int(data != expected), valid=_valid7(src, data, marks),
                         covered=data["plan_meta"]["exact_until"] - src.as_of, starts=len(data["starts"]),
                         overflow=data["plan"].get("aggregate", {}).get("overflow", 0),
                         **{key: marks.get(key) for key in ("solver", "fallback", "capped", "ticks", "fit_calls")})
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage7", choices=(*SCENARIOS, "all"), help="真实七天档，要求 --baseline-dir")
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--baseline-dir", type=Path)
    parser.add_argument("--solvers", default="indexed_des")
    parser.add_argument("--scale", action="store_true", help="分层差分，配合 --jobs 10000、100000 或 --snapshot")
    parser.add_argument("--full", action="store_true", help="十万条也跑完整精确参考")
    parser.add_argument("--dual", action="store_true", help="另测 1500 行双池联合堆")
    parser.add_argument("--jobs", type=int)
    parser.add_argument("--limit", type=int, default=96)
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    args.jobs = args.jobs or (3000 if args.stage7 else 10000 if args.scale else 128)
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            if args.stage7:
                old = baseline(args.baseline_dir)
                names = SCENARIOS if args.stage7 == "all" else (args.stage7,)
                report = {name: compare7(name, args.jobs, args.repeat, old) for name in names}
                rc = int(any(row["diff"] or row["violations"] or not row["valid"]
                             for pair in report.values() for row in pair.values()))
            elif args.scale:
                report = scale_bench(args)
                rc = int(any(failed(row) for row in report))
            else:
                report, rc = compare(args)
    except Exception:
        print("离线对照失败，请检查输入格式、基线目录和求解器名称。", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
