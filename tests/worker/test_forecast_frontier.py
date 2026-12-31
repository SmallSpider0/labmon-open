"""推演前沿与原精确路径的离线差分。"""
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from labmon.worker import deps, forecast as fc, queue
from labmon.worker.forecast import engine as forecast_engine, frontier as frontier, input as forecast_input
from tests.sizes import MediumTest, SmallTest
from tests.worker.helpers import UnitBase
from tests.worker.test_backlog import T, row, view
from tests.worker.test_forecast_budget import backlog_input
from tests.worker.test_forecast_hybrid import trial_source
from tests.worker.test_joint_forecast import lane, ledger, policy, task
from tests.worker.test_sim_admit_parity import _card, _snap
from tools import forecast_bench as bench


def limited(limit=10, **kw):
    return dict(view((0, 40)), max_job_min=limit, **kw)


def sweep(name, minutes=5, **kw):
    return dict(task(name), admit_min=minutes, **kw)


def dual():
    return dict(pol=policy("A"), host_pool={"a": "A", "b": "B"}, pools={"B": ledger(policy("B"))})


def replay(enabled, lanes, views, **kw):
    reasons, blocked, events, live = {}, {}, [], {}
    with patch.object(frontier, "FORECAST_FRONTIER", enabled):
        frozen = forecast_input._freeze_lanes((lanes, {}), {}, {}, {})[0][0]
        runner = fc._BacklogRunner(T, frozen, views, reasons=reasons, on_dep=blocked, live_out=live, **kw)
        tick = runner._tick

        def record(t, push):
            events.append(t)
            return tick(t, push)

        runner._tick = record
        out, stuck = runner.run()
        accounts = {p: (b.sim_uacc.sig(), b.sim_cacc.sig() if b.sim_cacc else None, b.active_sim)
                    for p, b in runner.books.items()}
        return out, stuck, runner.ends, reasons, blocked, events, live, accounts, runner.prev_hold


