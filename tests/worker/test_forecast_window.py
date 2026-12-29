"""并行窗口从真放行到单机、共享池和压缩私有行的离线回归。"""
import time
from unittest.mock import patch

from tests.scenario import World
from tests.sizes import MediumTest


class ForecastWindowTest(MediumTest):
    def setUp(self):
        super().setUp()
        self.world = World(self)
        self.now = self.world.now
        self.host = self.world.host("t").shared().cpu(128).gpus(1)
        self.m = self.host.m
        self.snap = self.host.worker.snapshot({})
        self.view = self.m.shared_room(self.m.sim_snapshot(self.snap, None), [], self.now)

    def job(self, name, dep=None, minutes=1, **kw):
        hints = self.m.hints("true # gpus=0" + (" after=" + dep if dep else ""))
        est = dict(vram=0, src="", ram=0, ram_src="", cpus=1, cpu_src="")
        return dict(self.host.worker.job_spec(name, hints, est, minutes), **kw)

    def lane(self, jobs, key="q", par=2):
        return dict(key=key, kind="queue", project="pa", par=par, allowed=None, hosts=["t"], since=self.now, jobs=jobs)

    def chain(self, prefix, n):
        return [self.job(prefix + str(i), prefix + str(i - 1) if i > 1 else None) for i in range(1, n + 1)]

    def solve(self, pool, lanes, **kw):
        if pool:
            return self.m.backlog_sched(self.now, lanes, {"t": self.view}, **kw)
        return self.m.simulate(self.now, self.snap, lanes, set(), **kw)

    def test_two_chains(self):
        jobs = self.chain("A", 20) + self.chain("B", 20)
        rows = ["# labmon: par=2"] + [
            j["name"] + "|true # gpus=0 est_min=1" + (" after=" + j["deps"][0] if j["deps"] else "") for j in jobs]
        self.world.queue("pa", "chains", rows, on=self.host)
        launched = self.world.tick(self.host)
        self.assertCountEqual(launched, ["A1", "B1"])
        for pool in (False, True):
            with self.subTest(pool=pool):
                out, stuck = self.solve(pool, [self.lane(jobs)])
                self.assertFalse(stuck)
                self.assertCountEqual([e["name"] for e in out if e["t0"] == self.now], launched)
                self.assertEqual({e["name"]: e["t0"] - self.now for e in out},
                                 {p + str(i + 1): 60 * i for p in "AB" for i in range(20)})
                self.assertEqual(max(e["t1"] for e in out), self.now + 1200)

    def test_scale(self):
        lanes = [self.lane(self.chain(f"a{i}_", 250) + self.chain(f"b{i}_", 250), key=f"q{i}") for i in range(16)]
        dep_end = self.m.deps.dep_end

        def counted(keys, *args, **kw):
            nonlocal edges
            edges += len(keys)
            return dep_end(keys, *args, **kw)

        for pool in (False, True):
            with self.subTest(pool=pool):
                edges = 0
                start = time.perf_counter()
                with patch.object(self.m.deps, "dep_end", counted):
                    out, stuck = self.solve(pool, lanes)
                self.assertLess(time.perf_counter() - start, self.perf_limit(6))
                self.assertFalse(stuck)
                self.assertEqual(len(out), 8000)
                self.assertLessEqual(edges, 2 * len(out))
                self.assertEqual(max(e["t1"] for e in out), self.now + 250 * 60)

    def test_all_waiting_and_running_without_eta(self):
        jobs = [self.job("first", "live"), self.job("missing", "absent"), self.job("any", deps_any=["pb/unknown"])]
        lane = self.lane(jobs)
        # 同伴的统计寿命可以释放并发额度，不能替代真实 ETA 解锁下游。
        claimed = dict(lane, run=[("pa", "live", self.now + 10, 1, True)])
        for pool in (False, True):
            out, stuck = self.solve(pool, [claimed if pool else lane], ends={("pa", "live"): None})
            self.assertFalse(out)
            self.assertIn("live", stuck["q"])

    def test_sync_only_and_mixed_blockers(self):
        sync = {("pa", "up")}
        dead = {("pa", "failed")}
        for pool in (False, True):
            for par in (1, 2):
                for job, alert in ((self.job("down", "up"), False),
                                   (self.job("down", deps_any=["up", "failed"]), False),
                                   (self.job("down", deps=["up", "failed"]), True),
                                   (self.job("down", deps=["up", "unknown"]), True),
                                   (self.job("down", deps=["up", "late"]), True),
                                   (self.job("down", deps=["up", "down"]), True)):
                    with self.subTest(pool=pool, par=par, deps=job["deps"]):
                        on_dep = {}
                        out, stuck = self.solve(pool, [self.lane([job], par=par)], syncing=sync,
                                                ends={("pa", "late"): self.now + 200}, horizon=100,
                                                dead=dead, on_dep=on_dep)
                        self.assertFalse(out)
                        self.assertEqual("q" in stuck, alert)
                        self.assertEqual(on_dep, {"q": "down"} if alert else {})
                out, stuck = self.solve(pool, [self.lane([self.job("any", deps_any=["failed"])], par=par)],
                                        syncing=sync, dead=dead)
                self.assertFalse(stuck)
                self.assertEqual([e["name"] for e in out], ["any"])

    def test_parallel_sync_does_not_hide_other_rows(self):
        first = self.job("first", "up")
        for pool in (False, True):
            for other in (self.job("second", "failed"), self.job("second", "second"),
                          self.job("second", "unknown"), self.job("second", ngpu=3, cards=3)):
                with self.subTest(pool=pool, deps=other["deps"]):
                    on_dep = {}
                    out, stuck = self.solve(pool, [self.lane([first, other])], syncing={("pa", "up")},
                                            dead={("pa", "failed")}, on_dep=on_dep)
                    self.assertFalse(out)
                    self.assertIn("q", stuck)
                    self.assertIn("q", on_dep)

    def test_sync_chain_and_cycle(self):
        chain = [self.job("mid", "up"), self.job("down", "mid")]
        cycle = [self.job("mid", deps=["up", "down"]), self.job("down", "mid")]
        for pool in (False, True):
            for jobs, alert in ((chain, False), (cycle, True)):
                on_dep = {}
                out, stuck = self.solve(pool, [self.lane(jobs)], syncing={("pa", "up")}, on_dep=on_dep)
                self.assertFalse(out)
                self.assertEqual(bool(stuck), alert)
                self.assertEqual(bool(on_dep), alert)

    def test_old_room_update_cannot_complete_a_new_claim(self):
        lane = dict(self.lane([self.job("down", "up")]), run=[("pa", "up", None)], run_hosts=["t"])
        old = dict(name="up", t0=self.now - 60, t1=self.now + 60)
        view = dict(self.view, jobs=[old], nrun=1, proj={"0": "pa"})
        runner = self.m.forecast._BacklogRunner(self.now, [lane], {"t": view})
        host = runner.H["t"]
        runner._make_ps_updater("t", host, lambda t: None)(host.own[0], self.now + 90, None)
        self.assertIsNone(runner.ends["pa", "up"])
        self.assertIsNone(runner.st[0]["run"][0][2])
        out, stuck = runner.run()
        self.assertFalse(out)
        self.assertIn("q", stuck)

    def test_sync_claim_keeps_quota(self):
        for par, limit in ((1, None), (2, 1)):
            lane = dict(self.lane([self.job("free")], par=par), per_host=limit,
                        run=[("pa", "up", None)], run_hosts=["t"])
            self.assertEqual(self.solve(True, [lane], syncing={("pa", "up")}), ([], {}))
            missing = dict(lane, jobs=[self.job("missing", miss_hosts=("t",))])
            self.assertIn("q", self.solve(True, [missing], syncing={("pa", "up")})[1])
            out, stuck = self.solve(True, [lane])
            self.assertFalse(out)
            self.assertIn("q", stuck)

    def test_external_wakeup_and_multiple_dependencies(self):
        ends = {("pb", "a"): self.now + 10, ("pb", "b"): self.now + 20, ("pb", "unknown"): None}
        jobs = [self.job("first", deps=["pb/a", "pb/b"], deps_any=["pb/failed"]),
                self.job("unknown", "pb/unknown"), self.job("missing", "pb/missing"), self.job("free")]
        for pool in (False, True):
            for par in (1, 2):
                with self.subTest(pool=pool, par=par):
                    out, stuck = self.solve(pool, [self.lane(jobs, par=par)], ends=ends, dead={("pb", "failed")})
                    starts = {e["name"]: e["t0"] - self.now for e in out}
                    self.assertEqual(starts, {"first": 20} if par == 1 else {"first": 20, "free": 0})
                    self.assertIn("unknown", stuck["q"])

    def test_cross_lane_unlock_precedes_tail(self):
        up = dict(self.lane([self.job("producer")], "up"), project="pb", hosts=["o"])
        down = self.lane([self.job("first", "pb/producer"), self.job("a"), self.job("b", minutes=3), self.job("tail")])
        ends = {("pb", "producer"): self.now + 1}
        single = self.solve(False, [down, up], ends=ends)
        pool = self.m.backlog_sched(self.now, [down, up], {"t": self.view, "o": self.view}, ends=ends)
        for out, stuck in (single, pool):
            self.assertFalse(stuck)
            self.assertEqual({e["name"]: e["t0"] - self.now for e in out},
                             {"producer": 0, "a": 0, "b": 0, "first": 60, "tail": 120})
        self.assertEqual({e["name"]: e["host"] for e in pool[0] if e["name"] in ("first", "producer")},
                         {"producer": "o", "first": "t"})

    def test_only_dependency_and_limit_skip_slots(self):
        for pool in (False, True):
            for blocker in (self.job("miss", miss="缺依赖文件"), self.job("gang", gang="g"),
                            self.job("big", ngpu=4, cards=4)):
                with self.subTest(pool=pool, blocker=blocker["name"]):
                    jobs = [self.job("wait", "absent"), self.job("hold_x", minutes=None), blocker, self.job("free")]
                    out, stuck = self.solve(pool, [self.lane(jobs)])
                    self.assertEqual([e["name"] for e in out], ["hold_x"])
                    self.assertIn("q", stuck)

    def test_private_chain_keeps_folded_tail(self):
        jobs = self.chain("A", 20) + self.chain("B", 2) + [self.job(f"tail{i}") for i in range(100)]
        priv = self.m.forecast._pack_priv([self.lane(jobs)])
        view = dict(self.view, priv=priv, nrun=0)
        results = {}
        runner = self.m.forecast._BacklogRunner(self.now, [], {"t": view}, priv_host="t", priv_out=results)
        state, = runner.st
        runner._refill_priv(state, 2)
        self.assertEqual(state["left"], [0, 20])
        self.assertEqual(len(state["L"]["jobs"]), 21)
        self.assertEqual(state["chunks"][-1][0], 100)
        runner.run()
        self.assertEqual(len(results), len(jobs))
        for i in range(22):
            self.assertEqual(results[0, i]["t0"], self.now + (i % 20) * 60)

    def test_fluid_must_not_bypass_parallel_wakeup(self):
        jobs = [self.job("waiting", "pb/pre")] + [self.job(f"r{i}") for i in range(150)]
        lane = self.lane(jobs)
        ends = {("pb", "pre"): self.now + 2410}
        sim = self.m.forecast._SimRunner(self.now, self.snap, [lane], set(), ends=ends)
        pool = self.m.forecast._BacklogRunner(self.now, [lane], {"t": self.view}, ends=ends)
        for runner in (sim, pool):
            out, stuck = runner.run()
            self.assertFalse(stuck)
            starts = {e["name"]: e["t0"] - self.now for e in out}
            self.assertEqual((starts["waiting"], starts["r82"], starts["r83"]), (2460, 2460, 2520))

    def test_limits_and_private_folded_block(self):
        jobs = [self.job("long", admit_min=90), self.job("wait", "absent", admit_min=5),
                self.job("a", admit_min=5), self.job("b", admit_min=5)]
        lane = self.lane(jobs)
        pol = dict(self.m.POLICY, max_job_min=30)
        for pool in (False, True):
            out, stuck = self.solve(pool, [lane], pol=pol)
            self.assertEqual([(e["name"], e["t0"]) for e in out], [("a", self.now), ("b", self.now)])
            self.assertIn("wait", stuck["q"])
        priv = self.m.forecast._pack_priv([lane])
        priv[0]["j"][0][0] = 10 ** 8
        results = {}
        self.m.backlog_sched(self.now, [], {"t": dict(self.view, priv=priv)}, pol=pol, priv_host="t", priv_out=results)
        self.assertEqual({k for k in results if k[0] == 0}, {(0, 10 ** 8 + i) for i in (1, 2)})

    def test_missing_files_are_host_specific(self):
        jobs = [self.job("first", miss_hosts=("t",)), self.job("second", miss_hosts=("t", "o")), self.job("third")]
        lane = dict(self.lane(jobs), hosts=["t", "o"])
        out, stuck = self.m.backlog_sched(self.now, [lane], {"t": self.view, "o": self.view})
        self.assertEqual([(e["name"], e["t0"] - self.now) for e in out], [("first", 0), ("third", 60)])
        self.assertEqual(out[0]["host"], "o")
        self.assertIn("q", stuck)

    def test_rescheduled_dependency_ignores_old_wakeup(self):
        lane = self.lane([self.job("wait", "pb/pre")])
        key = ("pb", "pre")
        for changed in (10, 50):
            runner = self.m.forecast._SimRunner(self.now, self.snap, [lane], set(), ends={key: self.now + 30})
            events = []
            self.assertTrue(runner._tick(self.now, events.append))
            self.assertIn(self.now + 30, events)
            runner._sync_ps_sim(dict(project="pb", name="pre", t1=self.now + 30), self.now + changed, None)
            for t in sorted(set(events)):
                runner._tick(t, events.append)
            self.assertEqual([e["t0"] - self.now for e in runner.out], [changed])
