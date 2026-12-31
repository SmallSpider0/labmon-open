"""分类唤醒与逐事件试放的离线差分。"""
import random
import time
from unittest.mock import patch

from labmon.worker import common, deps, forecast as fc, pure
from labmon.worker.forecast import engine as forecast_engine, input as forecast_input, frontier as forecast_frontier
from labmon.worker.forecast import wake as wake
from tests.sizes import LargeTest, MediumTest, SmallTest
from tests.worker.test_backlog import T, row, view
from tests.worker.test_forecast_budget import backlog_input, machine, NOW
from tests.worker.test_joint_forecast import lane, ledger, policy, task
from tests.worker.test_forecast_frontier import dual, limited, sweep
from tests.worker.test_sim_admit_parity import _card, _snap


def workload():
    """每批 400 条同规格扫描和 100 条散任务，后两批含跨项目扇入和逐阶段依赖。"""
    rng, tasks, edges = random.Random(2074083), [], {}
    for b in range(0, 1500, 500):
        for p in range(16):
            spec = p, 50 + 10 * (p % 5), 16 + 2 * (p % 3), 2 + p % 4, 0, (3, 2, 1, 3)[p % 4], p == 15
            tasks.extend([spec] * (100 if p == 0 else 20))
        if b:
            for i in range(b + 100, b + 120):
                edges[i] = (*range(b - 380, b - 360), b - 1)
            for i in range(b + 200, b + 220):
                edges[i] = (i - 500,)
        for i in range(b + 400, b + 500):
            r, seconds = rng.randrange(100), rng.randint(30, 150)
            if i == 444:
                seconds = 7800
            mode = 0 if r < 82 else 1 if r < 95 else 2 if r < 99 else 3
            tasks.append((16 + i % 8, seconds, rng.choice((16, 18, 20, 24, 28, 32)), rng.randint(1, 7), mode,
                          3 if seconds > 7200 else rng.choice((1, 2, 3, 3)), i % 13 == 0))
            if i % 3 == 0:
                edges[i] = (rng.randrange(i - 90, i),)
            if i % 19 == 0:
                edges[i] = (i - 2, i - 13)
    return tasks, edges


def dual_input():
    tasks, edges = workload()
    rooms, owners, lists = {}, {"p%d" % p: str(p % 20) for p in range(24)}, {}
    for h, counts, cpu, limit in (("a", [2, 1, 1, 1], 63, 480), ("b", [2, 1], 31, 120)):
        snap = machine(h, counts, cpu, limit)
        rooms[h] = dict(fc.shared_room(snap, snap["jobs"], NOW, nrun=sum(counts)), max_job_min=limit)
    for i, (p, seconds, vram, cpus, mode, mask, trial) in enumerate(tasks):
        project, name = "p%d" % p, "item_s%d" % i
        q = lists.setdefault(p, dict(lane(project, project, [], par=2), since=NOW, wait_pools={}))
        q["wait_pools"][name] = "b" if mask == 2 else "a"
        deps = ["p%d/item_s%d" % (tasks[k][0], k) for k in edges.get(i, ())]
        hints = row(name, seconds / 60, 2 if mode == 2 else 1, vram, cpus=cpus, deps=deps,
                    excl=("none", "gpu", "gpu", "host")[mode])
        hints.update(known_short=not trial, q=q, admit_min=hints["dur"])
        job = pure.job_spec({"gpus": snap["cards"]}, name, hints, dict(hints, util=60), hints["dur"])
        if mask != 3:
            job["miss_hosts"] = ["a" if mask == 2 else "b"]
        q["jobs"].append(job)
    scope = dict(pools=["a", "b"], revision=1)
    a, b = (dict(policy(h), own=owners, fair_scope=scope) for h in "ab")
    frozen = forecast_input._freeze_lanes((list(lists.values()), {}), {}, {}, {})[0][0]
    return frozen, rooms, dict(pol=a, cuse={}, host_pool={"a": "a", "b": "b"}, pools={"b": ledger(b)})


def counters() -> dict:
    return dict(passes=1, launched=0, ticks=0, fit_calls=0, ready_calls=0, max_candidates=0)


def result(r, schedule):
    out, stuck = schedule
    books = {p: (b.sim_uacc.sig(), b.sim_cacc.sig() if b.sim_cacc else None, b.active_sim) for p, b in r.books.items()}
    states = [(s["why"], s["r_caps"], s["r_cut"], s["r_wait"], s["r_fair"], s["window"].met) for s in r.st]
    return out, stuck, r.ends, r.reasons, r.on_dep, r.live_out, r.prev_hold, books, states


