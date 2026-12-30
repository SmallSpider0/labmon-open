"""联合推演的整轮预算、事件边界与等价缓存。"""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from labmon import worker
from labmon.worker import forecast as fc, forecast_input, forecast_room, pure, sched
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.worker.helpers import UnitBase
from tests.worker.test_backlog import T, row, view
from tests.worker.test_joint_forecast import lane, ledger, policy
from tests.worker.test_sim_admit_parity import NOW, _card, _run_job, _snap


def curve(minutes):
    def duration(k, model=None):
        value = minutes * (1 + (k - 1) * .22) * (1.2 if model == "slow" else 1)
        return {"min": value, "cut": 1.3 * value, "c_ref": min(k, 3)}
    duration._has_model = True
    return duration


def machine(name, counts, cpus, limit):
    cards = [_card(i, total=45 * 1024) for i in range(len(counts))]
    runs = []
    for i, n in enumerate(counts):
        for j in range(n):
            seconds = 180 + 67 * len(runs) + 43 * i
            job = _run_job(f"live-{name}-{i}-{j}", [cards[i]["uuid"]], vram_mb=4096, t1=NOW + seconds,
                           project=f"sample-{j}", cpu=1, util=15)
            runs.append(dict(job, _ps_d0=seconds, _ps_cr=2, fair_charge=True, pool=name))
    base = _snap(cards, jobs=runs, cpu_cap=cpus, cpu_room=cpus, room=cpus * 8, limit=cpus * 8)
    return dict(base, pol={"max_job_min": limit}, epoch=0, caps=(None, None), reg=None, spare=[],
                model=name, room_full=[], pool_holds=[], t=NOW)


def backlog_input(n):
    """双机、八条共享车道和二十条在跑行，使用生产规格与房间构造器。"""
    a, b = machine("fast", [2, 4, 2, 8], 63, 480), machine("slow", [2, 2], 31, 120)
    peer = fc.shared_room(b, b["jobs"], NOW, model="slow", nrun=len(b["jobs"]))
    pol = policy("fast", max_job_min=480)
    extra = dict(host_pool={"a": "fast", "b": "slow"}, pools={"slow": ledger(policy("slow", max_job_min=120))})
    info = {r["key"]: dict(project=r["project"], kind="slot") for r in a["jobs"]}
    shared, lanes, speers, curves = {}, {}, {}, {}
    durations = [curve(m) for m in range(6, 46)]
    for i, par in enumerate((32, 18, 6, 5, 4, 3, 3, 3)):
        key, project = f"q{i}", f"sample-{i}"
        jobs = []
        for j in range(i, n, 8):
            minutes = 6 + j % len(durations)
            hints = row(f"item-{j}", minutes, vram=3 + j % 18, cpus=1 + j % 3,
                        deps=[f"item-{j-8}"] if j >= 8 and j % 3 == 0 else (), excl="gpu" if j % 13 == 0 else "none")
            hints.update(q={"joint": key}, admit_min=minutes, known_short=j % 5 != 0)
            jobs.append(pure.job_spec({"gpus": a["cards"]}, hints["name"], hints, dict(hints, util=25),
                                      minutes, durations[minutes - 6], c_ref=2))
        forecast_input._capture_curves(jobs, (None, "fast", "slow"), curves)
        q = lane(key, project, jobs, par=par)
        lanes[key] = dict(q, kind="queue", allowed=None, since=NOW, ext=[], ext_hosts=[])
        shared[key] = dict(fc=True, take=True, pk=key, pool=q["shared"])
        speers[key] = {"a": dict(take=True), "b": dict(take=True)}
        info[key] = dict(project=project, shared=q["shared"], joint=key, kind="queue")
    data = dict(host="a", hosts={"a": a, "b": b}, views={"b": peer}, as_of=NOW, sim_base=a, policy=pol,
                queues=([], lanes, shared, {}, info, {}, set(), set()), speers=speers, reqs=[], overrides=[],
                dependencies=dict(dead=set(), blocked={}, lanes=[], index={}, stale=set(), ends={}, running={}),
                fair_share=dict(use={}, cuse={}, runs=[], wait=set(), extra=extra), live_ram={}, prev_place={},
                events=dict(component=("a", ["a", "b"]), guest_gpus=[], shut=False, throttled=False),
                key={}, next_anchors={}, reuse="")
    return SimpleNamespace(**forecast_input._freeze(data, {}))