class FrontierTest(SmallTest):
    def test_remove_only_from_eligible_pools(self):
        states = bench.scenario("plain", 12)
        for q in states[0]["todo"]:
            q["per_host"] = 1
        source = bench.workload(states)[0]
        data, marks = bench.step7(source)
        self.assertEqual(len(data["starts"]), 12)
        self.assertTrue(bench._valid7(source, data, marks))
        self.assertEqual(sum(bench.audit(source, bench.WEEK, data, stage=True).values()), 0)

    def test_cached_candidate_rejoins_resumed_host(self):
        jobs = [sweep("a"), sweep("b"), sweep("c")]
        q = dict(lane("x", "p", jobs, par=3), hosts=["a", "b"])
        with patch.object(frontier, "FORECAST_FRONTIER", True):
            lanes = forecast_input._freeze_lanes(([q], {}), {}, {}, {})[0][0]
            r = fc._BacklogRunner(T, lanes, {"a": view((0, 40)), "b": view((0, 40))}, **dual())
            s, = r.st
            r.resume = [(s, {"a": T, "b": T + 20})]
            r._prepare(T, [].append)
            first = r._collect_cands(T, [].append)
            self.assertFalse(r._partition(first)[r.by_host["b"]])
            r._prepare(T + 20, [].append)
            second = r._collect_cands(T + 20, [].append)
            self.assertIs(first[0], second[0])
            self.assertIs(r._partition(second)[r.by_host["b"]][0], first[0])
            self.assertEqual(second[0]["since"], T)

    def test_usage_isolated_until_same_tick_launch(self):
        from labmon.worker import sched
        from labmon.worker.forecast.pool.peer import _PoolLedger

        book = _PoolLedger(T, policy("A"), {}, {}, [], [])
        book.add_sim({}, "p", 1, T, T + 90)
        with patch.object(sched, "usage", wraps=sched.usage) as usage:
            first = book._compute_share(T, [])[0]
            expected = first.copy()
            first.clear()
            self.assertEqual(book._compute_share(T, [])[0], expected)
            self.assertEqual(usage.call_count, 1)
            book.add_sim({}, "p", 1, T, T + 90)
            self.assertGreater(book._compute_share(T, [])[0]["p"], expected["p"])
            self.assertEqual(usage.call_count, 2)

    def test_intern_matches_static_spec(self):
        table = frontier.SpecInterner(fc.spec_key)
        a = sweep("a", c_ref={1: 2, 2: 3})
        b = dict(a, name="b", deps=["a"], durk=lambda k: None, c_ref={2: 3, 1: 2})
        self.assertEqual([table.intern(x) for x in (a, b, dict(a, vram_floor=8), a)], [0, 0, 1, 0])
        self.assertEqual(table.intern(dict(a, admit_min=6)), 2)
        self.assertEqual(table.intern(dict(a, known_short=True)), 3)

    def test_busy_suffix_and_other_family(self):
        for other in (False, True):
            jobs = [sweep("batch_s%d" % i) for i in range(1100)]
            if other:
                jobs.append(sweep("other"))
            q = dict(lane("x", "p", jobs, par=4), run=[("p", "batch_s2000", T + 20)])
            results = []
            for enabled in (False, True):
                with patch.object(frontier, "FORECAST_FRONTIER", enabled):
                    lanes = forecast_input._freeze_lanes(([q], {}), {}, {}, {})[0][0]
                    runner = fc._BacklogRunner(T, lanes, {"a": limited()})
                    s, = runner.st
                    results.append(runner._windows(s, 4, 3, T))
                    if enabled:
                        pages = s["window"].frontier.pager.pages
                        self.assertEqual(pages, 5 if other else 1)
                    self.assertEqual(runner._windows(s, 4, 4, T + 20)[0], [0, 1100] if other else [0])
            self.assertEqual(*results)
            self.assertEqual(results[1][0], [1100] if other else [])

    def test_complete_summary_and_snapshot_isolation(self):
        jobs = [sweep("job%d" % i, 50, known_short=bool(i % 2)) for i in range(900)]
        with patch.object(frontier, "FORECAST_FRONTIER", True):
            lanes = forecast_input._freeze_lanes(([lane("q", "p", jobs, par=2)], {}), {}, {}, {})[0][0]
            frozen = lanes[0]["jobs"]
            self.assertEqual(len(frozen.representatives), 2)
            jobs[-1].update(name="new", admit_min=5)
            jobs[0]["deps"].append("up")
            self.assertEqual((frozen[-1]["name"], frozen[-1]["admit_min"], frozen[0]["deps"]), ("job899", 50, []))
            runner = fc._BacklogRunner(T, lanes, {"a": limited(), "b": limited(60)}, **dual())
            s, = runner.st
            self.assertEqual(runner._windows(s, 2, 2, T), ([0, 1], {0: ["b"], 1: ["b"]}))
            self.assertEqual(s["window"].frontier.pager.pages, 2)

    def test_local_window_pages_and_reuse(self):
        jobs = [sweep("x%d" % i, 90) for i in range(1000)] + [sweep("legal")]
        q = dict(lane("x", "p", jobs, par=2), kind="queue", allowed=None)
        for enabled in (False, True):
            with patch.object(frontier, "FORECAST_FRONTIER", enabled):
                runner = fc._SimRunner(T, _snap([_card()]), [q], set(), pol=policy("A", max_job_min=10))
                self.assertEqual([x["name"] for x in runner._collect_reqs(self.fail)], ["legal"])
                with patch.object(queue, "pick_window_indices", wraps=queue.pick_window_indices) as pick:
                    self.assertEqual([x["name"] for x in runner._collect_reqs(self.fail)], ["legal"])
                    self.assertEqual(pick.call_count, 0 if enabled else 1)

    def test_unchanged_windows_and_retimed_run(self):
        q = dict(lane("x", "p", [sweep("x_s1"), sweep("y")], par=4), run=[("p", "x_s2", T + 10)])
        for room in (limited(), view((0, 40))):
            with patch.object(frontier, "FORECAST_FRONTIER", True), patch.object(
                    queue, "pick_window_indices", wraps=queue.pick_window_indices) as pick:
                runner = fc._BacklogRunner(T, [q], {"a": room})
                s, = runner.st
                first = runner._windows(s, 4, 3, T)
                self.assertEqual(pick.call_count, 1)
                pick.reset_mock()
                s["run"][0][2] = T + 30
                for offset in range(1, 30):
                    self.assertEqual(runner._windows(s, 4, 3, T + offset), first)
                self.assertEqual(pick.call_count, 0)
                self.assertEqual(runner._windows(s, 4, 4, T + 30)[0], [0, 1])
                self.assertEqual(pick.call_count, 1)

    def test_static_prefix_invalidated_by_unlock(self):
        jobs = [sweep("first", deps=["up"])] + [sweep(str(i), 15) for i in range(800)] + [sweep("last")]
        with patch.object(frontier, "FORECAST_FRONTIER", True):
            runner = fc._BacklogRunner(T, [lane("x", "p", jobs, par=2)], {"a": limited()}, dead_deps=set())
            s, = runner.st
            self.assertEqual(runner._windows(s, 2, 2, T)[0], [801])
            runner.deps.set_end(("p", "up"), T + 1)
            runner.deps.advance(T + 1)
            self.assertEqual(runner._windows(s, 2, 2, T + 1)[0], [0, 801])

    def test_barriers_semantics_and_order(self):
        parents = ["up/u%d" % i for i in range(100)]
        children = [sweep(str(i), deps=parents if i % 2 else parents[::-1]) for i in range(200)]
        children.insert(10, sweep("ready"))
        children += [sweep("any", deps_any=parents), sweep("mixed", deps=parents, deps_any=[parents[-1]])]
        ends = {("up", "u%d" % i): T + 1 for i in range(100)}
        for enabled in (False, True):
            with patch.object(frontier, "FORECAST_FRONTIER", enabled):
                d = forecast_engine._DepWindows([lane("x", "p", children, par=3)], T, ends.copy(), (), set())
                w = d.lanes["x"]
                if enabled:
                    self.assertEqual(len(d.downstream["up", "u0"]), 3)
                    self.assertIs(w.pending[0], w.pending[1])
                    self.assertIsNot(w.pending[0], w.pending[201])
                    self.assertEqual(w.dk[0][0][1], "u99")
                d.set_end(("up", "u0"), T + 3)
                d.advance(T + 1)
                self.assertEqual(w.ready, [10])
                d.advance(T + 3)
                self.assertEqual(w.ready, list(range(len(children))))
                self.assertFalse(w.pending)
                self.assertEqual(d.ready_at(w, 0, T), T + 3)

    def test_unknown_failed_timeout_and_sync(self):
        jobs = [sweep("hard", deps=["up"]), sweep("any", deps_any=["up"]), sweep("both", deps=["up"], deps_any=["up"])]
        for ends, dead, expected in (({}, (), []), ({("p", "up"): None}, (), []), ({}, {("p", "up")}, [1]),
                                     ({("p", "up"): deps.TimeoutEnd(T + 3)}, (), [1]), ({("p", "up"): T + 99}, (), [])):
            for enabled in (False, True):
                with patch.object(frontier, "FORECAST_FRONTIER", enabled):
                    d = forecast_engine._DepWindows([lane("q", "p", jobs, par=3)], T, ends.copy(), dead, set())
                    d.advance(T + 5)
                    self.assertEqual(d.lanes["q"].ready, expected)
                    if not ends and not dead:
                        self.assertEqual(d.sync_waits({("p", "up")}), {("p", n) for n in ("up", "hard", "any", "both")})