def sample(data, enabled, window=None, soft=False):
    """固定前缀保留完整预约视界。实测软预算使用生产入口的时钟和整事件边界。"""
    lists, rooms, options = data
    marks = counters()
    with patch.object(wake, "FORECAST_WAKE_INDEX", enabled):
        start = time.monotonic()
        token = fc._forecast_start.set(start if soft else float("inf"))
        try:
            r = fc._BacklogRunner(NOW, lists, rooms, marks=marks, reasons={}, on_dep={}, **options)
            if window:
                tick = r._main_tick
                r._main_tick = lambda t, push: t <= NOW + window and tick(t, push)
            schedule = r.run()
        finally:
            fc._forecast_start.reset(token)
        marks["ms"] = (time.monotonic() - start) * 1000
    return result(r, schedule), marks


def benchmark(data, window=None, soft=False):
    samples = [sample(data, on, window, soft) for on in (False, True)]
    before, after = [m["fit_calls"] for _, m in samples]
    for enabled, (_, m) in enumerate(samples):
        print("WAKE_INDEX=%d  _fit=%d  place=%d  跳过=%d  同刻命中=%d  失效=%d  %.1f ms  启动=%d  覆盖=%.3f 分钟" %
              (enabled, m["fit_calls"], m.get("place_calls", 0), m.get("wake_skips", 0), m.get("wake_hits", 0), m.get("stale_events", 0),
               m["ms"], m["launched"], m["horizon_covered_s"] / 60))
    print("_fit 降幅 %.2f%%" % (100 * (1 - after / before)))
    return samples


