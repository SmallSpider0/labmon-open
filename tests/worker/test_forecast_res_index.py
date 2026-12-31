"""冻结双池输入，对照逐事件资源路径与增量索引。"""
from contextlib import contextmanager
from copy import deepcopy
from unittest.mock import patch

from labmon.worker import common, forecast as fc
from labmon.worker.forecast import frontier as forecast_frontier, input as forecast_input, rate as forecast_rate
from labmon.worker.forecast import res_index as ri, windows, wake as forecast_wake
from labmon.worker.forecast.pool import peer
from tests.sizes import MediumTest, SmallTest
from tests.worker import test_forecast_wake as replay
from tests.worker.test_backlog import T, row, view
from tests.worker.test_forecast_budget import NOW, backlog_input
from tests.worker.test_forecast_frontier import dual, sweep
from tests.worker.test_joint_forecast import lane, task
from tests.worker.test_sim_admit_parity import _card, _run_job, _snap


@contextmanager
def indexed(on):
    token = ri.enabled.set(on)
    try:
        yield
    finally:
        ri.enabled.reset(token)


def sample(data, enabled, window=None, soft=False):
    with indexed(enabled), patch.object(common, "FORECAST_SOFT_BUDGET_S", 2.0):
        return replay.sample(data, True, window, soft)


def trace(lists, rooms, enabled, options, now=T):
    events, marks = [], replay.counters()
    with indexed(enabled):
        apply = peer._ps_apply_t1

        def update(y, end, tail, *args, **kw):
            events.append(("改期", y["name"], end, tail, tuple(y.get("_ps") or ())))
            apply(y, end, tail, *args, **kw)

        with patch.object(peer, "_ps_apply_t1", update):
            r = fc._BacklogRunner(now, lists, rooms, marks=marks, reasons={}, on_dep={}, live_out={}, **options)
            elect, times = r._pick_barrier, r._reservation_times

            def record(x, t, sk, hosts, key, barriers, best):
                elect(x, t, sk, hosts, key, barriers, best)
                events.append(("预约", t, key, deepcopy(hosts), dict(barriers), r.prev_hold.get(key)))

            def lookup(x, t, sk, hosts):
                got = times(x, t, sk, hosts)
                events.append(("释放", t, x["key"], dict(got)))
                return got

            with patch.object(r, "_pick_barrier", record), patch.object(r, "_reservation_times", lookup):
                result = replay.result(r, r.run())
    return result, events