class ForecastCacheTest(SmallTest):
    def test_model_delta_preserves_identity_and_fallback(self):
        room = fc._RoomHost(view((0, 40)))
        cache, cases = {}, []
        def sparse(k, model):
            return {"min": 16, "cut": 20} if model == "slow" and k == 2 else None
        sparse._has_model = True
        for model in ("slow", "fast"):
            for cut, ref in ((10, 2), (80, 2), (80, {1: 2, 3: 4})):
                for i in range(8):
                    job = dict(row(f"r{i}", 10, durk=sparse, deps=[str(i)], cut=cut), allowed=[i], c_ref=ref)
                    room.model = model
                    cases.append((model, job, room.spec_for(job)))
        with patch.object(forecast_room, "_ps_cr_of", wraps=forecast_room._ps_cr_of) as cr:
            for model, job, expected in cases:
                room.model = model
                actual = room.spec_for(job, cache)
                self.assertEqual(actual, expected)
                self.assertIs(actual["allowed"], job["allowed"])
                if actual is not job and isinstance(actual.get("c_ref"), dict):
                    actual["c_ref"].clear()
            self.assertEqual(cr.call_count, 6)

    def test_peer_private_end_before_rounding(self):
        protocol = worker.plan_view
        index = [[dict(project="sample"), ["first", "next"]]]
        view = {"priv_key": protocol.digest(index)}
        rows = {(0, i): dict(t0=T, t1=T + 30 + i * .25, gpus=[i]) for i in range(2)}
        peer = protocol.pack_peer(view, rows, T + 30)
        lanes = protocol._private(dict(plan_index=index, shared_room=view), peer, 7)
        ends = pure.forecast_ends(dict(plan=dict(lanes=lanes)))
        self.assertEqual(ends, {("sample", "first"): T + 23, ("sample", "next"): None})

    def test_static_need_ignores_free_only(self):
        c, = fc._BacklogRunner(T, [], {"a": view((0, 40))}).H["a"].S["cards"]
        job = dict(row("item", 3, vram=50), src="历史")
        with patch.object(sched, "_card_avail_cap", wraps=sched._card_avail_cap) as calls:
            for i, (target, changes) in enumerate(((c, {}), (c, dict(total=38000)), (c, dict(hw_total=36000)),
                                                  (c, dict(keep=8000)), (c, dict(vram_cap=24000)),
                                                  (job, dict(vram_floor=35)), (job, dict(src="提示值")),
                                                  (job, dict(vram=38)))):
                target.update(changes)
                expected = sched.card_need(job, dict(c, _need_cache=None))
                for free in (0, 40000):
                    c["free"] = free
                    self.assertEqual(sched.card_need(job, c), expected)
                self.assertEqual(calls.call_count, 2 * (i + 1))

    def test_window_revision_canary_and_policy(self):
        jobs = [dict(row(n, 5), admit_min=5) for n in ("group_s1", "group_s2", "other", "wait")]
        jobs[-1]["deps"] = ["up"]
        runner = fc._BacklogRunner(T, [lane("x", "p", jobs, par=4)],
                                   {h: dict(view((0, 40)), max_job_min=10) for h in "ab"}, pol=policy("A"),
                                   host_pool={"a": "A", "b": "B"}, pools={"B": ledger(policy("B"))})
        s, = runner.st
        def window(cap=4):
            return runner._windows(s, 4, cap, T)
        initial = window()
        self.assertEqual(initial[0], [0, 2])
        self.assertIs(initial, window())
        s["run"].append(["p", "group_s3", T + 1, "a", False])
        self.assertEqual(window()[1][0], ["b"])
        s["run"][0][3] = "b"
        self.assertEqual(window()[1][0], ["a"])
        s["hosts"] = ["b"]
        self.assertEqual(window()[0], [2])
        s["run"][0][2] = T
        self.assertEqual(window(1)[0], [0])
        runner.deps.set_end(("p", "up"), T)
        runner.deps.advance(T)
        self.assertEqual(window()[0], [0, 2, 3])
        runner.H["b"].S["pol"]["max_job_min"] = 3
        self.assertEqual(window()[0], [])

    def test_failure_rechecks_barrier_hold_and_ps_revision(self):
        job = row("item", 5, vram=25)
        runner = fc._BacklogRunner(T, [lane("q", "p", [job], hosts=["a"], par=2)], {"a": view((6, 40))}, reasons={})
        best, = runner._collect_cands(T, self.fail)
        x = runner._cand_job(best["s"], best["r"], T)
        room = runner.H["a"]
        def attempt(barrier=None):
            reservations = {}
            self.assertIsNone(runner._try_fit(best, x, T, barrier, reservations, None, None))
            return reservations
        with patch.object(runner, "_fit", wraps=runner._fit) as fit:
            self.assertEqual(attempt(), {"a": None})
            self.assertEqual(attempt(), {"a": None})
            self.assertEqual(fit.call_count, 1)
            attempt({"a": (T + 10, "p", "q", None, 1)})
            self.assertEqual(fit.call_count, 2)
            room.reserved["other"] = {"cards": ["c0"], "until": T + 100}
            attempt()
            self.assertEqual(fit.call_count, 3)
            room.reserved.clear()
            runner._make_ps_updater("a", room, [].append)(room.own[0], T + 420, None)
            attempt()
            self.assertEqual(fit.call_count, 4)
            self.assertEqual(best["s"]["r_caps"], {"vram": 3})

    def test_reservation_invalidation_is_local(self):
        runner = fc._BacklogRunner(T, [], {h: view((1, 40)) for h in "ab"})
        x = dict(row("job", 10), key="q", project="p", allowed=None)
        runner._reservation_times(x, T, fc.spec_key(x), dict.fromkeys("ab"))
        other = runner.rmemo["b"]
        room = runner.H["a"]
        update = runner._make_ps_updater("a", room, [].append)
        for end in (T + 90, T + 120):
            update(room.own[0], end, None)
        self.assertNotIn("a", runner.rmemo)
        self.assertIs(runner.rmemo["b"], other)
        self.assertTrue(other)


class ForecastBudgetTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        self.now = self.hosts.freeze(NOW)
        self.cards(40000)
        self.pol = dict(self.m.POLICY, pool="pool", pool_hosts=[self.w.host], claim=[dict(pool="pool", projects=None)])
        self.q, = self.hosts.queues({"batch": [f"item-{i}|true # vram=30 est_min=10 excl=gpu" +
                                                (" after=item-1" if i == 2 else "") for i in range(6)]}, "sample")
        self.q["shared"] = "pool"
        Path(self.q["state"]).mkdir(parents=True, exist_ok=True)
        self.w.queue_durs([self.q])

    def publish(self, offset):
        self.w.forecast([self.q], [], {}, self.now + offset, self.pol)
        return self.w.forecast_diag

    def test_event_boundary_refresh_and_no_old_tail(self):
        w = self.w
        self.publish(0)
        previous = w.plan
        self.assertEqual(len(w.starts), 6)
        period = self.m.FORECAST_EVERY
        fc = self.m.forecast
        tick = fc._BacklogRunner._tick
        events = []
        def advance(runner, t, push):
            more = tick(runner, t, push)
            if runner.marks is not None:
                events.append(t)
                self.assertEqual(runner.horizon, 30 * 86400)
                if len(events) == 2:
                    clock.monotonic.return_value = 2.1
            return more
        with patch.object(fc, "_time") as clock, patch.object(fc._BacklogRunner, "_tick", advance):
            clock.monotonic.return_value = 0
            diag = self.publish(period)
        self.assertIsNot(previous, w.plan)
        self.assertEqual(w.plan["t"], self.now + period)
        self.assertEqual((diag["input_jobs"], diag["input_lanes"], diag["dep_edges"]), (6, 1, 1))
        self.assertEqual((diag["ticks"], diag["pass_started"], diag["pass_completed"]), (2, 1, 0))
        self.assertEqual((diag["jobs"], diag["launched"], len(w.starts)), (2, 2, 2))
        self.assertEqual(diag["horizon_covered_s"], events[-1] - events[0])
        self.assertTrue(diag["partial"] and not diag["aborted"])
        self.assertEqual(w.plan_meta["stale_reason"], "partial")
        self.assertFalse(w.plan_meta["complete"])
        self.assertNotIn("reuse", fc.status_plan(w))
        self.assertEqual(w.plan_meta["horizon_end"], w.plan["t"] + 30 * 86400)
        ln, = w.plan["lanes"]
        self.assertFalse(ln["stuck"] or ln["stuck_dep"])
        self.assertTrue(ln["jobs"][-1]["partial_end"])
        self.assertIsNone(w.ends["sample", "item-1"])
        self.assertIsNone(pure.forecast_ends(dict(plan=w.plan))["sample", "item-1"])
        self.assertEqual(self.publish(period + 1)["reason"], "hit")
        self.assertEqual(self.publish(2 * period)["reason"], "periodic")
        self.assertTrue(w.plan_meta["complete"])

    def test_feedback_uses_the_same_budget(self):
        fc = self.m.forecast
        build = fc._BacklogRunner._build_result
        def finish(runner):
            if runner.marks is not None:
                clock.monotonic.return_value += 2
            return build(runner)
        with patch.object(fc, "_time") as clock, patch.object(fc._BacklogRunner, "_build_result", finish):
            clock.monotonic.return_value = 10
            diag = self.publish(0)
        self.assertEqual((diag["passes"], diag["pass_completed"]), (1, 1))
        self.assertTrue(diag["partial"])
        self.assertEqual(diag["jobs"], 6)
        self.assertEqual(self.w.plan_meta["horizon_covered_s"], diag["horizon_covered_s"])

    def test_empty_private_prefix_drops_local_preplan(self):
        w = self.w
        req = self.req(project="local", name="item", ngpu=1, vram=30, est_min=10)
        w.ovr = [dict(kind="focus", target="sample")]
        with patch.object(self.m.common, "FORECAST_SOFT_BUDGET_S", 0):
            w.forecast([self.q], [req], {}, self.now, self.pol)
        self.assertTrue(w.forecast_diag["partial"])
        self.assertEqual([key for key, _ in self.m.forecast._future_jobs(w.plan)], [("sample", "item-0")])
        self.assertNotIn(("local", "item"), w.ends)
        self.assertFalse(any(ln["stuck"] for ln in w.plan["lanes"]))

    def test_hard_timeout_progress_and_backoff(self):
        w = self.w
        with patch.object(self.m.common, "FORECAST_SOFT_BUDGET_S", 0):
            self.publish(0)
        old = w.plan
        fc = self.m.forecast
        tick = fc._BacklogRunner._tick
        def expire(runner, t, push):
            more = tick(runner, t, push)
            if runner.marks is not None:
                clock.monotonic.return_value += 31
            return more
        with patch.object(fc, "_time") as clock, patch.object(fc._BacklogRunner, "_tick", expire):
            clock.monotonic.return_value = 0
            diag = self.publish(120)
            self.assertEqual((diag["abort_phase"], diag["input_jobs"], diag["jobs"]), ("backlog", 6, 1))
            self.assertTrue(diag["aborted"] and not diag["partial"])
            # 选主探测一次，主推演放行一次。
            self.assertEqual((diag["ticks"], diag["launched"], diag["fit_calls"]), (1, 1, 2))
            self.assertEqual(self.publish(152)["reason"], "backoff")
            self.assertEqual(fc.status_plan(w)["reuse"], "budget")
            clock.monotonic.return_value += 31
            self.assertEqual(self.publish(182)["timeouts"], 2)
            self.assertIs(old, w.plan)
            self.pol["max_job_min"] = 45
            self.assertEqual(self.publish(214)["timeouts"], 1)
            self.w.info["gpus"][0]["free"] += 4096
            self.assertEqual(self.publish(246)["timeouts"], 1)
        self.assertNotIn("sample", json.dumps(w.forecast_diag))