class WakeTest(SmallTest):
    def setUp(self):
        flag = patch.object(wake, "FORECAST_WAKE_INDEX", True)
        flag.start()
        self.addCleanup(flag.stop)

    def test_channel_union_and_deadline(self):
        q = lane("x", "p", [row("item", 4)])
        options: dict = dual()
        r = fc._BacklogRunner(T, [q], {h: view((2, 40)) for h in "ab"}, **options)
        s, = r.st
        book = r.wake_book
        assert book is not None
        for code, channel in (("vram", wake.VRAM), ("nofit_gpu_count", wake.CARDS), ("cpu", wake.CPU),
                              ("ram_est", wake.RAM), ("xgpu_none", wake.GPU), ("xhost_run", wake.HOST),
                              ("card_cap", wake.PARALLEL), ("xhost_hold", wake.RESERVE), ("scratch", wake.SCRATCH),
                              ("cut", wake.RESUME), ("ext_gpu", wake.EXTERNAL), (pure.CANARY_WAIT, wake.CANARY),
                              ("job_too_long", wake.LIMIT), ("after", wake.DEP), ("afterany", wake.DEP)):
            with self.subTest(code=code):
                proof = []
                for h, v in r.H.items():
                    v.memo[code] = (v.ver, T + 10, False, code)
                    proof.append((h, v, code, v.memo[code]))
                book.remember(code, T, proof)
                self.assertTrue(book.skip(code, s, {}, T + 9, {}))
                self.assertFalse(book.skip(code, s, {}, T + 10, {}))
                for room in r.H.values():
                    book.remember(code, T, proof)
                    assert room.versions is not None
                    room.versions.change(channel)
                    self.assertFalse(book.skip(code, s, {}, T + 1, {}))
        book.remember("unknown", T, [("a", v, "unknown", (0, T + 10, True, "unknown"))])
        self.assertNotIn("unknown", r.failures)

    def test_early_requires_full_proof_and_rechecks_generation(self):
        q = lane("x", "p", [row("item", 4)])
        r = fc._BacklogRunner(T, [q], {h: view((2, 40)) for h in "ab"}, **dual())
        s, = r.st
        v, book = r.H["a"], r.wake_book
        assert book and v.versions
        v.memo["k"] = m = v.ver, T + 10, True, "vram"
        proof = [("a", v, "k", m)]
        key = "x", 1, ("a",), 0
        best = dict(s=s, _job={}, _watch={("a",): key})
        book.remember(key, T, proof, object())
        def early():
            return book.early(best, ["a"], T + 1, {}, None, None, None)
        self.assertTrue(early())
        r.H["b"].versions.change(wake.VRAM)
        v.versions.change(wake.RAM)
        self.assertTrue(early())
        book.audit = True
        self.assertFalse(early())
        book.audit = False
        v.versions.change(wake.VRAM)
        self.assertFalse(early())
        wide = "x", 1, ("a", "b"), 0
        best["_watch"]["a", "b"] = wide
        book.remember(wide, T, proof, object())
        self.assertFalse(book.early(best, ["a", "b"], T + 1, {}, None, None, None))

    def test_replay_waits_only_for_unchanged_holds(self):
        q = lane("x", "p", [row("item", 4)])
        marks = counters()
        r = fc._BacklogRunner(T, [q], {"a": view((5, 40))}, reasons={}, marks=marks)
        v = r.H["a"]
        v.reserved["other"] = dict(cards=["c0"], until=T + 300)
        best, = r._collect_cands(T, self.fail)
        s = best["s"]
        x = r._cand_job(s, best["r"], T)

        def attempt(at, barriers=None):
            self.assertIsNone(r._try_fit(best, x, at, barriers, None, None, None))
            return marks["fit_calls"]

        self.assertEqual([attempt(T), attempt(T + 1)], [1, 1])
        self.assertEqual(s["r_caps"], {"vram": 2})
        # 跨过可回填时刻、屏障建立、留卡更换或取消后，必须逐机重试。
        self.assertEqual(attempt(T + 20), 2)
        self.assertEqual(attempt(T + 21, {"a": (T + 50, "p", "x", None, 1)}), 3)
        v.reserved["other"] = dict(cards=["*"], until=None)
        self.assertEqual(attempt(T + 22), 4)
        v.reserved.clear()
        self.assertEqual(attempt(T + 23), 5)

    def test_exclusive_hold_not_folded(self):
        for mode in ("gpu", "host"):
            q = lane("x", "p", [task("big", excl=mode)])
            marks = counters()
            r = fc._BacklogRunner(T, [q], {"a": view((5, 40))}, marks=marks)
            best, = r._collect_cands(T, self.fail)
            x = r._cand_job(best["s"], best["r"], T)
            for _ in range(2):
                holds = {}
                self.assertIsNone(r._try_fit(best, x, T, {}, holds, None, None))
                self.assertEqual(holds["a"]["cards"], ["*"] if mode == "host" else ["c0"])
                self.assertFalse(r.failures)
            self.assertEqual(marks["fit_calls"], 2)

    def test_event_versions_and_terminal_kind(self):
        work = {}
        ev = wake.VersionedEvents(work)
        for key, at in (("a", 2), ("b", 2), ("a", 3), ("c", 2), ("c", None), ("a", 2)):
            ev.set(key, at)
        self.assertEqual(list(ev.due(3)), [(2, "b"), (2, "a")])
        self.assertEqual(work["stale_events"], 3)
        q = lane("x", "p", [task("hard", deps=["a"]), task("any", deps_any=["a"]), task("other", deps=["b"])], par=3)
        d = forecast_engine._DepWindows([q], T, {("p", "a"): T + 1, ("p", "b"): T + 1}, (), set())
        d.set_end(("p", "a"), deps.TimeoutEnd(T + 2))
        d.advance(T + 1)
        self.assertEqual(d.lanes["x"].ready, [2])
        d.advance(T + 2)
        self.assertEqual(d.lanes["x"].ready, [1, 2])

    def test_retimed_release_and_live_peer_at_same_instant(self):
        marks = counters()
        r = fc._BacklogRunner(T, [lane("q", "p", [task("one"), task("two")], par=2)],
                              {"a": view((0, 40), (0, 40))}, marks=marks)
        r._tick(T, [].append)
        v = r.H["a"]
        one, two = v.jobs
        end = two["t1"]
        r._make_ps_updater("a", v, [].append)(one, end + 10, None)
        r._tick_advance(end, [].append)
        self.assertEqual(v.jobs, [one])
        self.assertEqual(r.out[0]["t1"], end + 10)
        self.assertEqual(marks["stale_events"], 1)
        r._tick_advance(end + 10, [].append)
        self.assertFalse(v.jobs)

    def test_audit_at_exhaustion(self):
        marks = counters()
        r = fc._BacklogRunner(T, [lane("x", "p", [row("item", 4)])], {"a": view((0, 40))}, marks=marks)
        r.ev.append(T + 2)
        # 人工注入错误的全机失败证据。第一次跳过，末次须清掉它再按原顺序准入。
        s, v, book = r.st[0], r.H["a"], r.wake_book
        assert book is not None
        k = s["sk"][0]
        mk = k, (), None, None
        v.memo[mk] = (v.ver, T + 10, True, "vram")
        book.remember(("x", k, ("a",), id(None)), T, [("a", v, mk, v.memo[mk])])
        r.run()
        self.assertEqual([x["t0"] for x in r.out], [T + 2])
        self.assertEqual((marks["wake_hits"], marks["audit_fallbacks"], marks["fit_calls"]), (1, 1, 1))
        self.assertFalse(r.failures)