class ResourceTest(SmallTest):
    def setUp(self):
        self.addCleanup(ri.enabled.reset, ri.enabled.set(True))

    def test_masks_and_card_versions(self):
        room = view((2, 40), (3, 40), *[(0, 40)] * 68)
        room["cards"][2][3] = "o"
        room["jobs"][0][8] = "gpu"
        runner = fc._BacklogRunner(T, [], {"a": room})
        v = runner.H["a"]
        idx = v.index
        assert idx is not None
        v.reserved["other"] = dict(cards=["c3"], until=T + 180)
        idx.prepare(v, T)
        self.assertEqual(idx.physical_mask, (1 << 70) - 1)
        self.assertEqual((idx.blocked_mask, idx.reserved_mask, idx.exclusive_mask), (4, 8, 1))
        self.assertEqual((idx.idle_mask, idx.idle_count), ((1 << 70) - 16, 66))
        self.assertEqual((idx.free_vram["c0"], idx.max_free_vram), (0, 40960))
        self.assertEqual(idx.release("c1"), T + 180)
        old = idx.releases["c1"]
        runner._make_ps_updater("a", v, [].append)(v.own[0], T + 240, None)
        idx.prepare(v, T)
        self.assertEqual((idx.release("c0"), idx.release("c1")), (T + 240, T + 180))
        self.assertIs(idx.releases["c1"], old)
        self.assertGreater(idx.card_version["c0"], idx.card_version["c1"])

    def test_snapshot_cut_and_reclaim(self):
        room = view((5, 40), (0, 40), cap=8, cpu=8)
        room["jobs"][0][6] = 7
        room["jobs"].append([T + 90, T + 360, "future", [1], [4000], 0, 0, 1, None, None, 0, 0])
        room["reclaim"] = {"0": [[T + 30, "cpu", 1], [T + 60, "vram", 0]]}
        v = fc._RoomHost(room)
        with patch.object(v, "_jobs_at", wraps=v._jobs_at) as build:
            self.assertEqual(len(v.at(T, T + 90)["jobs"]), 1)
            v.at(T, T + 10)["jobs"].clear()
            self.assertEqual(len(v.at(T, T + 80)["jobs"]), 1)
            self.assertEqual(build.call_count, 1)
            self.assertEqual(len(v.at(T, T + 91)["jobs"]), 2)
        for t, cpu, mb in ((60, 1, 0), (59, 1, 40960), (30, 1, 40960), (29, 7, 40960)):
            y = v.at(T + t)["jobs"][0]
            self.assertEqual((y["cpu"], y["vram"]["c0"]), (cpu, mb))

    def test_readonly_resources_skip_boundary_and_retime(self):
        from labmon.worker import sched

        room = view((5, 40), (0, 40))
        room["jobs"].append([T + 90, T + 360, "future", [1], [4000], 0, 0, 1, None, None, 0, 0])
        room["reclaim"] = {"0": [[T + 60, "vram", 0]]}
        v = fc._RoomHost(room)
        idx = v.index
        assert idx is not None
        v.own[0].update(util=20, _uf_init=True, tag="p")
        jobs = idx.snapshot(v, T, T + 90, (), True)
        self.assertIs(idx.snapshot(v, T, T + 10, (), True), jobs)
        self.assertEqual(jobs.tag_counts["p"], 1)
        self.assertEqual(sched.card_util_load(jobs, "c0"), 20)
        self.assertTrue(sched.card_util_full(jobs, "c0", init_n=1))
        self.assertFalse(sched.card_util_full(jobs, "c0", init_n=2))
        snap = dict(v.S, jobs=jobs)
        free = sched.card_free(snap)
        free.clear()
        self.assertEqual(sched.card_free(snap), sched.card_free(dict(snap, jobs=list(jobs))))
        self.assertEqual(len(idx.snapshot(v, T, T + 91, (), True)), 2)
        self.assertFalse(idx.snapshot(v, T, T + 90, (0,), True))
        later = idx.snapshot(v, T + 60, T + 90, (), True)
        self.assertFalse(sched.card_util_full(later, "c0", init_n=1))
        v.own[0]["t1"] = T
        idx.retime(v.own[0])
        self.assertFalse(idx.snapshot(v, T, T + 90, (), True))

    def test_snapshot_reuses_only_same_release_interval(self):
        room = view((5, 40))
        room["reclaim"] = {"0": [[T + 15, "vram", 0]]}
        v = fc._RoomHost(room)
        v.index.timeline(v)
        before = v.at(T, readonly=True)["jobs"]
        self.assertIs(before, v.at(T + 14, readonly=True)["jobs"])
        freed = v.at(T + 15, readonly=True)["jobs"]
        self.assertIsNot(freed, before)
        self.assertEqual(freed[0]["vram"]["c0"], 0)
        self.assertFalse(v.at(T + 300, readonly=True)["jobs"])

    def test_clock_reuses_only_same_card_members(self):
        from labmon.worker.forecast import rate
        from labmon.worker import pure

        jobs = [dict(name=str(i), util=60, gpus=["c"], ngpu=1) for i in range(2)]
        snap = dict(cards=[{"uuid": "c", "total": 40960}])
        with patch.object(pure, "gpu_accounting", wraps=pure.gpu_accounting) as account:
            first = rate._clock_rates(jobs, snap)
            self.assertEqual(set(first.values()), {.5})
            self.assertIs(rate._clock_rates(jobs[:], snap), first)
            jobs[0]["vrel"] = True
            self.assertIsNone(rate._clock_rates(jobs, snap))
            jobs[0] = dict(name="next", util=60, gpus=["c"], ngpu=1)
            second = rate._clock_rates(jobs, snap)
            self.assertEqual(set(second), set(map(id, jobs)))
        self.assertEqual(account.call_count, 2)

    def test_competition_interval_preserves_decay_and_order(self):
        from labmon.worker import sched

        rows = [("p", .3, T, T + 8), ("q", 1., T + 1, None), ("p", .2, T, None)] * 17
        actual, expected = [sched.DecayAcc(120, T) for _ in range(2)]
        actual.interval(rows, T, T + 10)
        for p, n, a, b in rows:
            expected.add(p, n, a, min(b or T + 10, T + 10), T + 10)
        self.assertEqual(actual.value(T + 50), expected.value(T + 50))
        self.assertEqual(actual.sig(), expected.sig())
        self.assertEqual(actual.cnt, expected.cnt)

    def test_rates_only_matches_allocation(self):
        from labmon.worker import pure

        jobs = [_run_job("both", ["a", "b"]), _run_job("left", ["a"]), _run_job("right", ["b"]),
                _run_job("empty", ["b"], use=dict(vram=0)), _run_job("alone", ["a"], excl="gpu"),
                _run_job("cpu", []), _run_job("off", ["a"], use=dict(vram_by={"a": 0}))]
        for external in (True, False):
            cards = [dict(uuid="a", total=40960), dict(uuid="b", total=40960, unacct_busy=external)]
            for compensate in (True, False):
                for full in (set(), {"a"}, {"a", "b"}):
                    args = dict(full=full, compensate=compensate)
                    expected = pure.gpu_accounting(jobs, cards, **args)[1]
                    self.assertEqual(pure.gpu_accounting(jobs, cards, rates_only=True, **args), ({}, expected))

    def test_multicard_one_integral(self):
        jobs = [_run_job("pair", ["a", "b"], util=70), _run_job("left", ["a"], util=80),
                _run_job("right", ["b"], util=60), _run_job("unrelated", ["c"], util=60)]
        forecast_rate._ps_init_job(jobs[0], T, 600, 1.0)
        indexed, changes = deepcopy(jobs), []
        for u in ("a", "b"):
            forecast_rate._ps_recalc(jobs, T + 60, {u}, on_update=lambda *args: changes.append(args[1:]))
        idx = ri.CardRuns()
        with patch.object(forecast_rate, "_ps_factor", wraps=forecast_rate._ps_factor) as factor:
            forecast_rate._ps_recalc(indexed, T + 60, {"a", "b"}, index=idx,
                                     on_update=lambda *args: changes.append(args[1:]))
        self.assertEqual(factor.call_count, 1)
        self.assertEqual(changes, [(T + 816, None)] * 2)
        self.assertEqual(indexed[0]["_ps"], jobs[0]["_ps"])
        self.assertEqual([j["name"] for j in idx.affected({"a", "b"})], ["pair", "left", "right"])

    def test_existing_barrier_still_records_next_reservation(self):
        runner = fc._BacklogRunner(T, [], {"a": view((5, 40))})
        x = dict(task("head"), key="q", project="p", lane="q", allowed=None)
        best = dict(s={"host_pref": True}, since=T, name="head")
        key = ("q", 0)
        runner.prev_hold[key] = ["a"]
        barriers = {"a": (T + 60, "p", "first", None, 1)}
        spec = fc.spec_key(x)
        runner._pick_barrier(x, T, spec, {"a": None}, key, barriers, best)
        self.assertEqual(barriers["a"][2], "first")
        with patch.object(runner.H["a"], "reservation", wraps=runner.H["a"].reservation) as probe:
            self.assertEqual(runner._reservation_times(x, T + 10, spec, {"a": None}), {"a": (0, 290.)})
            probe.assert_not_called()

    def test_retimed_reservation_reuses_only_verified_slot(self):
        stats = []
        for enabled in (False, True):
            marks = replay.counters()
            with indexed(enabled):
                runner = fc._BacklogRunner(T, [], {"a": view((5, 40), (10, 40))}, marks=marks)
                v = runner.H["a"]
                x = dict(task("head"), key="q", project="p", allowed=None)
                update = runner._make_ps_updater("a", v, [].append)
                for end in (300, 420, 800):
                    update(v.own[0], T + end, None)
                    got = runner._reservation_times(x, T, fc.spec_key(x), {"a": None})
                    self.assertEqual(got, {"a": (0, min(end, 600))})
                v.reserved["other"] = dict(cards=["*"], until=T + 100)
                update(v.own[0], T + 900, None)
                self.assertFalse(runner._reservation_times(x, T, fc.spec_key(x), {"a": None}))
                stats.append(marks)
        self.assertGreater(stats[1]["ready_hits"], 0)
        for k in ("ready_calls", "ready_probes"):
            self.assertLess(stats[1][k], stats[0][k])

    def test_wake_and_retime_one_batch(self):
        stats = replay.counters()
        q = lane("x", "p", [task("head")], hosts=["a"])
        r = fc._BacklogRunner(T, [q], {"a": view((2, 40), (3, 40))}, marks=stats)
        best, = r._collect_cands(T, self.fail)
        v = r.H["a"]
        x = r._cand_job(best["s"], best["r"], T)

        def attempt(at):
            holds = {}
            self.assertIsNone(r._try_fit(best, x, at, {}, holds, None, None))
            return holds["a"]

        hold = attempt(T)
        self.assertEqual(hold, {"cards": ["c0"], "until": T + 120})
        update = r._make_ps_updater("a", v, [].append)
        versions = v.versions
        assert versions is not None
        with patch.object(versions, "change", wraps=versions.change) as change:
            update(v.own[1], T + 190, None)
            update(v.own[1], T + 200, None)
            change.assert_called_once_with(forecast_wake.RESERVE)
        self.assertEqual(attempt(T + 1), hold)
        self.assertEqual(stats["fit_calls"], 1)
        r._make_ps_updater("a", v, [].append)(v.own[0], T + 100, None)
        self.assertEqual(attempt(T + 2)["until"], T + 100)
        self.assertEqual(stats["fit_calls"], 2)

    def test_cycle_rows_preserve_serial_edges_and_dead_sources(self):
        parallel = lane("a", "p", [task("a", deps=["q/b"]), task("u"), task("z", deps=["up"])], par=3)
        other = lane("b", "q", [task("first", deps_any=["p/a"]), task("b")])
        for par in (1, 2):
            frozen = forecast_input._freeze_lanes(([parallel, dict(other, par=par)], {}), {}, {}, {})[0][0]
            for dead in (set(), {("p", "up")}):
                cases = []
                for enabled in (False, True):
                    with indexed(enabled):
                        cases.append(windows._sim_dead_deps(frozen, {}, dead, None))
                self.assertEqual(*cases)
                self.assertEqual(("p", "a") in cases[0], par == 1)
                self.assertEqual(("p", "z") in cases[0], bool(dead))

    def test_unknown_and_waiter_are_not_optimistic(self):
        for end in (None, 4):
            room = view((end, 40))
            x = dict(task("head"), key="q", project="p", allowed=None)
            values = []
            for on in (False, True):
                with indexed(on):
                    v = fc._RoomHost(room)
                    values.append(v.ready_at(x, T, T + 300))
                    v.waiters["p", "head"] = (0,)
                    self.assertIsNone(v.ready_at(x, T, T + 300))
            self.assertEqual(values, [(1, 1) if end is None else (0, 240)] * 2)


