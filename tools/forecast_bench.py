"""离线对照已登记求解器。只输出计数，原始输入、计划、异常正文均不写出。

可用 --baseline-dir 指向可信旧版源码树。快照只读 status.json，缺失规格的行按
单卡、10 GiB、一个核估算。比较的是相同重建输入，不代表复现了全部现场参数。
"""
import argparse
import gc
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
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from labmon import worker  # noqa: E402
from labmon.worker import forecast as fc, pure  # noqa: E402
from labmon.worker.forecast.protocol import Budget, FrozenIR  # noqa: E402


def synthetic(n):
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


def _spec(name, lane, cards):
    deps = (lane.get("deps") or {}).get(name, ())
    ng, vram = (lane.get("requirements") or {}).get(name, (1, 10))[:2]
    minutes = (lane.get("admission") or {}).get(name) or 30
    hints = dict(ngpu=ng, vram=vram, src="提示值", ram=0, ram_src="提示值", cpus=1, util=lane.get("util"),
                 cpu_src="提示值", tag=None, admit_min=minutes, q=lane,
                 deps=["/".join(d[:2]) for d in deps if not d[2:3] or not d[2]],
                 deps_any=["/".join(d[:2]) for d in deps if d[2:3] and d[2]])
    return pure.job_spec({"gpus": cards}, name, hints, hints, minutes)


def _queues(states, local, counts):
    lanes, shared, speers = {}, {}, {}
    info = {r.get("lane") or r["key"]: dict(project=r["project"], kind="slot") for r in local["jobs"]}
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
            jobs = [_spec(n, q, local["cards"]) for n in names]
            spec = lists.get(path, {})
            hosts = [s["host"] for s in states] if q.get("joint") else [st["host"]]
            pool = q.get("shared") or st["share"]["pool"]
            lanes[k] = dict(key=k, joint=q.get("joint"), project=p, kind="queue", shared=pool,
                            jobs=jobs, run=[], hosts=hosts, par=spec.get("par") or 6,
                            per_host=spec.get("per_host"), allowed=None, since=local["t"], ext=[], ext_hosts=[])
            shared[k] = dict(fc=True, take=True, pk=k, pool=pool)
            speers[k] = {h: dict(take=True) for h in hosts}
            info[k] = dict(project=p, shared=pool, joint=q.get("joint"), kind="queue")
    return ([], lanes, shared, {}, info, {}, set(), set()), speers


def workload(states, change="", prev=None, engine=fc):
    st, peer = states
    now = max(s["t"] for s in states)
    a, b = st["host"], peer["host"]
    room = engine._RoomHost(st["shared_room"])
    local = dict(room.S, jobs=room.own[:room.nrun], epoch=0, caps=(room.card_cap, None), reg=None,
                 spare=[], model=room.model, room_full=[], pool_holds=[], t=now)
    view = deepcopy(peer["shared_room"])
    counts = Counter(running=len(local["jobs"]) + view["nrun"])
    queues, speers = _queues(states, local, counts)
    host_pool = {s["host"]: s["share"]["pool"] for s in states}

    def ledger(s):
        share = s["share"]
        pol = dict(worker.POLICY, pool=share["pool"], own=s["shared_room"].get("owners", {}))
        pol.update(pure.limit_view(s["shared_room"]))
        return dict(pol=pol, use=dict(share["local_use"]), cuse=share.get("local_cuse", {}),
                    peer_runs=[], peer_wait=[])

    book = ledger(st)
    if change == "eta":
        next(y for y in local["jobs"] if y.get("t1"))["t1"] += 1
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
    data = dict(host=a, hosts={a: local, b: dict(t=peer["t"])}, views={b: view}, as_of=now,
                sim_base=local, policy=book["pol"], queues=queues, speers=speers, reqs=[], overrides=[],
                dependencies=dict(dead=set(), blocked={}, lanes=[], index={}, stale=set(), ends={}, running={}),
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
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module.forecast


def run(source, name, engine=fc, limit=48, trace=None, *, stop=None, prior=0):
    """固定工作量只替换软截止判断，仍由原推进器在完整事件边界停下。"""
    marks = dict(passes=0, prev_horizon=prior)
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
            out = fc.solvers.solve_selected(FrozenIR(source), Budget(start, soft_s=2, marks=marks), name)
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
    trace = dict(launch=[], reservation=[], ps=[])
    result, marks, _ = run(source, name, engine, limit, trace)
    plan = result["plan"]
    jobs = [(worker.plan_view.row_key(lane, j), j) for lane in plan["lanes"] for j in lane["jobs"]]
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
    stats = dict(gpu=fc._plan_drift(a, plan("aa", (1, 0)), "a")["moved_gpu"],
                 host=fc._plan_drift(b, plan("ba", (0, 0)), "a")["moved_host"],
                 flips=fc._plan_drift(c, plan("aa", (0, 0), (2, 1)), "a")["order_flips"])
    if stats != dict(gpu=2, host=2, flips=1):
        raise AssertionError
    return stats


_METRICS = ("moved_host", "moved_gpu", "order_flips", "tail_churn", "max_dt0_s")
_CALLS = ("ready_calls", "ready_probes", "place_calls", "fit_calls")


def drift(a, b, host="a"):
    values = fc._plan_drift(a, b, host)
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
    result = dict(speedup=round(before["equal_ms"] / after["equal_ms"], 4))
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
        trace = dict(launch=[], ps=[], reservation=[])
        with ExitStack() as stack:
            instrument(fc, stack, trace)
            trace["result"], m = sample(data, fc.solvers.SOLVER_REGISTRY[name].indexed)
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
    payload = {k: trace["publication"][k] for k in ("plan", "plan_meta", "plan_peers", "plan_index")}
    size = len(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    stats = dict(counts, **{k: marks[k] for k in ("input_jobs", "input_lanes", "dep_edges", "launched", "ticks")})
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
    report = dict(swaps=swaps(), replay="可比回放" if args.snapshot else "合成", stability=stability(), clock_key_changes=clock_key_changes())
    if args.dual:
        report["dual"] = dual_bench(args.repeat)
    candidates = args.solvers.split(",")
    if not all(k in fc.solvers.SOLVER_REGISTRY for k in candidates):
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
                times[j].append(run(*pair[j], args.limit)[2])
        report["reference"]["equal_ms"], stats["equal_ms"] = [round(median(t), 3) for t in times]
        stats["gains"] = gains(report["reference"], stats)
        # 墙钟覆盖长短单列。双方都算完才比较完整发布。
        stats["diff"] = {k: int(trace[k] != expected[k]) for k in sorted(trace.keys() & expected.keys())}
        stats["diff"]["jitter"] = int(stats["jitter"] != report["reference"]["jitter"])
        failed |= any(stats["diff"].values())
        report[name] = stats
    return report, int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--baseline-dir", type=Path)
    parser.add_argument("--solvers", default="indexed_des")
    parser.add_argument("--dual", action="store_true", help="另测 1500 行双池联合堆")
    parser.add_argument("--jobs", type=int, default=128)
    parser.add_argument("--limit", type=int, default=96)
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    try:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            report, rc = compare(args)
    except Exception:
        print("离线对照失败，请检查输入格式、基线目录和求解器名称。", file=sys.stderr)
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return rc


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main())
