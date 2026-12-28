"""单机上限覆盖清单读写、锁内竞争、真放行、跨机容量与精确推演。"""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import threading

from labmon.worker import ops, pure, queue, sched
from tests.sizes import SmallTest, MediumTest, LargeTest
from tests.worker.helpers import UnitBase, gpu_info, running_entry
from tests.worker.test_backlog import row, view, T


class HeaderTest(SmallTest):
    def test_roundtrip(self):
        body = "a|echo per_host=2\n# par=1\n"
        self.assertIsNone(pure.list_per_host(body))
        for text in ("", "# labmon: par=8\n", "#labmon: per_host=1 par=8 stage=x\n"):
            for limit in (1, pure.PAR_MAX):
                edited = ops.rewrite_par_header(text + body, 2, limit)
                self.assertEqual((pure.list_par(edited), pure.list_per_host(edited)), (2, limit))
                edited = ops.rewrite_par_header(edited, 8)
                self.assertEqual(pure.list_per_host(edited), limit)
                cleared = ops.rewrite_par_header(edited, per_host=0)
                self.assertIsNone(pure.list_per_host(cleared))
                self.assertEqual(pure.list_par(cleared), 8)
                self.assertTrue(cleared.endswith(body))
                if "stage=x" in text:
                    self.assertIn("stage=x", cleared)
        self.assertEqual(ops.rewrite_par_header("# labmon: per_host=1\n" + body, per_host=0), body)

    def test_invalid(self):
        for v in ("", "0", "-2", "33", "2.0", "True", "1 per_host=2", "1\n# labmon: per_host=1"):
            with self.subTest(v=v), self.assertRaisesRegex(ValueError, "per_host"):
                pure.list_per_host("# labmon: par=3 per_host=" + v)
        for v in (-1, 33, True, 1.5, "2"):
            with self.assertRaises(ValueError):
                ops.rewrite_par_header("", per_host=v)