class ResourceReplayTest(MediumTest):
    def compare(self, lists, rooms, **options):
        frozen = forecast_input._freeze_lanes((lists, {}), {}, {}, {})[0][0]
        old, new = [trace(frozen, rooms, on, options) for on in (False, True)]
        self.assertEqual(old, new)
        return new

    def test_protected_backfill_and_release(self):
        room = view((10, 40))
        room["jobs"][0][4] = [4096]
        room.update(job_util={"0": 70}, ps_d0={"0": 600})
        head = dict(lane("x", "p", [task("head")]), since=T - 2000)
        for util, expected in ((20, T), (80, T + 1200)):
            tail = lane("y", "q", [dict(row("tail", 1), util=util)])
            (out, *_), events = self.compare([head, tail], {"a": room})
            self.assertEqual({j["name"]: j["t0"] for j in out}, {"head": T + 600, "tail": expected})
            self.assertIn(("释放", T, out[0]["key"] if util == 80 else out[1]["key"], {"a": (0, 600)}), events)
            self.assertTrue(any(ev[0] == "预约" and ev[4]["a"][0] == T + 600 for ev in events))

    def test_dual_pair_and_whole_host(self):
        q = lane("x", "p", [row("pair", 1, ngpu=2), task("whole", excl="host"), task("gpu")], hosts=["a"])
        rooms = {"a": view((2, 40), (0, 40), (0, 40), (0, 40)), "b": view((0, 40))}
        for front in (False, True):
            for wake in (False, True):
                with patch.object(forecast_frontier, "FORECAST_FRONTIER", front), patch.object(forecast_wake, "FORECAST_WAKE_INDEX", wake):
                    (out, *_), _ = self.compare([q], rooms, **dual())
                self.assertEqual([j["name"] for j in out], ["pair", "whole", "gpu"])
                self.assertEqual((out[0]["gpus"], out[1]["t0"], out[2]["t0"]), ([2, 3], T + 120, T + 720))

    def test_gang_and_same_tick_ps(self):
        rows = [dict(row("g%d" % i, 2, vram=12), gang="g", gn=2) for i in range(2)]
        qs = [dict(lane(str(i), "p", [j]), kind="queue", allowed=None) for i, j in enumerate(rows)]
        plans = []
        for on in (False, True):
            gangs = {("p", "g"): dict(at=T, local={(str(i), j["name"]): T for i, j in enumerate(rows)})}
            with indexed(on):
                plans.append(fc.simulate(T, _snap([_card(), _card(1)]), qs, set(), gangs=gangs))
        self.assertEqual(*plans)
        self.assertEqual([e["t0"] for e in plans[0][0]], [T, T])
        jobs = [lane(str(i), "p", [dict(row(str(i), d, vram=4), util=60)]) for i, d in enumerate([10, 2, 2])]
        (out, *_), events = self.compare(jobs, {"a": view((0, 40))})
        self.assertEqual([j["t0"] for j in out], [T] * 3)
        self.assertGreaterEqual(len({e[2] for e in events if e[:2] == ("改期", "0")}), 3)
        self.assertEqual(out[0]["t1"], T + 696)

    def test_cross_pool_canary_and_dependencies(self):
        q = lane("x", "p", [sweep("trial_s1"), sweep("trial_s2"), sweep("timed", timeout_min=1)], hosts=["a"], par=3)
        b = lane("y", "q", [task("wait", deps=["p/trial_s1"]), task("any", deps_any=["p/timed"]),
                            task("hard", deps=["p/timed"])], hosts=["b"], par=3)
        (out, stuck, ends, *_), _ = self.compare([q, b], {"a": dict(view((0, 40), (0, 40)), max_job_min=10), "b": view((0, 40))}, **dual())
        by = {j["name"]: j for j in out}
        self.assertIn("y", stuck)
        self.assertNotIn("hard", by)
        self.assertGreaterEqual(by["any"]["t0"], ends["p", "timed"])
        for name in ("wait", "trial_s2"):
            self.assertGreaterEqual(by[name]["t0"], by["trial_s1"]["t1"])

    def test_yield_external_and_reclaims(self):
        cpu = dict(lane("c", "p", [row("cpu", 60, ngpu=0, vram=0, cpus=12)]), since=T - 100)
        gpu = lane("g", "q", [row("gpu", 30, cpus=8)])
        room = view((0, 40), cap=16, cpu=16)
        (out, *_), _ = self.compare([cpu, gpu], {"a": room})
        self.assertEqual([(j["name"], j["t0"]) for j in out], [("gpu", T), ("cpu", T + 1800)])
        room.update(renew_resume=T + 30, cut=[T, False], ext_reg=[T + 60, [[0, 40960, 40960, 1]], 0, 0, 0])
        room["cards"][0][2:] = [0, "uet"]
        (out, *_), _ = self.compare([gpu], {"a": room})
        self.assertEqual(out[0]["t0"], T + 60)
        room = view((30, 40), cap=8, cpu=8, mem=[100, 8, 128])
        room["jobs"][0][5:7] = [64, 7]
        room["reclaim"] = {"0": [[T + 180, "cpu", 2], [T + 300, "vram", 0], [T + 600, "ram", 16]]}
        for vram, ram, at in ((0, 1, 180), (30, 1, 300), (30, 60, 600)):
            job = dict(row("shared", 5, ngpu=int(bool(vram)), vram=vram, cpus=4), ram=ram)
            (out, *_), _ = self.compare([lane("q", "p", [job])], {"a": room})
            self.assertEqual(out[0]["t0"], T + at)

    def test_partial_and_eta_reasons(self):
        data, tick, results = backlog_input(120), fc._BacklogRunner._tick, []

        def advance(r, t, push):
            more = tick(r, t, push)
            if r.marks is not None and t >= NOW + 900:
                clock.monotonic.return_value = 2.01
            return more

        for enabled in (False, True):
            marks = {}
            with indexed(enabled), patch.object(fc, "_time") as clock, \
                    patch.object(fc._BacklogRunner, "_tick", advance), patch.object(common, "FORECAST_SOFT_BUDGET_S", 2):
                clock.monotonic.return_value = 0
                plan = fc.solve_forecast(data, marks)
            self.assertTrue(marks["partial"])
            pending = [k for k, j in fc._future_jobs(plan["plan"]) if j.get("partial_end")]
            self.assertTrue(pending)
            self.assertTrue(all(plan["ends"][k] is None for k in pending))
            self.assertTrue(any(q.get("eta_reasons") for q in plan["plan"]["lanes"]))
            results.append((plan, marks["horizon_covered_s"], marks["launched"], marks["ticks"]))
        self.assertEqual(*results)

    def test_dual_window(self):
        data = replay.dual_input()
        (old, before), (new, after) = [sample(data, on, 300) for on in (False, True)]
        self.assertEqual(old, new)
        for key in ("ticks", "launched", "horizon_covered_s"):
            self.assertEqual(before[key], after[key])
        for key in ("ready_calls", "ready_probes", "fit_calls", "place_calls"):
            self.assertLess(after[key], before[key])

    def test_random_traces(self):
        import random
        rng = random.Random(73)
        for seed in range(130):
            rooms = {h: view(*[(rng.randrange(4), 40) for _ in range(2)], cpu=12, cap=12) for h in "ab"}
            queues = []
            for p in "pqr":
                jobs = []
                for i in range(5):
                    deps = [str(i - 1)] if i and rng.random() < .3 else []
                    job = row(str(i), rng.choice([1, 3, 7]), ngpu=rng.choice([1, 1, 2]),
                              vram=rng.choice([8, 18, 35]), cpus=rng.randint(1, 8),
                              excl=rng.choice([None, "none", "gpu", "host"]), deps=deps)
                    jobs.append(dict(job, util=rng.choice([30, 65, 95])))
                queues.append(dict(lane(p, p, jobs, par=3), since=T - rng.choice([0, 1800])))
            with self.subTest(seed=seed):
                self.compare(queues, rooms, **dual())