class FrontierReplayTest(MediumTest):
    def test_banned_prefix_across_page(self):
        families = ["train"] * 256 + ["eval"] * 164
        results = []
        for enabled in (False, True):
            with patch.object(frontier, "FORECAST_FRONTIER", enabled):
                src = trial_source(families, trial_bans={"p": ["train"]})
                q, = src.queues[1].values()
                self.assertEqual(isinstance(q["jobs"], frontier.LazyLaneView), enabled)
                data, _ = bench.solve(src, "indexed_des", soft=-1)
                results.append((data["starts"], data["ends"]))
        expected = [f"eval_seed{i}" for i in range(256, 420)]
        self.assertEqual(set(results[0][0]), {(queue.run_key(q, name), name) for name in expected})
        self.assertEqual(set(results[0][1]), {("p", name) for name in expected})
        self.assertEqual(*results)

    def compare(self, lanes, views, **kw):
        old = replay(False, lanes, views, **kw)
        new = replay(True, lanes, views, **kw)
        self.assertEqual(old, new)
        return new

    def test_thousand_rejected_then_five_hundred_legal(self):
        jobs = [sweep("skip%d" % i, 90) for i in range(1000)]
        jobs.extend(sweep("ok%d" % i, known_short=True) for i in range(500))
        for two in (False, True):
            views = {"a": limited()}
            if two:
                views["b"] = limited(30)
            result = self.compare([lane("x", "p", jobs, par=4)], views, **(dual() if two else {}))
            self.assertCountEqual([r["name"] for r in result[0]], ["ok%d" % i for i in range(500)])

    def test_serial_head_cross_pool_timeout_and_fair_ties(self):
        a = lane("a", "p", [sweep("slow", 20, timeout_min=1)], hosts=["a"])
        b = lane("b", "q", [sweep("hard", deps=["p/slow"]), sweep("behind")], hosts=["b"])
        c = lane("c", "q", [sweep("released", deps_any=["p/slow"]), sweep("ready")], hosts=["b"], par=2)
        d = lane("d", "p", [sweep("other"), sweep("large", 20)], par=2)
        views = {"a": limited(job_limit_exempt_projects=["p"]), "b": limited()}
        data = dual()
        data["pools"]["B"] = ledger(policy("B"), {"p": 1.003, "q": 1.007})
        for delta in (.004, .006):
            out, stuck, ends, reasons, *_ = self.compare([d, c, b, a], views, use={"p": 1 + delta, "q": 1}, **data)
            by_name = {r["name"]: r for r in out}
            self.assertEqual(set(by_name), {"slow", "other", "ready", "large", "released"})
            self.assertIn("b", stuck)
            self.assertEqual(reasons["d"][0]["sub"], "card_cap")
            self.assertEqual(by_name["large"]["host"], "a")
            self.assertIsInstance(ends["p", "slow"], deps.TimeoutEnd)
            self.assertGreaterEqual(by_name["released"]["t0"], ends["p", "slow"])

    def test_active_minimum_and_identity(self):
        lanes = [lane(k, k, [sweep(k)], hosts=["a"]) for k in "qp"]
        for delta, expected in ((.004, ["p", "q"]), (.006, ["q", "p"])):
            out = self.compare(lanes, {"a": limited()}, pol=policy("A"), use={"p": 1 + delta, "q": 1})[0]
            self.assertEqual([x["name"] for x in out], expected)

    def test_borrowed_policy_and_serial_block(self):
        room = limited(60, claim=[dict(pool="source", max_job_min=10, job_limit_exempt_projects=[])])
        jobs = [sweep("long", 40), sweep("short")]
        for par, expected in ((1, []), (2, ["short"])):
            q = dict(lane("q", "p", jobs, par=par), shared="source", joint=None)
            out, stuck, *_ = self.compare([q], {"a": room})
            self.assertEqual([x["name"] for x in out], expected)
            self.assertIn("q", stuck)

    def test_ps_reschedules_parent_before_cross_pool_release(self):
        v = dict(view((0, 40)), job_util={"0": 60}, ps_d0={"0": 500}, nrun=0,
                 reclaim={"0": [[T + 500, "vram", 0, 120]]})
        v["jobs"] = [[T + 120, T + 620, "own", [0], [4096], 1, 0, 1, None, None, 0, 0]]
        a = lane("x", "p", [dict(row("shared", 640 / 60), util=60)], hosts=["a"])
        b = lane("y", "q", [task("wait", deps=["p/shared"]), task("any", deps_any=["p/shared"])], hosts=["b"], par=2)
        out, _, ends, _, _, events, *_ = self.compare([a, b], {"a": v, "b": view((0, 40))}, **dual())
        self.assertIn(T + 744, events)
        self.assertEqual(ends["p", "shared"], T + 720)
        self.assertEqual(out[1]["t0"], T + 720)

    def test_partial_publication(self):
        data, tick = backlog_input(120), fc._BacklogRunner._tick
        results = []

        def advance(runner, t, push):
            more = tick(runner, t, push)
            if runner.marks is not None and t > data.as_of:
                clock.monotonic.return_value = 2.01
            return more

        for enabled in (False, True):
            marks = {}
            with patch.object(frontier, "FORECAST_FRONTIER", enabled), patch.object(fc, "_time") as clock, \
                    patch.object(fc._BacklogRunner, "_tick", advance):
                clock.monotonic.return_value = 0
                result = fc.solve_forecast(data, marks)
            self.assertTrue(marks["partial"])
            pending = [key for key, j in fc._future_jobs(result["plan"]) if j.get("partial_end")]
            self.assertTrue(pending)
            self.assertTrue(all(result["ends"][key] is None for key in pending))
            results.append((result, marks["ticks"], marks["launched"], marks["horizon_covered_s"]))
        self.assertEqual(*results)