class QuotaTest(UnitBase, MediumTest):
    def setUp(self):
        super().setUp()
        self.q = self.hosts.share("p1", "list", ["# labmon: par=5 per_host=2"] +
                                   [f"r{i}|true # vram=4 est_min=5" for i in range(8)], "p")
        self.path = Path(self.q["jobs_path"])
        self.cfg = {k: self.q[k] for k in ("project", "root", "jobs")}
        self.m.list_jobs(self.q)

    def edit(self, **kw):
        return ops.run_op("queue_par", dict(self.cfg, **kw))

    def test_edit_and_refresh(self):
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda patch: self.edit(**patch), [dict(par=8), dict(per_host=3)]))
        self.assertTrue(all(r["ok"] for r in replies))
        self.m.list_jobs(self.q)
        self.assertEqual((self.q["par"], self.q["per_host"]), (8, 3))
        self.assertEqual(self.edit(per_host=0)["old_per_host"], 3)
        self.m.list_jobs(self.q)
        self.assertIsNone(self.q["per_host"])
        bad = "# labmon: per_host=0\nr0|true\n"
        self.path.write_text(bad)
        self.assertEqual(self.m.list_jobs(self.q), [])
        self.assertIn("per_host", self.q["_limit_error"])
        self.assertEqual(self.edit(par=4)["code"], 400)
        self.assertEqual(self.path.read_text(), bad)
        self.assertFalse(self.m.claim_try(self.q, "r0", "a", T)[0])

    def test_claim_race_and_lowering(self):
        self.assertEqual(self.m.claim_try(self.q, "r0", "a", T)[0], 1)
        start = threading.Barrier(2)
        def claim(name):
            start.wait(timeout=5)
            return self.m.claim_try(self.q, name, "a", T)
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(claim, ("r1", "r2")))
        self.assertEqual(sum(bool(a) for a, _, _ in replies), 1)
        self.assertTrue(self.edit(per_host=2)["ok"])
        before = self.path.read_text()
        result = self.edit(par=8, per_host=1)
        self.assertEqual(result["code"], 409)
        self.assertIn("2 行", result["error"])
        self.assertEqual(self.path.read_text(), before)
        self.assertTrue(self.m.settle(self.q, "r0", 0, "a", 1))
        self.assertTrue(self.edit(per_host=1)["ok"])
        self.assertTrue(self.m.claim_try(self.q, "r3", "a", T)[2])
        self.assertEqual(self.m.claim_try(self.q, "r3", "b", T)[0], 1)
        self.assertEqual(len(json.loads((Path(self.q["state"]) / queue.ATTEMPTS).read_text())), 3)

    def test_multi_host_claim_invariants(self):
        for i, h in enumerate("aaabbbcc"):
            self.m.claim_try(self.q, "r%d" % i, h, T)
            cur = self.m.read_current(self.q["state"])
            counts = Counter(c[3] for c in cur)
            self.assertLessEqual(len(cur), 5)
            self.assertLessEqual(max(counts.values()), 2)
        self.assertEqual(sorted(counts.values()), [1, 2, 2])

    def test_unconfirmed_host_is_not_free(self):
        self.m.claim_try(self.q, "r0", "a", T)
        path = Path(self.q["state"]) / "current"
        path.write_text("r0 0 2026-01-01 00:00:00\n")
        self.assertEqual(self.edit(per_host=1)["code"], 409)
        self.assertFalse(self.m.claim_try(self.q, "r1", "b", T)[0])
        wait, reqs = self.w.shared_round(self.q, self.m.list_jobs(self.q))
        self.assertFalse(reqs)
        self.assertIn("归属", wait["why"])
        self.assertTrue(self.edit(per_host=0)["ok"])

    def test_no_yield_to_full_host(self):
        a, b, q = self.hosts.worker("a"), self.w, self.q
        a.info, b.info = gpu_info(a.host, 2), gpu_info(b.host, 4)
        self.assertTrue(self.edit(per_host=1)["ok"])
        self.m.list_jobs(q)
        self.assertEqual(self.m.claim_try(q, "r0", a.host, T)[0], 1)
        a.running["r0"] = dict(running_entry("r0", "p", ["GPU-a-0"], t0=T - 10), q=q)
        a.run_end = lambda *args, **kw: T + 100
        snap = a.snapshot({}, now=T)
        room = self.m.shared_room(snap, snap["jobs"] + snap["jobs"], T, nrun=1)
        st = dict(t=T, host=a.host, info=a.info, caps=list(self.m.CAPS), shared_room=room,
                  shared_pools=["p1"], shared_scope={"p1": None}, share={})
        b.peer_st = {a.host: st}
        r = dict(kind="queue", q=q, name="r1", since=T, cut=2)
        x = dict(row("r1", 2), key="x", project="p", allowed=None, **sched.quota_fields(q))
        restored = self.m.room_run_snap(st, T)
        self.assertEqual(len(restored["jobs"]), 1)
        self.assertIsNone(self.m.host_ready_wait(restored, x, T, immediate=True))
        self.assertEqual(self.m.host_ready_wait(restored, x, T), (0, 100))
        self.assertIsNone(b._host_pref_yield(r, x, T, {}))
        self.assertIsNotNone(b._host_pref_yield(dict(r, q=dict(q, per_host=None)), x, T, {}))
        self.assertEqual(self.m.claim_try(q, "r1", b.host, T)[0], 1)
        restored["jobs"][0]["t1"] = None
        self.assertEqual(self.m.host_ready_wait(restored, x, T), (1, 1))
        room.pop("run_lanes")
        self.assertIsNone(self.m.host_ready_wait(self.m.room_run_snap(st, T), x, T))

    def test_exclusive_and_gpu_probe_skip_full_host(self):
        w, q = self.w, self.q
        w.info = gpu_info(w.host, 4)
        for i, gpus in enumerate((["GPU-t-0", "GPU-t-1"], [])):
            n = "r%d" % i
            w.running[n] = dict(running_entry(n, "p", gpus, t0=T - 10), q=q, tag="stage%d" % i)
        r = self.m.queue_req(q, self.m.job_of("r2", "true # tag=stage2 excl=host vram=2"))
        r.update(since=T - 4000, held=False, dep=False)
        snap = w.snapshot({}, now=T)
        self.assertIsNone(w._gpu_probe_spec(r, snap, T))
        self.assertEqual(self.m.gpu_dyn_reserve(snap, [r], T, lambda x, s: w._gpu_probe_spec(x, s, T)), 0)
        k = r["key"]
        w.excl_hold[k] = {"until": T + 80}
        w.gang_hold[k] = {"name": "r2"}
        w.assign_pool_holds([r], {}, T, {"cap": 10})
        self.assertFalse(w.place(r, snap)[1])
        self.assertTrue(r["skip_reservation"])
        self.assertEqual(r["code"], "per_host")
        self.assertNotIn(k, w.excl_hold)
        self.assertNotIn(k, w.gang_hold)
        self.assertFalse(self.m.reserve_barrier(r, T, {"cap": 10}, True, None))
        x = dict(key=k, project="p", **sched.quota_fields(q))
        self.assertIsNotNone(sched.quota_wait(x, snap))
        self.assertIsNone(sched.quota_wait(dict(x, list_id="another"), snap))
        self.assertIsNone(sched.quota_wait(dict(x, project="other"), snap))

    def test_peer_old_hold_is_released(self):
        w, q = self.w, self.q
        w.info = gpu_info(w.host, 2)
        q["per_host"] = 1
        a = self.hosts.worker("a")
        a.info = gpu_info(a.host, 1)
        a.running["r0"] = dict(running_entry("r0", "p", [], t0=T - 10), q=q)
        a.run_end = lambda *a, **kw: T + 60
        snap = a.snapshot({}, now=T)
        room = self.m.shared_room(snap, snap["jobs"], T, nrun=1)
        r = self.m.queue_req(q, self.m.job_of("r1", "true # excl=gpu vram=2 est_min=1"))
        w.prep(r, T, {})
        r.update(since=T - 4000, held=False, dep=False)
        pair = pure.pool_hold_key(q, r["name"])
        w.peer_st = {a.host: dict(t=T, host=a.host, info=a.info, caps=list(self.m.CAPS), shared_room=room,
                                  pool_holds=[pair], shared_pools=["p1"], shared_scope={"p1": None}, share={})}
        peers = w.assign_pool_holds([r], {}, T, {"cap": 10})
        self.assertIn(a.host, peers)
        self.assertFalse(r.get("no_hold"))

    def test_fit_shared_respects_global_free(self):
        self.assertTrue(self.edit(par=3)["ok"])
        for h in ("a", "b"):
            self.hosts.status(h, caps=list(self.m.CAPS), shared_pools=["p1"], shared_scope={"p1": None},
                              info=gpu_info(h, 4), room={"cpu": 16, "ram": 128}, running=[])
        for name in ("r0", "r1"):
            self.assertEqual(self.m.claim_try(self.q, name, "a", T)[0], 1)
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = self.m.fit_list(self.w.p, self.q["root"], self.q["jobs"], "p", ["a", "b"])
        self.assertEqual(rc, 0, buf.getvalue())
        self.assertIn("已跑满 2/2", buf.getvalue())
        self.assertIn("合计可再开 1 行", buf.getvalue())