class StabilityTest(SmallTest):
    def test_two_cards_hosts_pools_fair_order_and_budget(self):
        from tools.forecast_bench import stability
        stats = stability()
        for case in ("gpu", "host", "pools", "order", "budget"):
            with self.subTest(case=case):
                self.assertEqual(stats[case], dict(moved_host=0, moved_gpu=0, order_flips=0, tail_churn=0,
                                                   max_dt0_s=int(case in ("gpu", "host", "pools"))))

    def test_previous_host_must_pass_current_limits(self):
        queue = dict(lane("q", "p", [task("x", admit_min=10)]), joint=None)
        for limit, target in ((10, "b"), (9, "a")):
            rooms = {"a": view((0, 40)), "b": dict(view((0, 40)), max_job_min=limit)}
            prev = {("p", "x"): ("b", (0,), T)}
            out, stuck = fc.backlog_sched(T, [queue], rooms, prev_place=prev)
            self.assertFalse(stuck)
            self.assertEqual([(j["host"], j["t0"]) for j in out], [(target, T)])

    def test_horizon_up_down_and_hard_stop(self):
        pool = fc.pool
        for raw, old, expected in [(75.7, 0, 60), (102, 60, 60), (86.9, 60, 60), (105, 60, 90),
                                   (102, 0, 90), (61, 50, 50), (78, 90, 60)]:
            marks = dict(horizon_covered_s=raw * 60, prev_horizon=old * 60)
            self.assertTrue(pool._stop_prefix(marks, 0, (raw + 1) * 60))
            self.assertEqual(marks["horizon_covered_s"], expected * 60)
        marks = dict(horizon_covered_s=87 * 60, prev_horizon=90 * 60)
        with patch.object(pool, "_soft_expired", side_effect=[False, True]):
            self.assertFalse(pool._stop_prefix(marks, 0, 88 * 60))
            self.assertTrue(pool._stop_prefix(marks, 0, 88 * 60))
        self.assertEqual(marks["horizon_covered_s"], 60 * 60)
        self.assertFalse(forecast_input._same_events({"todo": ("new",)}, {"todo": ()}))
        self.assertTrue(forecast_input._same_events({"hist_share": 1}, {"hist_share": 2}))

    def test_run_clocks_drift_and_hard_changes(self):
        room = view((15, 40), (0, 40))
        clock = dict(overrun_at=T + 599, natural_t1=T + 900, pool_max_job_min=10, equiv_run_s=1)
        room["run_clocks"] = {"0": clock}
        anchors = {}
        before = fc.room_key(room, anchors=anchors, now=T)

        def key(**changes):
            updated = dict(room, run_clocks={"0": dict(clock, **changes)})
            return fc.room_key(updated, anchors, {}, now=T + 1)

        self.assertEqual(before, key(overrun_at=T + 601, natural_t1=T + 901, equiv_run_s=2))
        for change in (dict(overrun_at=T + 629), dict(overrun_at=T + 569), dict(natural_t1=None),
                       dict(pool_max_job_min=9), dict(idle=True)):
            self.assertNotEqual(fc.keys._room_events(before), fc.keys._room_events(key(**change)))
        self.assertNotEqual(before, fc.room_key(room, anchors, {}, now=T + 580))
        self.assertEqual(fc._RoomHost(room).own[0]["overrun_at"], T + 599)
        for changed in (view((0, 40), (15, 40)), view((0, 40), (0, 40)), view((15, 40), (10, 40))):
            self.assertNotEqual(before, fc.room_key(dict(changed, run_clocks={"0": clock}), anchors, {}, now=T))

    def test_peer_anchor_requires_matching_index_and_prefix(self):
        room = dict(view((0, 40), (0, 40)), nrun=0, priv_key="same",
                    priv=fc._pack_priv([lane("q", "p", [task("x")], hosts=["b"])]))
        views = {"b": room}
        for key, card in (("same", 1), ("changed", 0)):
            prev, result = {}, {}
            fc.base._peer_places(prev, views, {"b": dict(key=key, rows=[[0, 0, T, T + 600, [1]]])})
            fc.backlog_sched(T, [], views, priv_host="a", prev_place=prev, peer_out=result)
            self.assertEqual(result["b"][0, 0]["gpus"], [card])
            result["b"][0, 1] = dict(t0=T + 1)
            self.assertEqual(list(fc.result._prefix(result["b"], T)), [(0, 0)])