class FrozenFrontierTest(UnitBase, MediumTest):
    def sample(self, count):
        now = self.hosts.freeze(T)
        self.cards(40000)
        rows = ["# labmon: par=8"] + [f"sample_s{i}|true # vram=20 est_min=5 excl=gpu" +
                                      (" after=sample_s0" if i == 2 else "") for i in range(count)]
        q, = self.hosts.queues({"batch": rows}, "p")
        q["shared"] = "pool"
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        self.w.queue_durs([q])
        pol = dict(self.m.POLICY, pool="pool", pool_hosts=[self.w.host], claim=[dict(pool="pool", projects=None)])
        return lambda: self.m.forecast.build_forecast_input(self.w, [q], [], {}, now, pol)

    def test_real_capture_and_solve(self):
        m, results, capture = self.m, [], self.sample(270)
        for enabled in (False, True):
            with patch.object(m.forecast.frontier, "FORECAST_FRONTIER", enabled), patch.object(m.forecast, "_time") as clock:
                clock.monotonic.return_value = 0
                data = capture()
                self.assertIsInstance(data, m.forecast.ForecastInput)
                q, = data.queues[1].values()
                self.assertEqual(isinstance(q["jobs"], m.forecast.frontier.LazyLaneView), enabled)
                self.assertEqual(q["jobs"][-1]["name"], "sample_s269")
                self.assertEqual(q["jobs"][2]["deps"], ["sample_s0"])
                with self.assertRaises(TypeError):
                    q["jobs"][-1]["deps"].append("changed")
                self.assertEqual(m.forecast._forecast_plan_key(data), (data.key, data.next_anchors))
                result = m.forecast.solve_forecast(data)
                self.assertEqual(len(result["starts"]), 270)
                results.append(result)
        self.assertEqual(*results)

    def scaled(self, count):
        """用真实清单投影出的行扩成 20 种交错规格，计时从冻结开始。"""
        data = self.sample(1)()
        q, = data.queues[1].values()
        job, = q["jobs"]
        jobs = [dict(job, name=f"batch_s{i}", admit_min=1 + i % 20, known_short=True) for i in range(count)]
        q = dict(q, jobs=jobs, par=8, hosts=["a"])
        lanes = ([], {q["key"]: q}, *data.queues[2:])
        m = self.m

        def expand(snapshot, key):
            return m.forecast.input._freeze_lanes(lanes, data.sim_base, data.views, {})

        def initialize():
            frozen = replace(data, expand=expand)
            runner = m.forecast._BacklogRunner(T, list(frozen.queues[1].values()), {"a": limited(30)})
            state, = runner.st
            indices, _ = runner._windows(state, 8, 8, T)
            return frozen, runner, indices

        return initialize

    def test_initialization_scale(self):
        with patch.object(self.m.forecast.frontier, "FORECAST_FRONTIER", True):
            for n in (10000, 100000):
                frozen, runner, indices = self.scaled(n)()
                state, = runner.st
                jobs = state["L"]["jobs"]
                self.assertEqual((len(jobs), len(state["left"]), len(state["dk"])), (n, n, n))
                self.assertEqual(len(jobs.representatives), 20)
                self.assertEqual(len(frozen.next_anchors["pending"]), 20)
                self.assertEqual(indices, list(range(8)))
                self.assertEqual(state["window"].frontier.pager.pages, 1)
                self.assertEqual(state["sk"][0], state["sk"][n - 20])
                self.assertEqual(len(state["sk"].table.ids), 1)
                with patch.object(self.m.queue, "pick_window_indices", wraps=self.m.queue.pick_window_indices) as pick:
                    for i in range(100):
                        self.assertEqual(runner._windows(state, 8, 8, T + i)[0], indices)
                    self.assertEqual(pick.call_count, 0)