class PlacementTest(UnitBase, LargeTest):
    def test_registered_list_rechecked_under_lock(self):
        self.hosts.queues({"q": ["j|true # gpus=0"]}, "p")
        self.hosts.register("t", "q", "p")
        q, = self.w.registry()
        path = Path(q["jobs_path"])
        job = dict(name="j", cmd="true # gpus=0")

        def check():
            with ExitStack() as stack:
                return self.w._claim_for_start(q, job, q["state"], stack)[1]

        path.unlink()
        self.assertEqual(check(), ("清单读不到，这次不放", False))
        path.write_text("# labmon: per_host=0\nj|true # gpus=0")
        self.assertIn("per_host", check()[0])
        path.write_text("# labmon: per_host=1\nj|true # gpus=0")
        self.assertIs(check(), self.m.SKIP)
        self.m.list_jobs(q)
        path.unlink()
        self.assertEqual(check(), ("清单读不到，这次不放", False))

    def test_tick_and_lock(self):
        self.hosts.queues({"q": ["# labmon: par=8 per_host=2"] +
                           [f"r{i}|sleep 30 # gpus=0 tag=stage{i}" for i in range(4)]}, "p")
        self.hosts.register("t", "q", "p")
        self.w.tick(self.w.registry(), True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(len(st["running"]), 2)
        self.assertEqual(st["queues"][0]["per_host"], 2)
        self.assertEqual([pure.wait_state(r) for r in st["waiting"]], ["per_host"] * 2)
        self.assertFalse(any(r["pos"].get("barrier") for r in st["waiting"]))
        q, = self.w.registry()
        self.m.list_jobs(q)
        with ExitStack() as stack:
            _, result = self.w._claim_for_start(q, dict(name="r3"), q["state"], stack)
            self.assertIs(result, self.m.SKIP)


class EstimateTest(UnitBase, SmallTest):
    def test_cache_change_only_per_host(self):
        self.hosts.queues({"q": ["# labmon: par=4 per_host=2", "j1|true # gpus=0"]}, "p")
        self.hosts.register("t", "q", "p")
        w = self.w
        w.info = gpu_info("t", 2)
        qs = w.registry()
        _, reqs = w.requests(qs, False)
        w.queue_durs(qs)
        for r in reqs:
            w.prep(r, T, {})
        pol = w.policy()
        w.forecast(qs, reqs, {}, T, pol)
        initial = w.plan_key
        qs[0]["per_host"] = 1
        w.forecast(qs, reqs, {}, T + 1, pol)
        self.assertNotEqual(initial["queues"], w.plan_key["queues"])
        self.assertEqual(w.plan["t"], T + 1)

    def test_local_and_global_clock(self):
        self.w.info = gpu_info("t", 4)
        jobs = [row(str(i), 2, excl="gpu") for i in range(12)]
        q = dict(key="l", project="p", jobs=jobs, kind="queue", par=5, per_host=2, since=T, allowed=None)
        out, stuck = self.m.simulate(T, self.w.snapshot({}, now=T), [q], set())
        self.assertFalse(stuck)
        self.assertEqual(len(out), len(jobs))
        self.assertEqual(out[2]["t0"], T + 120)
        self.assertEqual(max(Counter(e["t0"] for e in out).values()), 2)
        self.assertEqual(self.w.par_more({"l": q}, self.w.snapshot({}, now=T), T, [0, 1, 2, 3], False), {"l": 2})

    def test_backlog_by_host(self):
        for size in (12, 210):
            hosts = ["a", "b", "c"]
            views = {h: view(*[(0, 40)] * 4, cpu=16) for h in hosts}
            q = dict(key="l", shared="domain", joint="l", project="p", hosts=hosts, par=5, per_host=2, since=T,
                     jobs=[row(str(i), 2, excl="gpu") for i in range(size)])
            out, stuck = self.m.backlog_sched(T, [q], views)
            self.assertFalse(stuck)
            self.assertEqual(len(out), size)
            for t in {e["t0"] for e in out}:
                live = Counter(e["host"] for e in out if e["t0"] <= t < e["t1"])
                self.assertLessEqual(sum(live.values()), 5)
                self.assertLessEqual(max(live.values()), 2)
                if t == T:
                    self.assertEqual(sorted(live.values()), [1, 2, 2])

    def test_unknown_end_never_frees_local_capacity(self):
        q = dict(key="l", shared="domain", joint="l", project="p", hosts=["a", "b"], par=4, per_host=1,
                 run=[("p", "first", None), ("p", "second", T + 90)], run_hosts=["a", "b"],
                 since=T, jobs=[row("one", 5), row("two", 5)])
        out, stuck = self.m.backlog_sched(T, [q], {h: view((0, 40), (0, 40)) for h in q["hosts"]})
        self.assertFalse(stuck)
        self.assertEqual([(r["host"], r["t0"]) for r in out], [("b", T + 90), ("b", T + 390)])

    def test_only_one_host_frees(self):
        q = dict(key="l", shared="domain", joint="l", project="p", hosts=["a", "b"], par=4, per_host=1,
                 run=[("p", "first", T + 20), ("p", "second", T + 90)], run_hosts=["a", "b"],
                 since=T, jobs=[row("one", 5), row("two", 5)])
        out, stuck = self.m.backlog_sched(T, [q], {h: view((0, 40), (0, 40)) for h in q["hosts"]})
        self.assertFalse(stuck)
        self.assertEqual([(r["host"], r["t0"]) for r in out], [("a", T + 20), ("b", T + 90)])