class ForecastPrefixTest(LargeTest):
    def test_full_result_with_and_without_caches(self):
        data = backlog_input(40)
        windows, spec, tick = fc._BacklogRunner._windows, fc._RoomHost.spec_for, fc._BacklogRunner._tick
        def scan(runner, s, *args):
            s.pop("window_stamp", None)
            return windows(runner, s, *args)
        def repeat(runner, t, push):
            runner.failures.clear()
            return tick(runner, t, push)
        def uncached(room, x, cache=None):
            return spec(room, x)
        def static(x, c):
            return original(x, dict(c, _need_cache=None))
        original = sched.card_need
        first, second = {}, {}
        with patch.object(worker.common, "FORECAST_SOFT_BUDGET_S", -1):
            actual = fc.solve_forecast(data, first)
            with patch.object(fc._BacklogRunner, "_tick", repeat):
                replay = fc.solve_forecast(data, second)
                with patch.object(fc._BacklogRunner, "_windows", scan), patch.object(fc._RoomHost, "spec_for", uncached), \
                        patch.object(sched, "card_need", static):
                    expected = fc.solve_forecast(data)
        self.assertEqual(actual, replay)
        self.assertEqual(actual, expected)
        self.assertEqual(len(actual["starts"]), 40)
        self.assertTrue(any(ln.get("eta_reasons") for ln in actual["plan"]["lanes"]))
        self.assertGreater(first["ready_calls"], 0)
        self.assertLess(first["fit_calls"], second["fit_calls"])
        self.assertEqual(first["passes"], first["pass_completed"])

    def test_large_backlog_stops_between_events(self):
        data = backlog_input(1200)
        tick, marks = fc._BacklogRunner._tick, {}
        def advance(runner, t, push):
            more = tick(runner, t, push)
            if runner.marks is not None and t >= NOW + 900:
                clock.monotonic.return_value = 2.01
            return more
        with patch.object(fc, "_time") as clock, patch.object(fc._BacklogRunner, "_tick", advance):
            clock.monotonic.return_value = 0
            result = fc.solve_forecast(data, marks)
        self.assertTrue(marks["partial"])
        self.assertEqual((marks["input_jobs"], marks["input_lanes"], marks["passes"]), (1200, 8, 1))
        self.assertGreater(marks["max_candidates"], 1)
        self.assertGreaterEqual(marks["horizon_covered_s"], 900)
        self.assertLess(marks["horizon_covered_s"], 1800)
        rows = list(fc._future_jobs(result["plan"]))
        self.assertEqual(len(rows), marks["launched"])
        self.assertEqual(len(rows), len(result["starts"]))
        self.assertEqual({job["host"] for _, job in rows}, {"a", "b"})
        self.assertFalse(any(ln["stuck"] or ln["stuck_dep"] for ln in result["plan"]["lanes"]))
        for key, job in rows:
            self.assertLessEqual(job["t0"], round(NOW + marks["horizon_covered_s"]))
            self.assertLessEqual(job["t0"], job["t1"])
            if job.get("partial_end"):
                self.assertIsNone(result["ends"][key])