class WakeReplayTest(MediumTest):
    def compare(self, lists, rooms, **kw):
        runs = []
        for enabled in (False, True):
            with patch.object(wake, "FORECAST_WAKE_INDEX", enabled):
                frozen = forecast_input._freeze_lanes((lists, {}), {}, {}, {})[0][0]
                marks, trace = counters(), []
                r = fc._BacklogRunner(T, frozen, rooms, marks=marks, reasons={}, on_dep={}, live_out={}, **kw)
                tick, reserve = r._tick, r._pick_barrier

                def record(t, push):
                    more = tick(t, push)
                    trace.append((t, len(r.out), dict(r.ends), dict(r.prev_hold),
                                  [(s["r_fair"], dict(s["r_caps"]), dict(s["window"].met)) for s in r.st]))
                    return more

                def elect(x, t, sk, hosts, key, barriers, best):
                    reserve(x, t, sk, hosts, key, barriers, best)
                    trace.append((key, t, dict(hosts), dict(barriers), r.prev_hold.get(key)))

                with patch.object(r, "_tick", record), patch.object(r, "_pick_barrier", elect):
                    runs.append((result(r, r.run()), trace))
        self.assertEqual(*runs)
        return runs[1][0], marks

    def test_canary_and_exemption(self):
        jobs = [dict(sweep(n), vram=5) for n in ("trial_s1", "trial_s2", "other", "trial_s3")]
        q = dict(lane("q", "q", jobs, hosts=["b"], par=4), run=[("q", "trial_s0", T + 30)])
        p = lane("p", "p", [sweep("long", 60)])
        rooms = {"a": limited(job_limit_exempt_projects=["p"]), "b": dict(view((0, 40), (0, 40)), max_job_min=10)}
        (out, stuck, *_), _ = self.compare([q, p], rooms, **dual())
        self.assertFalse(stuck)
        by = {j["name"]: j for j in out}
        self.assertEqual((by["long"]["host"], by["other"]["t0"]), ("a", T))
        self.assertEqual(by["trial_s1"]["t0"], T + 30)
        for k in (1, 2):
            self.assertGreaterEqual(by["trial_s%d" % (k + 1)]["t0"], by["trial_s%d" % k]["t1"])

    def test_retime_timeout_and_cross_pool_edges(self):
        v: dict = dict(view((0, 40)), job_util={"0": 60}, ps_d0={"0": 500}, nrun=0,
                 reclaim={"0": [[T + 500, "vram", 0, 120]]})
        v["jobs"] = [[T + 120, T + 620, "own", [0], [4096], 1, 0, 1, None, None, 0, 0]]
        a = lane("a", "p", [dict(row("shared", 640 / 60), util=60), sweep("timed", timeout_min=1)], hosts=["a"])
        b = lane("b", "q", [task("wait", deps=["p/shared"]), task("any", deps_any=["p/timed"]),
                            task("hard", deps=["p/timed"])], hosts=["b"], par=3)
        for front in (True, False):
            with patch.object(forecast_frontier, "FORECAST_FRONTIER", front):
                (out, stuck, ends, *_), marks = self.compare([a, b], {"a": v, "b": view((0, 40))}, **dual())
            self.assertEqual(ends["p", "shared"], T + 720)
            self.assertIsInstance(ends["p", "timed"], deps.TimeoutEnd)
            self.assertIn("b", stuck)
            starts = {j["name"]: j["t0"] for j in out}
            self.assertEqual(starts["wait"], T + 720)
            self.assertGreaterEqual(starts["any"], ends["p", "timed"])
            self.assertNotIn("hard", starts)
            self.assertGreater(marks["stale_events"], 0)

    def test_gang_and_exclusive(self):
        jobs = [dict(row("m%d" % i, 5, vram=18), gang="g", gn=2) for i in range(2)]
        qs = [dict(lane(str(i), "p", [j]), kind="queue", allowed=None) for i, j in enumerate(jobs)]
        rows = []
        for enabled in (False, True):
            with patch.object(wake, "FORECAST_WAKE_INDEX", enabled):
                gangs = {("p", "g"): dict(at=T, local={(str(i), j["name"]): T for i, j in enumerate(jobs)})}
                rows.append(fc.simulate(T, _snap([_card(0), _card(1)]), qs, set(), gangs=gangs))
        self.assertEqual(*rows)
        self.assertEqual([e["t0"] for e in rows[0][0]], [T, T])
        pair = dict(lane("a", "p", [row("pair", 3, ngpu=2), task("whole", excl="host")]), since=T - 2000)
        tail = lane("b", "q", [task("single")])
        (out, stuck, *_), _ = self.compare([pair, tail, qs[0]], {"a": view((1, 40), (5, 40)), "b": view((7, 40))}, **dual())
        self.assertIn("0", stuck)
        self.assertEqual({e["name"] for e in out}, {"pair", "whole", "single"})
        self.assertEqual(next(e["gpus"] for e in out if e["name"] == "pair"), [0, 1])

    def test_cpu_yield_and_recovery(self):
        cpu = dict(lane("c", "p", [row("cpu", 60, ngpu=0, vram=0, cpus=12)]), since=T - 100)
        gpu = lane("g", "q", [row("gpu", 30, cpus=8)])
        v: dict = view((0, 40), cap=16, cpu=16)
        (out, *_), _ = self.compare([cpu, gpu], {"a": v})
        self.assertEqual([(j["name"], j["t0"]) for j in out], [("gpu", T), ("cpu", T + 1800)])
        v.update(renew_resume=T + 30, cut=[T, False], ext_reg=[T + 60, [[0, 40960, 40960, 1]], 0, 0, 0])
        v["cards"][0][2:] = [0, "uet"]
        (out, *_), _ = self.compare([gpu], {"a": v})
        self.assertEqual(out[0]["t0"], T + 60)

    def test_resource_reclaims_and_scratch(self):
        room: dict = view((60, 48), cap=8, cpu=8, mem=[100, 8, 128])
        room["jobs"][0][5:7] = [64, 7]
        room.update(reclaim={"0": [[T + 180, "cpu", 2], [T + 300, "vram", 0], [T + 600, "ram", 16]]},
                    scratch_room=40, scratch_margin=1, scratch={"0": 30})
        for ram, scratch, at in ((1, 0, 300), (60, 0, 600), (1, 20, 3600)):
            job = dict(row("shared", 5, vram=30, cpus=4), ram=ram, scratch=scratch)
            q = lane("q", "p", [job])
            views = {"a": room, "b": view((90, 48))}
            (out, stuck, _, reasons, *_), marks = self.compare([q], views, peer_runs=[("p", 1, T, T + 10)], **dual())
            self.assertFalse(stuck)
            self.assertEqual((out[0]["host"], out[0]["t0"]), ("a", T + at))
            self.assertIn("q", reasons)
            self.assertGreater(marks.get("wake_skips", 0), 0)

    def test_partial_publication(self):
        data, tick, results = backlog_input(120), fc._BacklogRunner._tick, []

        def advance(r, t, push):
            more = tick(r, t, push)
            if r.marks is not None and t >= NOW + 900:
                clock.monotonic.return_value = 2.01
            return more

        for enabled in (False, True):
            marks = {}
            with patch.object(wake, "FORECAST_WAKE_INDEX", enabled), patch.object(fc, "_time") as clock, \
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

    def test_random_event_sequences(self):
        rand = random.Random(2074083)
        skips = 0
        for _ in range(24):
            rooms = {h: dict(view(*[(rand.randrange(6), 40) for i in range(2)], cap=16, cpu=16, mem=[32, 1, 32]),
                             scratch_room=30, scratch_margin=1) for h in "ab"}
            lists = []
            for p in "pqrs":
                jobs = []
                for i in range(6):
                    j = row(str(i), rand.choice([1, 3, 5]), vram=rand.choice([10, 20, 34]),
                            excl=rand.choice([None, None, None, "gpu", "host"]), cpus=rand.randint(1, 10))
                    if i and rand.randrange(3) == 0:
                        j[rand.choice(["deps", "deps_any"])] = [str(i - 1)]
                    jobs.append(dict(j, util=60, ram=rand.choice([1, 15]), scratch=rand.choice([0, 20])))
                lists.append(dict(lane(p, p, jobs, par=3), since=T - rand.choice([0, 1750, 1900])))
            _, marks = self.compare(lists, rooms, **dual())
            skips += marks.get("wake_skips", 0)
        self.assertGreater(skips, 0)


class WakeBenchmarkTest(LargeTest):
    def test_fixed_prefix(self):
        (old, before), (new, after) = benchmark(dual_input(), window=300)
        self.assertEqual(old, new)
        self.assertEqual((before["ticks"], before["launched"]), (after["ticks"], after["launched"]))
        self.assertLessEqual(after["fit_calls"], before["fit_calls"] * .60)
        self.assertLess(after["place_calls"], before["place_calls"])

    def test_soft_budget(self):
        with patch.object(common, "FORECAST_SOFT_BUDGET_S", 2.0):
            samples = benchmark(dual_input(), soft=True)
        for _, marks in samples:
            self.assertGreater(marks["launched"], 0)
            self.assertGreater(marks["horizon_covered_s"], 0)
